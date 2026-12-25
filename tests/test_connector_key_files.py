"""A key that is a file (#3401): `connector keys set NAME --file` saves a copy of it, and tells what still has the old one.

The team is that of ``tests/fixtures/key_crew.py``. Its two bots use Google's Search Console, whose key is a file, with the row
that is shipped for it, and a local stand-in answers for Google. Every key is made here.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
from urllib.parse import quote

import pytest

from claudlobby import dotenv
from claudlobby.dotenv import key_line, read
from tests.fixtures.fake_provider import decl, fake, table  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET
from tests.test_connector_keys import CAN_GO, at_a_terminal, crew, set_key  # noqa: F401 - fixtures
from tests.test_key_checks_services import GOOGLE_TOKEN, google_file, pem, shipped  # noqa: F401 - fixtures

NAME = "GSC_SA_KEY_PATH"


def _openssl(*args: str, key: str = "") -> str:
    return subprocess.run(["openssl", *args], input=key, check=True, capture_output=True, text=True).stdout


def _in_another_form(rsa: str) -> str:
    """The same private key in the other of the two texts that `openssl` writes one in, by its version."""
    return _openssl(*(("pkcs8", "-topk8", "-nocrypt") if "RSA" in rsa else ("rsa", "-traditional")), key=rsa)


#: The key before the new one and the one before that, which nobody signs with, and a file with the first.
OLD_KEY, OLDER_KEY = (_openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256") for _ in range(2))
OLD_TEXT = json.dumps({"private_key": OLD_KEY}, indent=2)
OTHERS = "claudlobby --fleet others bot restart dan"
#: What it says of a text with the old file's name but no whole path to it, and of new and old keys that cannot be compared.
NOT_TOLD = "what {} means, since it has the name of the old file, but not its whole path"
MAY_BE = ("whether this one is the same key cannot be told, since openssl cannot open one of the two, as with a passphrase: "
          "compare what `openssl pkey -in FILE -pubout` or `ssh-keygen -y -f FILE` prints for each")
#: What it says of a bot that was restarted and has the old key again.
AGAIN = "also after its restart: what gives it that was not found, so look for it and change that first."


@pytest.fixture
def files(crew, fake, google_file, tmp_path, monkeypatch):  # noqa: F811
    """The old file, which the team runs with, and the new one, which works."""
    rows = {**table(fake), "google-search-console": shipped(fake.base)["google-search-console"]}
    monkeypatch.setattr("tests.fixtures.key_crew.table", lambda _provider: rows)
    fake.on("POST", GOOGLE_TOKEN, body={"access_token": "not-a-real-access-token"})
    fake.on("GET", "/www.googleapis.com/webmasters/v3/sites", body={"siteEntry": [{"siteUrl": "made-up"}]})
    (old := tmp_path / "old.json").write_text(OLD_TEXT)
    for bot in ("writer", "tester"):
        crew.needs[bot] = [decl(NAME, "mcp/google-search-console")]
    crew.level.write_text(key_line(NAME, str(old)) + "\n")
    crew.another_team("dan")
    crew.contexts[1].paths.fleet_config_dir.mkdir(parents=True, exist_ok=True)
    for bot in ("writer", "tester"):
        crew.started(bot)
    crew.started("lead", **{NAME: ""})
    crew.started("dan", "others", ITS="own")
    return old, google_file


def _copies(crew) -> list[Path]:
    return sorted((crew.root / "state/keys" / FLEET).glob("*"))


def _why(out: str) -> list[str]:
    """The reasons to keep the old key."""
    after = out.partition(f"Keep the old {NAME} valid at its provider:\n")[2]
    return [line[4:] for line in after.splitlines() if line[:4] == "  - "]


@pytest.mark.parametrize("typed", [False, True])
def test_a_new_file_is_saved_and_whatever_still_has_the_old_one_is_named(crew, files, set_key, typed):  # noqa: F811
    old, new = files
    conf = crew.home / ".config/claudlobby/github-app.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"# made up\nGITHUB_APP_PRIVATE_KEY_PATH={old}\n")
    crew.started("lead", **{NAME: ""}, HANDED_ON=OLD_TEXT)  # the text itself, as `secret_files:` gives it
    crew.started("dan", "others", SOME_FILE=str(old))
    answers, words = (["yes", "writer"], [NAME, "--file", str(new)]) if not typed else ([str(new), "yes", "writer"], [NAME])
    status, out, shown = set_key(*answers, words=words)
    assert status == 0 and f"  Key        {NAME}, the one in {new}\n" in shown and "  Test       works" in shown
    assert "  Restart    lead, tester and writer read a changed key only at a restart" in shown
    path = Path(read(crew.level)[NAME])
    if typed:
        assert path == new and _copies(crew) == [] and "Copied to" not in shown and "that you gave" not in out
    else:
        assert _copies(crew) == [path] and path.read_bytes() == new.read_bytes() and stat.S_IMODE(path.stat().st_mode) == 0o600
        assert f"  Copied to  {path.parent}, for your user only." in shown and f"at {path}.\n" in out
        assert out.endswith("The file that you gave still has the key in it.\n")
    assert _why(out) == [
        "lead runs with it, as HANDED_ON, though it declares no use of it.",  # with its restart in the line above for it
        "tester was started before the new file was saved, and runs with the old one.",
        f"dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.",
        f"{conf} still names the old file, {old}, in line 2, so change that there first."]
    assert "  writer was restarted and runs with the new key." in out and OLD_KEY.splitlines()[1] not in out + shown
    assert all(f"claudlobby --fleet {FLEET} bot restart {bot}\n" in out for bot in ("lead", "tester"))
    assert f"Older file of {NAME}, still there: {old}. Leave it there until" in out and old.read_text() == OLD_TEXT


def test_the_old_one_can_go_once_nothing_names_it_and_no_file_is_deleted(crew, files, set_key):  # noqa: F811
    old, new = files
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"The old {NAME} was not found." in out and "and for the path of its old file, at:" in out and CAN_GO in out
    assert f"Older file of {NAME}, still there: {old}. Delete it too once nothing uses it: no file is deleted here." in out
    assert old.exists()


@pytest.mark.parametrize("line", ['{}="$HOME/old.json"', "export {}=~/old.json"])
def test_a_line_that_begins_with_the_home_folder_names_the_old_file_too(crew, files, set_key, line):  # noqa: F811
    _old, new = files
    (old := crew.home / "old.json").write_text(OLD_TEXT)
    crew.level.write_text(line.format(NAME) + "\n")
    crew.started("dan", "others", HANDED_ON=OLD_TEXT)
    crew.down("writer"), crew.down("tester")  # so that only the line tells which file it was
    out = set_key("yes", words=(NAME, "--file", str(new)))[1]
    assert f"  - dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}.\n" in out
    assert f"Older file of {NAME}, still there: {old}. Leave it" in out


@pytest.mark.parametrize("by", ["a file that its own names", "a path from its folder", "fleet.yaml"])
def test_a_bot_whose_own_line_still_names_the_old_file_is_offered_no_restart(crew, files, set_key, tmp_path, by):  # noqa: F811
    """It would start with the old key again."""
    old, new = files
    (link := tmp_path / "link.json").symlink_to(old)
    (own := crew.paths.bot_runtime("writer") / ".env").write_text(f"# not {old} itself\n{key_line(NAME, str(link))}\n")
    crew.started("writer", **{NAME: str(old)})
    (more := tmp_path / "more.env").write_text(f"SOME_FILE={old}\n")
    if by == "fleet.yaml":
        crew.fleet.bots["lead"].env["SOME_FILE"] = str(old)
    elif by == "a path from its folder":
        (crew.paths.bot_runtime("lead") / "its.json").symlink_to(old)
        (crew.paths.bot_runtime("lead") / ".env").write_text("SOME_FILE=its.json\n")
    else:
        (crew.paths.bot_runtime("lead") / ".env").write_text(f". {more}\n")
    crew.started("lead", **{NAME: ""}, SOME_FILE=str(old))
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert crew.restarts == ["tester"] and f"{own} still names the old file, {old}, in line 2, so change that there first" in out
    assert "lead runs with it, as SOME_FILE, though it declares no use of it, and a file named below may give it that at" in out


IN_BYTES = {of: subprocess.run(["openssl", *words, "-outform", "DER"], input=OLD_KEY.encode(), check=True,
                               capture_output=True).stdout
            for of, words in (("a file in bytes", ("pkcs8", "-topk8", "-nocrypt")), ("a file in fewer bytes", ("ec",)))}


@pytest.mark.parametrize("where", ["its .env", "a connector", "an argument of one", "fleet.yaml"])
def test_a_copy_that_is_named_from_the_folder_of_the_bot_is_looked_in(crew, files, set_key, where):  # noqa: F811
    _old, new = files
    folder = crew.contexts[1].paths.bot_runtime("dan")
    (folder / "conf").mkdir()
    (copy := folder / "conf/app.toml").write_text(OLD_TEXT)
    if where == "its .env":
        copy = copy.rename(copy.with_name("my app.toml"))
        (folder / ".env").write_text("export APP_CONFIG='conf/my app.toml'\n")
    elif where == "fleet.yaml":
        crew.contexts[1].fleet.bots["dan"].env["OPTIONS"] = "-v --config conf/app.toml"
        away = copy.parent.rename(folder / "away")
        set_key("no", words=(NAME, "--file", str(new)))
        away.rename(copy.parent)  # and it is found when it comes between two looks
    else:
        it = {"env": {"APP_CONFIG": "[db?sslkey=conf%2Fapp.toml]"}}
        if where == "an argument of one":
            copy = other if (other := folder / "CONF/app.toml").exists() else copy  # a Mac takes the two for the same
            it = {"args": ["-H", f"@{copy.relative_to(folder)}"]}
        (folder / ".mcp.json").write_text(json.dumps({"mcpServers": {"it": it}}))
    assert f"valid at its provider: {copy} has it too, and " in set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]


@pytest.mark.parametrize("variable", [
    {"HANDED_ON": _openssl("ec", key=OLD_KEY).replace("\n", "\\n")}, {"HANDED_ON": "".join(OLD_KEY.splitlines()[1:-1])},
    {"SSH": "ssh -i{}"}, {"DATABASE_URL": "postgresql://made-up@example.com/db?sslkey={quoted}"}])
def test_a_variable_with_the_old_key_in_another_form_or_its_path_in_another_text_is_seen(crew, files, set_key, variable):  # noqa: F811
    old, new = files
    (name, text), = variable.items()
    crew.started("dan", "others", **{name: text.format(old, quoted=quote(str(old), safe=""))})
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as {name}, until it restarts: {OTHERS}.\n" in out


@pytest.mark.parametrize("has", ["another team's copy", "a hard link", "a path from its folder", "both keys", "a copy in its folder",
                                 "a file that names it", "its characters alone"])
def test_a_bot_that_has_the_old_key_in_another_way_is_seen(crew, files, set_key, pem, has):  # noqa: F811
    old, new = files
    file = crew.contexts[1].paths.bot_runtime("dan") / "a-key.json"
    if has == "another team's copy":
        file = dotenv.set_key_file(crew.root, "others", "ANOTHER_NAME_PATH", OLD_KEY.encode())
    elif has in ("a hard link", "a path from its folder"):
        os.link(old, file)
    else:
        file.write_text({"both keys": OLD_KEY + pem.read_text(), "a copy in its folder": OLD_TEXT, "a file that names it":
                         f"made_up_key_file = {old}\n", "its characters alone": "\n".join(OLD_KEY.splitlines()[1:-1])}[has])
    crew.started("dan", "others", SOME_FILE=file.name if " folder" in has else str(file))
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    from_it = "" if has in ("a hard link", "a path from its folder") else f", from {file}"
    assert f"valid at its provider: dan of others runs with it, as SOME_FILE{from_it}, until it restarts: {OTHERS}.\n" in out


def test_a_bot_that_has_the_old_key_again_after_its_restart_is_told_so(crew, files, set_key, tmp_path):  # noqa: F811
    """As when its account's own shell files give it that, which are not looked in."""
    old, new = files
    (copy := tmp_path / "mine.json").write_text(OLD_TEXT)
    started, gives = crew.started, {"lead": {"MINE": str(copy)}, "tester": {NAME: str(old)}}
    crew.started = lambda name, team=FLEET, **has: started(name, team, **{**has, **gives.get(name, {})})
    crew.started("lead", **{NAME: ""})
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert crew.restarts == ["lead", "tester", "writer"] and _why(out) == [
        f"lead runs with it, as MINE, from {copy}, though it declares no use of it, {AGAIN}", f"tester runs with it, {AGAIN}"]


