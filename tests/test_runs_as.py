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


def test_the_name_alone_proves_nothing(notes):
    """Anybody can call an account so on a computer that was set up by hand."""
    assert not runs_as._noted(os.getuid(), runs_as.TEAM_ACCOUNT, HOME)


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
    elif spoil == "too long":
        path.write_text(" " * 5000 + path.read_text())
    elif spoil == "no json":
        path.write_text("account: claudlobby")
    elif spoil == "a folder others may write":
        notes.folder.parent.chmod(0o777)
    else:
        monkeypatch.setattr(runs_as, "_ROOT", os.getuid() + 1)
    assert not runs_as._noted(1001, "claudlobby", HOME)


@pytest.mark.parametrize("free, groups, ask, says", [
    (True, ["users"], True, "free"), (True, ["sudo"], True, "free"),
    (False, ["users", "sudo"], True, "password"), (False, ["admin"], True, "password"), (False, ["wheel"], True, "password"),
    (False, ["users"], True, "not_seen"), (False, [], True, "not_seen"),
    (True, ["users"], False, "not_seen"), (True, ["sudo"], False, "password"),  # not asked: only the groups count
])
def test_administrator_rights_are_what_the_computer_shows(monkeypatch, free, groups, ask, says):
    asked = []
    monkeypatch.setattr(runs_as, "_without_password", lambda: asked.append(True) or free)
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: list(range(len(groups))))
    monkeypatch.setattr(runs_as.grp, "getgrgid", lambda number: type("Group", (), {"gr_name": groups[number]}))
    assert runs_as._administrator("user", 0, ask=ask) == says and bool(asked) is ask


def test_groups_that_cannot_be_read_show_nothing(monkeypatch):
    monkeypatch.setattr(runs_as, "_without_password", lambda: False)
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: [4711])
    monkeypatch.setattr(runs_as.grp, "getgrgid", lambda number: (_ for _ in ()).throw(KeyError(number)))
    assert runs_as._administrator("user", 0, ask=True) == "not_seen"


@pytest.mark.parametrize("ends", [FileNotFoundError("sudo"), subprocess.TimeoutExpired("sudo", 10), 0, 1])
def test_sudo_is_never_waited_for_and_a_computer_without_it_gives_none(monkeypatch, ends):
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


def test_the_bots_own_account_is_not_tried_with_sudo(notes, monkeypatch):
    """Each refused try would stand in the computer's log as an attempt by that account."""
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(runs_as.pwd, "getpwuid", lambda uid: type("Account", (), {
        "pw_name": "claudlobby", "pw_uid": uid, "pw_gid": me.pw_gid, "pw_dir": HOME}))
    monkeypatch.setattr(runs_as, "_without_password", lambda: pytest.fail("sudo was tried"))
    monkeypatch.setattr(runs_as.os, "getgrouplist", lambda name, gid: [])
    notes(uid=os.getuid())
    assert LOOK() == {"account": "claudlobby", "team_account": True, "administrator": "not_seen"}


def test_any_other_account_is_named_as_it_is(notes, monkeypatch):
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(runs_as, "_without_password", lambda: True)
    assert LOOK() == {"account": me.pw_name, "team_account": False, "administrator": "free"}


@pytest.mark.parametrize("administrator, says", [
    ("not_seen", "Run commands on this computer as ada."),
    ("password", "Run commands on this computer as ada, which has administrator rights behind its password."),
    ("free", "Run commands on this computer as ada, with administrator rights."),
])
def test_the_sentence_never_says_that_rights_are_absent(administrator, says):
    assert runs_as.sentence({"account": "ada", "team_account": False, "administrator": administrator}) == says
