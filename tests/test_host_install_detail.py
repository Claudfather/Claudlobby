"""update-status asked with detail_version: what it names where it otherwise answers unavailable."""

import fcntl
import json
import os
import shutil

import pytest

from tests.test_host_install import (REQUEST_ID, STATUS_KEYS, _prepared, _record,
                                     invoke_fixture, invoke_update, local_install_source, payload, snapshot, update_frame)  # noqa: F401
from tests import test_linux_system_preinstall as root_card
from tests.test_host_install_ingress import (DNS, EXACT, HOME, NODE_KEY, UID, _http, daemon, daemon_status,  # noqa: F401
                                             invoke as asks_tailscale)

DETAIL = {"fault", "left_off"}
OTHER = "f" * 40


def ask(tmp_path, home, **asked):
    """The answer with detail, after the plain one, and that neither wrote anything."""
    before = snapshot(home)
    _result, plain, _children = invoke_update(tmp_path, home, "update-status", update_frame(**asked))
    result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame(detail_version=1, **asked))
    assert result.returncode == 0 and snapshot(home) == before, answer
    assert set(answer) == STATUS_KEYS | DETAIL | ({"relation"} if "compare_revision" in asked else set())
    return plain, answer


UNAVAILABLE = {"schema_version": 1, "operation": "host-update-status-v1", "state": "unavailable", "code": "unavailable"}


def empty(answer, *but):
    return all(answer[key] is None for key in set(answer) - {"schema_version", "operation", "state", *but})


def test_an_absent_and_a_healthy_computer_answer_as_before_and_name_no_fault(tmp_path, local_install_source):  # noqa: F811
    bare = tmp_path / "bare"; bare.mkdir(mode=0o700)
    plain, answer = ask(tmp_path, bare)
    assert answer == {**plain, "fault": None, "left_off": None} and answer["state"] == "absent"
    home, _family = _prepared(tmp_path, local_install_source, setup="started")
    plain, answer = ask(tmp_path, home, compare_revision=OTHER)
    assert answer == {**plain, "fault": None, "left_off": False} and answer["state"] == "recorded"


def goes_on(tmp_path, home, source):
    """Whether a prepare at the source's version gets through."""
    result = invoke_fixture(tmp_path, home, source, "prepare")
    return json.loads(result.stdout)["state"] == "prepared"


def test_an_install_that_was_cut_off_says_so_and_can_go_on(tmp_path, local_install_source):  # noqa: F811
    _remote, _wheels, revision = local_install_source
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    assert invoke_fixture(tmp_path, home, local_install_source, "prepare", fail_download=True).returncode == 4
    for asked, relation in (({"compare_revision": revision}, "same"), ({"compare_revision": OTHER}, "other"), ({}, None)):
        plain, answer = ask(tmp_path, home, **asked)
        assert plain == UNAVAILABLE
        assert (answer["state"], answer["recorded_revision"], answer.get("relation")) == ("incomplete", revision, relation)
        assert empty(answer, "recorded_revision", "relation")
    install = home / ".local/share/claudlobby-browser/install"
    # Cut off where the next install could not go on either: never called one that can.
    for path, fault in ((install / "src/.git/index.lock", "source_locked"),
                        (install / "src/.git/objects/pack/tmp_pack_x1", "source_locked"),
                        (install / "src/notes", "source_mismatch"), (install / ".update-x1", "unknown_content")):
        path.write_text("left over")
        plain, answer = ask(tmp_path, home, compare_revision=revision)
        assert plain == UNAVAILABLE and (answer["state"], answer["fault"]) == ("blocked", fault), path
        assert not goes_on(tmp_path, home, local_install_source)
        path.unlink()
    assert ask(tmp_path, home)[1]["state"] == "incomplete" and goes_on(tmp_path, home, local_install_source)