def test_a_variable_that_leads_to_a_start_file_is_not_what_has_the_old_key(crew, files, set_key):  # noqa: F811
    old, new = files
    own = crew.contexts[1].paths.bot_runtime("dan") / ".env"
    crew.started("dan", "others", ENV_FILE=str(own))
    own.write_text(f"SOME_FILE={old}\n")
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert _why(out) == [] and f"provider: {own} still names the old file, {old}, in line 1, so change that there first.\n" in out


@pytest.mark.parametrize("where", ["its .env", "a connector", "fleet.yaml", "a file that a variable names", "a variable"])
def test_a_text_that_may_mean_the_old_file_is_said_not_to_tell(crew, files, set_key, where):  # noqa: F811
    """It has the file's name, but where the path begins is not told, or only from a folder that this cannot know."""
    _old, new = files
    theirs = crew.contexts[1]
    folder, said = theirs.paths.bot_runtime("dan"), "--key ./keys/old.json"
    if where == "its .env":
        (folder / ".env").write_text(f"A=1\nOPTIONS='{said}'\n")
        says = f"line 2 of {folder / '.env'}"
    elif where == "a connector":
        (folder / ".mcp.json").write_text(json.dumps({"mcpServers": {"it": {"args": ["-v", "/made-up:/app", "/app/old.json"]}}}, indent=1))
        says = f"line 7 of {folder / '.mcp.json'}"
    elif where == "fleet.yaml":
        theirs.fleet.bots["dan"].env["OPTIONS"] = said
        says = f"the env: of dan in {theirs.paths.fleet_yaml}"
    elif where == "a variable":
        crew.started("dan", "others", OPTIONS=said)
        says = "OPTIONS of dan of others"
    else:
        (folder / "its.toml").write_text("# old.json\nkey_file = 'keys/old.json'\n")
        crew.started("dan", "others", CONFIG=str(folder / "its.toml"))
        says = f"line 2 of {folder / 'its.toml'}"
    one, = json.loads(set_key("yes", "yes", words=(NAME, "--file", str(new)), as_json=True)[1])["data"]["keys"]
    assert one["not_looked_in"] == [NOT_TOLD.format(says)] and one["keep_the_old_one"] == []


