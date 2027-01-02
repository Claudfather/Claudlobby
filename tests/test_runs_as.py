"""Which account a card says the bots run in, and what it says of administrator rights."""
import json
import os
import pwd
import subprocess

import pytest

from claudlobby import runs_as

LOOK = runs_as.facts  # the look itself: every test gets a fixed answer in its place (conftest)
HOME = "/home/user"


@pytest.fixture
def notes(tmp_path, monkeypatch):
    """The root step's folder, in a place where this account stands in for root."""
    folder = tmp_path / "var/lib/settled"
    folder.mkdir(parents=True, mode=0o755)
    for part in (tmp_path, tmp_path / "var", tmp_path / "var/lib", folder):
        part.chmod(0o755)
    monkeypatch.setattr(runs_as, "SETTLED", folder)
    monkeypatch.setattr(runs_as, "_TOP", tmp_path)
    monkeypatch.setattr(runs_as, "_ROOT", os.getuid())

    def note(uid=1001, mode=0o644, **said):
        path = folder / f"{uid}.json"
        path.write_text(json.dumps({"schema_version": 1, "kind": "system", "request_id": "r", "artifact_sha256": "0" * 64,
                                    "account": "claudlobby", "uid": uid, "home": HOME, "node_key": "nodekey:0",
                                    "completed_at": 1800000000, **said}))
        path.chmod(mode)
        return path
    note.folder = folder
    return note


def test_the_root_steps_note_makes_an_account_the_bots_own(notes):
    assert not runs_as._noted(1001, "claudlobby", HOME), "no note, no proof"
    notes()
    assert runs_as._noted(1001, "claudlobby", HOME)


@pytest.mark.parametrize("uid, name, home", [(1002, "claudlobby", HOME), (1001, "somebody", HOME),
                                             (1001, "claudlobby", "/srv/elsewhere")])
def test_a_note_counts_only_for_the_account_it_names(notes, uid, name, home):
    notes()
    assert not runs_as._noted(uid, name, home)


@pytest.mark.parametrize("said", [{"account": "somebody"}, {"kind": "browser"}, {"schema_version": 2}, {"schema_version": True},
                                  {"uid": "1001"}, {"home": "/srv/elsewhere"}])
def test_a_note_that_says_something_else_proves_nothing(notes, said):
    notes(**said)
    # Also when the account is named as the note has it: only the account that the setup makes for bots counts.
    assert not runs_as._noted(1001, said.get("account", "claudlobby"), HOME)


def _account(monkeypatch, name, groups=()):
    """This test's account under another ``name``, in ``groups``."""
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(runs_as.pwd, "getpwuid", lambda uid: type("Account", (), {
        "pw_name": name, "pw_uid": uid, "pw_gid": me.pw_gid, "pw_dir": HOME}))
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: list(range(len(groups))))
    monkeypatch.setattr(runs_as.grp, "getgrgid", lambda number: type("Group", (), {"gr_name": groups[number]}))


def test_the_name_alone_proves_nothing(notes, monkeypatch):
    """Anybody can call an account so on a computer that was set up by hand: without the root step's note for this very
    account it is not the bots' own, and a note for another account's number changes nothing."""
    _account(monkeypatch, runs_as.TEAM_ACCOUNT)
    notes(uid=os.getuid() + 1)
    assert LOOK() == {"account": "claudlobby", "team_account": False, "administrator": "not_seen"}


@pytest.mark.parametrize("spoil", ["others may write it", "a link", "two names", "too long", "no json", "a folder others may write",
                                   "not root's"])
def test_only_a_plain_note_of_roots_under_roots_folders_counts(notes, monkeypatch, spoil):
    path = notes()
    if spoil == "others may write it":
        path.chmod(0o666)
    elif spoil == "a link":
        real = path.with_name("real")
        path.rename(real)
        path.symlink_to(real)
    elif spoil == "two names":
        os.link(path, path.with_name("other"))
    elif spoil == "too long":  # a whole note with room after it: only its length speaks against it
        path.write_text(path.read_text() + " " * 5000)
        assert json.loads(path.read_text()[:4097])["account"] == "claudlobby"
    elif spoil == "no json":
        path.write_text("account: claudlobby")
    elif spoil == "a folder others may write":
        notes.folder.parent.chmod(0o777)
    else:  # the folders are root's and the note alone is somebody else's
        looked = os.fstat

        def another(fd):
            info = tuple(looked(fd))
            return os.stat_result(info[:4] + (info[4] + 1,) + info[5:])
        monkeypatch.setattr(runs_as.os, "fstat", another)
    assert not runs_as._noted(1001, "claudlobby", HOME)


@pytest.mark.parametrize("free, groups, says", [
    (True, ["sudo"], "free"), (True, ["users", "wheel"], "free"),
    (False, ["users", "sudo"], "password"), (False, ["admin"], "password"), (False, ["wheel"], "password"),
    # In no administrator group: not seen, and sudo is not asked, whatever it would have said.
    (True, ["users"], "not_seen"), (False, ["users"], "not_seen"), (True, [], "not_seen"),
])
def test_sudo_is_asked_only_about_an_account_in_an_administrator_group(monkeypatch, free, groups, says):
    """A try by any other account would stand in the computer's security log as its attempt to become administrator."""
    asked = []
    monkeypatch.setattr(runs_as, "_without_password", lambda: asked.append(True) or free)
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: list(range(len(groups))))
    monkeypatch.setattr(runs_as.grp, "getgrgid", lambda number: type("Group", (), {"gr_name": groups[number]}))
    assert runs_as._administrator("user", 0) == says
    assert bool(asked) is bool(set(groups) & runs_as.ADMINISTRATOR_GROUPS)