def test_an_install_cut_off_before_its_receipt_names_no_version(tmp_path, local_install_source):  # noqa: F811
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    invoke_fixture(tmp_path, home, local_install_source, "prepare", crash="probe")
    family = home / ".local/share/claudlobby-browser"
    assert not (family / "install/preparation.json").exists()
    _plain, answer = ask(tmp_path, home, compare_revision=OTHER)
    assert answer["state"] == "incomplete" and empty(answer)
    for stray in (family / "staging/notes", family / "install/env"):
        stray.mkdir(mode=0o700)
        _plain, answer = ask(tmp_path, home, compare_revision=OTHER)
        assert (answer["state"], answer["fault"]) == ("blocked", "unknown_content")
        assert not goes_on(tmp_path, home, local_install_source)
        stray.rmdir()
    assert goes_on(tmp_path, home, local_install_source)


def test_an_installation_that_cannot_be_used_is_named_by_kind(tmp_path, local_install_source):  # noqa: F811
    home, family = _prepared(tmp_path, local_install_source, setup="in_use")
    install = family / "install"

    def named(fault):
        plain, answer = ask(tmp_path, home)
        assert plain == UNAVAILABLE
        assert (answer["state"], answer["fault"]) == ("blocked", fault) and empty(answer, "fault")
    for path, text, fault in (
            (install / "preparation.json", None, "identity_changed"),
            (install / "bin/claudlobby", "#!/bin/sh\n", "identity_changed"),
            (install / "src/.git/index.lock", "possibly in progress", "source_locked"),
            (family / "notes", "a person's own file", "unknown_content")):
        kept = path.read_text() if path.exists() else None
        path.write_text(text or json.dumps({**json.loads(kept), "data_root": "/elsewhere"}))
        named(fault)
        path.unlink() if kept is None else path.write_text(kept)
    for folder, usual, fault in ((install, 0o700, "unknown_content"), (home / ".local", 0o700, "home_folders")):
        folder.chmod(0o775)
        named(fault)
        folder.chmod(usual)
    for path in (install / "bin/claudlobby", install / "installation.json"):
        path.rename(tmp_path / "away")
        named("identity_changed")
        (tmp_path / "away").rename(path)
    assert ask(tmp_path, home)[1]["state"] == "recorded"  # each was the only thing wrong
    shutil.rmtree(install / "src/.git")
    named("source_mismatch")


def test_an_install_at_work_answers_busy(tmp_path, local_install_source):  # noqa: F811
    home, family = _prepared(tmp_path, local_install_source)
    with (family / "install/preparation.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plain, answer = ask(tmp_path, home)
    assert plain == UNAVAILABLE and answer["state"] == "busy" and empty(answer)


def test_another_claudlobby_on_the_path_and_a_read_that_fails_answer_as_before(tmp_path, local_install_source):  # noqa: F811
    home, family = _prepared(tmp_path, local_install_source, setup="started")
    (family / "data/state/update.json").write_text("{")
    result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame(detail_version=1))
    assert (result.returncode, answer) == (6, UNAVAILABLE)
    executable = tmp_path / "bin/claudlobby"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n"); executable.chmod(0o700)
    result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame(detail_version=1),
                                              path=str(executable.parent))
    assert (result.returncode, answer["state"], answer["code"]) == (4, "refused", "existing_installation")


def test_a_start_written_down_and_never_handed_over_can_go_on(tmp_path, local_install_source):  # noqa: F811
    _remote, _wheels, revision = local_install_source
    home, family = _prepared(tmp_path, local_install_source, setup="in_use")
    for kind, dispatch, held, left in (
            ("start", None, False, True), ("update", None, False, True),
            ("start", None, True, False),  # it is being handed over right now
            ("start", {"state": "pending", "attempt": 1}, False, False),
            ("first_team", None, False, False), ("addition", None, False, False)):  # only its own approval does it
        (family / "data/state/update.json").unlink(missing_ok=True)
        _record(home, revision, kind, job_dispatch=dispatch)
        with (family / "data/state/update.lock").open("r+") as lock:
            if held:
                fcntl.flock(lock, fcntl.LOCK_EX)
            plain, answer = ask(tmp_path, home)
        assert answer["left_off"] is left and answer["update"]["dispatched"] is (dispatch is not None), kind
        assert {key: value for key, value in answer.items() if key not in DETAIL} == plain
        if left:  # and the action a page would offer takes it
            assert payload().continue_refusal(answer["update"], answer["update"]["request_id"]) is None