@pytest.mark.parametrize("name", ["old.json", "a$b *`(1)?.json", "end}", "it's.json", "cl\N{LATIN SMALL LETTER E WITH ACUTE}.json"])
def test_each_place_that_names_the_old_file_is_told_with_its_line(crew, files, set_key, tmp_path, name):  # noqa: F811
    """Also in a file that a start file names, and in whatever characters a path has. What Claude remembers names nothing."""
    _old, new = files
    (old := tmp_path / name).write_text(OLD_TEXT)
    crew.level.write_text(key_line(NAME, str(old)) + "\n" if "'" not in name else f'{NAME}="{old}"\n')
    for bot in ("writer", "tester"):
        crew.started(bot, **{NAME: str(old)})
    (more := tmp_path / "more.env").write_text(f"\nexport SOME_FILE={shlex.quote(str(old))}\n")
    (config := tmp_path / "config.json").write_text(json.dumps({"key": {"file": str(old)}}, indent=1, ensure_ascii=False))
    (crew.home / ".claude.json").write_text(json.dumps({"projects": {str(old): {"history": [str(old)]}}}))
    theirs = crew.contexts[1]
    (theirs.paths.bot_runtime("dan") / ".env").write_text(f"# {old}\n. {more}\n")
    (theirs.paths.bot_runtime("dan") / ".mcp.json").write_text(json.dumps({"mcpServers": {"it": {"args": ["-c", str(config)]}}}))
    theirs.fleet.bots["dan"].env["SOME_FILE"] = str(old)
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert _why(out) == [
        f"{more} still names the old file, {old}, in line 2, so change that there first.",
        f"{config} still names the old file, {old}, in line 3, so change that there first.",
        f"the env: of dan in {theirs.paths.fleet_yaml} still names the old file, {old}, so change that first, and run "
        "`claudlobby host update apply`."]