def test_groups_that_cannot_be_read_show_nothing(monkeypatch):
    monkeypatch.setattr(runs_as, "_without_password", lambda: pytest.fail("sudo was tried"))
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: (_ for _ in ()).throw(OSError("no answer")))
    assert runs_as._administrator("user", 0) == "not_seen"


def test_a_group_without_a_name_hides_none_of_the_others(monkeypatch):
    names = {27: "sudo"}
    monkeypatch.setattr(runs_as, "_without_password", lambda: False)
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: [4711, 27])
    monkeypatch.setattr(runs_as.grp, "getgrgid", lambda number: type("Group", (), {"gr_name": names[number]}))
    assert runs_as._administrator("user", 0) == "password"


@pytest.mark.parametrize("ends", [FileNotFoundError("sudo"), subprocess.TimeoutExpired("sudo", 10), 0, 1])
def test_sudo_is_never_waited_for_and_a_computer_without_it_is_never_read_as_free(monkeypatch, ends):
    from claudlobby import owner_address
    seen = []

    def run(argv, **how):
        seen.append((argv, how))
        if isinstance(ends, Exception):
            raise ends
        return subprocess.CompletedProcess(argv, ends)
    monkeypatch.setattr(owner_address.subprocess, "run", run)
    assert runs_as._without_password() is (ends == 0)
    (argv, how), = seen
    assert argv[1:3] == ("-n", "-k") and how["stdin"] == subprocess.DEVNULL and how["timeout"] == 10


def test_the_bots_own_account_in_no_administrator_group_is_not_tried_with_sudo(notes, monkeypatch):
    """The setup puts it in no administrator group, so its card leaves no try of its in the computer's log."""
    _account(monkeypatch, "claudlobby")
    monkeypatch.setattr(runs_as, "_without_password", lambda: pytest.fail("sudo was tried"))
    notes(uid=os.getuid())
    assert LOOK() == {"account": "claudlobby", "team_account": True, "administrator": "not_seen"}


def test_the_bots_own_account_that_somebody_later_put_in_an_administrator_group_says_so(notes, monkeypatch):
    """The note is of the day of the setup. What the account is in today is looked at for every card."""
    _account(monkeypatch, "claudlobby", ["claudlobby", "sudo"])
    monkeypatch.setattr(runs_as, "_without_password", lambda: True)
    notes(uid=os.getuid())
    assert LOOK() == {"account": "claudlobby", "team_account": True, "administrator": "free"}


def test_any_other_account_is_named_as_it_is(notes, monkeypatch):
    _account(monkeypatch, "ada", ["staff", "admin"])
    monkeypatch.setattr(runs_as, "_without_password", lambda: False)
    assert LOOK() == {"account": "ada", "team_account": False, "administrator": "password"}


@pytest.mark.parametrize("name", ["a", "claudlobby", "Ada.L-9_x", "x" * 32])
def test_a_plain_name_is_on_the_card_as_it_is(monkeypatch, name):
    _account(monkeypatch, name)
    known = LOOK()
    assert known["account"] == name and runs_as.sentence(known) == f"Run commands on this computer as {name}."


@pytest.mark.parametrize("name", ["x" * 33, "ada@example.com", "OFFICE\\ada", "ada lovelace", "", "ad\u00e4", "ada\n", "ada;id"])
def test_any_other_name_is_never_cut_or_rewritten_and_the_card_gives_the_accounts_number(monkeypatch, name):
    _account(monkeypatch, name)
    known = LOOK()
    assert known == {"account": None, "team_account": False, "administrator": "not_seen"}
    assert runs_as.sentence(known) == f"Run commands on this computer as account number {os.getuid()}."


def test_an_account_that_the_computer_has_no_name_for_still_gets_its_card(monkeypatch):
    monkeypatch.setattr(runs_as.pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
    monkeypatch.setattr(runs_as, "_without_password", lambda: pytest.fail("sudo was tried"))
    assert LOOK() == {"account": None, "team_account": False, "administrator": "not_seen"}


@pytest.mark.parametrize("account, administrator, says", [
    ("ada", "not_seen", "Run commands on this computer as ada."),
    ("ada", "password", "Run commands on this computer as ada, which has administrator rights behind its password."),
    ("ada", "free", "Run commands on this computer as ada, which has administrator rights without a password."),
    (None, "free", f"Run commands on this computer as account number {os.getuid()}, which has administrator rights"
                   " without a password."),
])
def test_the_sentence_is_about_the_account_and_never_says_that_rights_are_absent(account, administrator, says):
    assert runs_as.sentence({"account": account, "team_account": False, "administrator": administrator}) == says
    assert len(runs_as.sentence({"account": "x" * 32, "team_account": False, "administrator": administrator})) <= 118


def test_the_three_keys_are_all_a_card_carries_of_the_account(notes, monkeypatch):
    _account(monkeypatch, "ada", ["sudo"])
    monkeypatch.setattr(runs_as, "_without_password", lambda: True)
    assert sorted(LOOK()) == ["account", "administrator", "team_account"]