def test_a_start_handed_over_while_it_is_read_is_not_left_off(tmp_path, monkeypatch):
    """The second read decides: the record may have moved on between the first and the free lock."""
    module = payload()
    (tmp_path / "state").mkdir()
    (tmp_path / "state/update.lock").touch()
    waiting = {"phase": "quiesce", "health_errors": [], "kind": "start", "dispatched": False, "request_id": REQUEST_ID}
    assert module.left_off(waiting, tmp_path) is True
    assert module.left_off({**waiting, "dispatched": True}, tmp_path) is False
    assert module.left_off(None, tmp_path) is False
    (tmp_path / "state/update.lock").unlink()
    assert module.left_off(waiting, tmp_path) is None
    reads = [waiting, {**waiting, "dispatched": True}]
    (tmp_path / "state/update.lock").touch()
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module, "Runner", lambda _deadline: type("R", (), {"close": lambda self: None, "remaining": lambda self: left_s[0]})())
    monkeypatch.setattr(module, "account_profile", lambda _uid: tmp_path)
    monkeypatch.setattr(module, "independent_python", lambda: None)
    monkeypatch.setattr(module.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "installed", lambda *_a: {"head": "a" * 40, "source": None, "receipt": {"ref": "a" * 40},
        "binding": "b" * 64, "setup": "in_use", "interpreter": "same", "data": tmp_path})
    monkeypatch.setattr(module, "read_record", lambda *_a, **_k: reads.pop(0))
    monkeypatch.setattr(module, "ancestor", lambda *_a: True)
    left_s = [10]
    answer = module.update_execute("update-status", {"expected_uid": 1, "detail_version": 1}, 1e12)
    assert reads == [] and answer["left_off"] is False and answer["update"]["dispatched"] is True
    reads[:], left_s[0] = [waiting], 5  # too little time for a second read: it can't be told
    answer = module.update_execute("update-status", {"expected_uid": 1, "detail_version": 1}, 1e12)
    assert reads == [] and answer["left_off"] is None and answer["update"] == waiting


OURS = f"unix:/run/claudlobby-owner-{UID}.sock"
OLD = f"unix:{HOME}/.local/share/claudlobby-browser/data/state/owner/owner.sock"


def _serve(proxy, name=DNS, **more):
    return {"TCP": {"443": {"HTTPS": True}}, "Web": {name + ":443": {"Handlers": {"/": {"Proxy": proxy}}}}, **more}


def _both_names(proxy):
    """Ours under today's name, and ``proxy`` under an older one."""
    today, older = _serve(OURS), _serve(proxy, "old-name.example.ts.net")
    return {**today, "Web": {**today["Web"], **older["Web"]}}