@pytest.mark.parametrize("typed", ["made-up-key-typed-in-the-line-1234", "/made0up/key+typed0in0the0line1234==",
                                   "//made0up0key+typed0in0the0line1234=="])
def test_a_key_in_the_line_where_the_path_goes_is_not_shown(crew, files, set_key, typed):  # noqa: F811
    _old, new = files
    crew.level.write_text(key_line(NAME, typed) + "\n")
    for bot in ("writer", "tester"):
        crew.started(bot)
    crew.started("dan", "others", HANDED_ON=f"https://made-up:{typed}@example.com")
    out, shown = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1:]
    assert _why(out) == [f"dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}.", (
        "a value that the bots had for it leads to no file, so what its key was cannot be told. It is not shown, since it may be a "
        "key itself.")]
    assert typed not in out + shown and "Older file" not in out


@pytest.mark.parametrize("of", ["the old file", "the new file", "a variable", "a file of a variable", "a start file",
                                "a file that one names", *IN_BYTES])
def test_a_key_that_openssl_cannot_open_may_be_the_same_one(crew, files, set_key, pem, of):  # noqa: F811
    """As one with a passphrase. The new one itself is not said to be one that may be the old one."""
    old, new = files
    closed = _openssl("pkcs8", "-topk8", "-passout", "pass:made-up", key=pem.read_text() if " file" in of[:12] else OLD_KEY)
    says, keep = "what may be a private key in {}, since it has a passphrase or a form that does not tell", []
    if of == "the old file":
        old.write_text(closed)
        crew.started("dan", "others", HANDED_ON=closed)
        says = "a copy of the old key in another form, since openssl cannot open the old one"
        keep = [f"dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}", MAY_BE]
    elif of == "the new file":
        new.write_text(closed)
        crew.started("dan", "others", HANDED_ON=closed)
        (crew.contexts[1].paths.fleet_config_dir / "other.pem").write_text(closed)
        crew.contexts[1].fleet.bots["dan"].secret_files["ITS_KEY"] = "other.pem"
        says, keep = "", [MAY_BE, "this one is not known to work"]
    elif of == "a variable":
        crew.started("dan", "others", HANDED_ON=closed)
        says = says.format("the HANDED_ON that dan of others runs with")
    else:
        theirs = crew.contexts[1]
        (other := theirs.paths.fleet_config_dir / "other.pem").write_text(closed)
        if of in IN_BYTES:
            other.write_bytes(IN_BYTES[of])
        if of in ("a file of a variable", *IN_BYTES):
            crew.started("dan", "others", SOME_FILE=str(other))
        elif of == "a start file":  # and in the older of the two forms that a passphrase is used in
            other.write_text(_openssl("ec", "-aes128", "-passout", "pass:made-up", key=OLD_KEY))
            theirs.fleet.bots["dan"].secret_files["ITS_KEY"] = "other.pem"
        else:
            (theirs.paths.bot_runtime("dan") / ".env").write_text(f"SOME_FILE={other}\n")
        says = says.format(other)
    one, = json.loads(set_key("yes", "yes", words=(NAME, "--file", str(new)), as_json=True)[1])["data"]["keys"]
    assert (one["not_looked_in"], one["keep_the_old_one"]) == ([says] * bool(says), keep)


def test_an_old_file_with_more_than_a_key_in_it_is_looked_for_as_a_whole(crew, files, set_key):  # noqa: F811
    """What of it is the key cannot be told, so it says that it did not look for a part of it."""
    old, new = files
    old.write_text("user = made-up-user\npassword = made0up0old0password\n")
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert "It could not look at:\n  - a text with only a part of the old file in it, since which part of it is the key" in out


def test_an_older_file_that_only_a_line_or_a_bot_has_is_known_too(crew, files, set_key, tmp_path):  # noqa: F811
    old, new = files
    for name in ("first", "another"):
        (tmp_path / name).write_text(OLDER_KEY)
    crew.level.write_text("".join(key_line(NAME, str(one)) + "\n" for one in (tmp_path / "first", old)))
    crew.started("tester", **{NAME: str(tmp_path / "another")})
    crew.started("dan", "others", A=str(tmp_path / "first"), B=str(tmp_path / "another"))
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as A and B, until it restarts: {OTHERS}.\n" in out
    assert f"still there: {tmp_path / 'another'}, {tmp_path / 'first'}, {old}. Leave them there until" in out


@pytest.mark.parametrize("what", ["a copy that cannot be read", "the folder", "what a save that was killed left"])
def test_an_older_copy_of_one_bots_level_counts_when_the_path_is_typed_too(crew, files, set_key, what):  # noqa: F811
    old, new = files
    copy = dotenv.set_key_file(crew.root, FLEET, NAME, OLDER_KEY.encode(), bot="writer")
    if what == "what a save that was killed left":
        copy = copy.rename(copy.with_name(dotenv.key_file_copy(NAME) + "made0up"))
        crew.started("dan", "others", SOME_FILE=str(copy))
        says = "dan of others runs with it, as SOME_FILE"
    elif what == "the folder":
        copy.parent.chmod(0)
        says = f"{copy.parent} could not be looked in, and may have older files of it"
    else:
        copy.chmod(0)
        says = f"the old file, {copy}, could not be read or has nothing in it, so what its key was cannot be told"
    one, = json.loads(set_key(str(new), "yes", "yes", words=(NAME, "--bot", "writer"), as_json=True)[1])["data"]["keys"]
    copy.parent.chmod(0o700)
    assert any(says in why for why in one["keep_the_old_one"])
    assert one["older_files"] == [str(old), *([str(copy)] if what != "the folder" else [])]