@pytest.mark.parametrize("serve, word, way", [
    (EXACT, "exact", []),
    (None, "differs", []),                       # nothing there: the card can set it
    (_serve(OLD), "differs", []),                # ours from before, which the card replaces
    (_serve(OURS, "old-name.example.ts.net"), "differs", ["older_address"]),
    (_serve(OLD, "old-name.example.ts.net"), "differs", ["older_address"]),
    (_both_names(OURS), "differs", ["older_address"]),  # ours under both: the older one is what is refused
    (_both_names("http://127.0.0.1:3000"), "differs", ["another_program"]),
    (_serve(f"unix:/run/claudlobby-owner-{UID + 1}.sock"), "differs", ["another_account"]),
    (_serve("http://127.0.0.1:3000"), "differs", ["another_program"]),
    ({**_serve(OURS, "old-name.example.ts.net"), "TCP": {"443": {"TCPForward": "127.0.0.1:22"}}}, "differs",
     ["another_program"]),                       # the forward is what stands there
    ({"Web": {DNS + ":443": {"Handlers": {"/": {"Proxy": OURS}, "/more": {"Proxy": OURS}}}}}, "differs",
     ["another_program"]),                       # the name of today, with more on it than ours
    ({"Foreground": {"x1": {"TCP": {"8443": {"HTTPS": True}}}}}, "differs", ["another_program"]),
    ({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}}, "differs", ["another_program"]),
    (_serve(OURS, AllowFunnel={DNS + ":443": True}), "differs", ["funnel"]),
    ({"Unheard": {}}, "differs", [None]),
])
def test_what_is_in_the_way_at_the_private_address(daemon, serve, word, way):  # noqa: F811
    host, _stand_in = daemon({"status": _http(daemon_status()), "serve-config": _http(serve)})
    found = []
    assert host.ingress(NODE_KEY, host.Path(HOME), UID, host.time.monotonic() + 15, found) == word
    assert found == way


def test_the_answer_carries_it_beside_ingress_and_only_with_detail(tmp_path, local_install_source):  # noqa: F811
    home, family = _prepared(tmp_path, local_install_source, setup="started")
    served = {"status": daemon_status(), "serve-config": _serve("http://127.0.0.1:3000")}
    leaf = {"ingress_node_key": NODE_KEY, "system_leaf_sha256": "b" * 64}
    _result, plain, _reads = asks_tailscale(tmp_path, home, update_frame(**leaf), served)
    _result, answer, reads = asks_tailscale(tmp_path, home, update_frame(**leaf, detail_version=1), served)
    assert answer == {**plain, "fault": None, "left_off": False, "ingress_in_way": "another_program"}
    assert (answer["ingress"], answer["system"], reads) == ("differs", "unsettled", ["status", "serve-config"])
    served["serve-config"] = root_card.payload().ingress_after(None, DNS, str(home), os.getuid())
    _result, answer, _reads = asks_tailscale(tmp_path, home, update_frame(**leaf, detail_version=1), served)
    assert (answer["ingress"], answer["ingress_in_way"]) == ("exact", None)
    (family / "notes").mkdir()  # an installation that cannot be used: the address is not read
    _result, answer, reads = asks_tailscale(tmp_path, home, update_frame(**leaf, detail_version=1), served)
    assert answer["state"] == "blocked" and reads == [] and not {"ingress", "system", "ingress_in_way"} & set(answer)


def test_tailscale_itself_can_be_in_the_way(daemon):  # noqa: F811
    host, _stand_in = daemon({"status": _http({**daemon_status(), "BackendState": "Stopped"})})
    found = []
    assert host.ingress(NODE_KEY, host.Path(HOME), UID, host.time.monotonic() + 15, found) == "differs"
    assert found == ["tailscale"]


@pytest.mark.parametrize("value", [2, 0, "1", True, None])
def test_only_version_1_is_read_and_never_beside_the_progress_view(value):
    module = payload()
    base = {"schema_version": 1, "expected_uid": os.getuid()}
    assert module.update_request("update-status", {**base, "detail_version": 1})
    assert not module.update_request("update-status", {**base, "detail_version": value})
    assert not module.update_request("update-status", {**base, "detail_version": 1, "browser_status_version": 2})
    assert not module.update_request("update-continue", {**base, "request_id": REQUEST_ID, "detail_version": 1})


def test_the_carrier_document_names_every_answer():
    from tests.test_host_install import ROOT
    text = (ROOT / "documentation/architecture/owner-ssh-carrier.md").read_text()
    section = text.split("### Asking for the details\n", 1)[1].split("\n#", 1)[0]
    words = {*payload().FAULTS.values(), "source_locked", "home_folders", "incomplete", "blocked", "busy", "left_off", "ingress_in_way",
             "older_address", "another_account", "another_program", "funnel", "tailscale"}
    assert {word for word in words if f"`{word}`" not in section} == set()