ITS = {"client_secret": "made0up0client0secret", "refresh_token": "made0up0token"}


@pytest.mark.parametrize("before, now", [
    (json.dumps(ITS, indent=2), json.dumps(ITS)), (json.dumps(ITS), json.dumps(ITS) + "  # fetched again"),
    (json.dumps(ITS) + "  # mine", json.dumps(ITS))])
def test_the_same_file_in_another_layout_has_the_same_key(crew, files, set_key, before, now):  # noqa: F811
    """Also when none of it is a private key, so that nothing tells which part of it is the key."""
    old, new = files
    old.write_text(before)
    new.write_text(now)
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert "  - this one looks like the same key.\n" in out.replace("provider: this", "provider:\n  - this") and CAN_GO not in out


def test_every_older_copy_is_named_and_a_bot_that_names_one_counts(crew, files, set_key, pem):  # noqa: F811
    old, new = files
    set_key("yes", "yes", words=(NAME, "--file", str(new)))
    first, = _copies(crew)
    first.write_text(OLDER_KEY)
    (second := first.with_name(f"{NAME}.2026-12-24-000000")).write_text(OLD_TEXT)
    (third := first.with_name(f"{NAME}.2026-12-23-000000")).write_bytes(new.read_bytes())  # the new key, from an earlier try
    crew.level.write_text(key_line(NAME, str(second)) + "\n")
    crew.started("dan", "others", SOME_FILE=str(first), ANOTHER_FILE=str(third))
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.\n" in out
    older = ", ".join(sorted(map(str, (first, second, third))))
    assert f"Older files of {NAME}, still there: {older}. Leave them there until" in out


@pytest.mark.parametrize("given", ["the same file", "the same content", "the same key in another form", "its own copy"])
def test_the_same_key_again_is_never_one_to_delete(crew, files, set_key, pem, given):  # noqa: F811
    old, new = files
    if given == "its own copy":
        set_key("yes", "yes", words=(NAME, "--file", str(new)))
        copy, = _copies(crew)
        (older := copy.with_name(f"{NAME}.2025-01-01-000000")).write_text(OLD_TEXT)
        for file in (copy, new):
            status, out, _shown = set_key(words=(NAME, "--file", str(file)))
            assert status == 0 and f"{NAME} already named a file with this key for {FLEET}" in out
            assert _copies(crew) == [older, copy]
            assert "Keep the old" not in out and CAN_GO not in out and f"still there: {older}. Leave it" in out
            assert ("The file that you gave still has" in out) == (file == new)  # the bots read the other
        return
    before = {"the same file": new, "the same content": old, "the same key in another form": old}[given]
    before.write_text(_in_another_form(pem.read_text()) if given == "the same key in another form" else new.read_text())
    crew.level.write_text(key_line(NAME, str(before)) + "\n")
    (older := crew.root / "state/keys" / FLEET / f"{NAME}.2025-01-01-000000").parent.mkdir(parents=True, mode=0o700)
    older.write_text(OLD_TEXT)  # another key, which nothing uses any more: that says nothing of the one before this
    for bot in ("writer", "tester"):
        crew.started(bot)
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"Keep the old {NAME} valid at its provider: this one looks like the same key.\n" in out and CAN_GO not in out
    assert f"Older files of {NAME}, still there: {', '.join(sorted(map(str, (before, older))))}. Leave them" in out
    assert crew.restarts == ["tester", "writer"]
    assert ("The file that you gave still has" in out) == (before != new)
    if given == "the same file":  # and what still uses that other key is told all the same
        crew.started("dan", "others", SOME_FILE=str(older))
        crew.level.write_text(key_line(NAME, str(before)) + "\n")
        out = set_key("yes", "", words=(NAME, "--file", str(new)))[1]
        assert "  tester runs with another file. It reads the new key when it is restarted: " in out and _why(out) == [
            "this one looks like the same key.", f"dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.",
            "tester has not been seen with this one.", "writer has not been seen with this one."]


@pytest.mark.parametrize("gone", [True, False])
def test_an_old_file_that_cannot_be_read_keeps_its_key(crew, files, set_key, tmp_path, gone):  # noqa: F811
    old, new = files
    (link := tmp_path / "link.json").symlink_to(old)
    old.unlink() if gone else old.chmod(0)
    (own := crew.contexts[1].paths.bot_runtime("dan") / ".env").write_text(f"SOME_FILE={link}\n")
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"the old file, {old}, could not be read or has nothing in it, so what its key was cannot be told" in out
    assert f"{own} still names the old file, {old}, in line 1" in out
    assert (f"still there: {old}" in out) == (not gone)


def test_an_old_file_that_is_moved_away_while_the_question_is_open_is_still_looked_for(crew, files, set_key):  # noqa: F811
    old, new = files
    crew.started("dan", "others", HANDED_ON=OLD_TEXT)
    out = set_key(lambda: old.unlink() or "yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}.\n" in out


@pytest.mark.parametrize("which", ["the copy", "the level's file"])
def test_a_file_that_is_written_with_the_number_of_the_deleted_old_one_is_not_that(
        crew, files, set_key, tmp_path, monkeypatch, which):  # noqa: F811
    """A disk gives a deleted file's number to a new one, by chance. Here a second name keeps the old file, and that is what
    the new file is put in, so that it has its number each time."""
    old, new = files
    os.link(old, spare := tmp_path / "spare")
    number, writer = old.stat().st_ino, dotenv._write_config

    def write(destination, content, *, replace, **more):
        writer(destination, content, replace=replace, **more)
        if replace == (which != "the copy"):
            spare.write_bytes(content)
            spare.chmod(0o600)
            os.replace(spare, destination)

    monkeypatch.setattr(dotenv, "_write_config", write)
    crew.started("dan", "others", SOME_FILE=str(crew.level))
    out = set_key(lambda: old.unlink() or "yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert (_copies(crew)[0] if which == "the copy" else crew.level).stat().st_ino == number
    assert "you can delete it at its provider" in out and "still names" not in out


def test_a_link_that_is_moved_while_the_question_is_open_still_tells_the_old_file(crew, files, set_key, tmp_path):  # noqa: F811
    old, new = files
    (link := tmp_path / "current.json").symlink_to(old)
    crew.level.write_text(key_line(NAME, str(link)) + "\n")
    for bot in ("writer", "tester"):
        crew.started(bot)
    crew.started("dan", "others", SOME_FILE=str(old))
    out = set_key(lambda: old.unlink() or link.unlink() or link.symlink_to(new) or "yes", "yes",
                  words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.\n" in out


def test_a_path_to_no_file_leaves_the_old_key_wanted(crew, files, set_key, tmp_path):  # noqa: F811
    out = set_key(str(tmp_path / "not-there.json"), "yes", "yes", words=(NAME,))[1]
    assert "valid at its provider: this one is not known to work.\n" in out and f"still there: {files[0]}. Leave it" in out


def test_a_file_that_changes_while_it_is_tested_is_not_known_to_work(crew, files, set_key, fake):  # noqa: F811
    _old, new = files
    before = new.read_bytes()
    fake.on("POST", GOOGLE_TOKEN, fn=lambda _req: new.write_text("another") and (
        200, {}, {"access_token": "not-a-real-access-token"}))
    out, shown = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1:]
    assert "the file changed while it was tested" in shown and "this one is not known to work" in out
    assert _copies(crew)[0].read_bytes() == before


def test_a_save_that_fails_leaves_no_copy(crew, files, set_key, monkeypatch):  # noqa: F811
    old, new = files

    def full(*_args, last_check, **_more):
        assert len(_copies(crew)) == 1  # which is there first, so that no bot gets a path to nothing
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(dotenv, "edit", lambda *args, check_only=False, **more: check_only or full(*args, **more))
    status, out, _shown = set_key("yes", words=(NAME, "--file", str(new)))
    assert status == 6 and "the key was not saved" in out and _copies(crew) == [] and read(crew.level)[NAME] == str(old)


def test_a_save_that_is_interrupted_leaves_no_copy(crew, files, set_key, monkeypatch):  # noqa: F811
    """Also by a Ctrl-C between the moment that the copy is there and the one that its path is known."""
    old, new = files

    def stop(path):
        assert path.exists()
        signal.raise_signal(signal.SIGINT)
    monkeypatch.setattr(dotenv, "_sync_parent", stop)
    assert "interrupted; nothing was changed" in set_key("yes", words=(NAME, "--file", str(new)))[1]
    assert _copies(crew) == [] and read(crew.level)[NAME] == str(old)


def test_a_bot_whose_shell_cannot_open_the_copy_is_named_before_the_yes(crew, files, set_key):  # noqa: F811
    _old, new = files
    bot = crew.fleet.bots["writer"]
    bot.isolation, crew.fleet.bots["tester"].sandbox.enabled = replace(bot.isolation, shared_config=True), True
    assert "Not for" not in set_key("", words=(NAME, "--file", str(new)))[2]  # it takes both
    bot.sandbox.enabled = True
    shown = set_key("", words=(NAME, "--file", str(new)))[2]
    assert "\n  Not for    the shell of writer: with isolation and the sandbox on" in shown
    assert "Not for" not in set_key(str(new), "", words=(NAME,))[2] and _copies(crew) == []


@pytest.mark.parametrize("what, why", [("made-up-typed-here", "No such file or directory"), ("folder", "it is no plain file"),
                                       ("empty", "the file has nothing in it"), ("a\0b", "could not be read (ValueError)")])
def test_what_is_no_file_with_a_key_is_refused(crew, files, set_key, tmp_path, monkeypatch, what, why):  # noqa: F811
    """And not repeated, since it can be a key that was typed there."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "folder").mkdir()
    (tmp_path / "empty").write_text("\n")
    before = crew.level.read_text()
    status, out, shown = set_key(words=(NAME, "--file", what))
    assert status in (2, 6) and why in out and "nothing was changed" in out and str(tmp_path / what) not in out + shown
    assert crew.level.read_text() == before and not os.path.lexists(crew.root / "state/keys")


@pytest.mark.parametrize("before", ["a folder", "a file"])
def test_a_folder_that_is_typed_is_a_value_like_any_other(crew, files, set_key, tmp_path, before):  # noqa: F811
    """Unless it takes the place of a file, which can have a key in it."""
    old, _new = files
    if before == "a folder":
        crew.level.write_text(key_line(NAME, str(crew.home)) + "\n")
    out = set_key(str(tmp_path), "yes", "yes", words=(NAME,))[1]
    assert f"{NAME} is saved" in out and CAN_GO not in out
    assert ("Keep the old" in out, f"Older file of {NAME}, still there: {old}. Leave it" in out) == (before == "a file",) * 2
