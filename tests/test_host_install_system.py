"""The system step's settled note: the root system card writes it only when a system request
completed for an account and removes it when the next one is admitted; that account's own
update-status reads it (``system``), writing nothing and never refusing."""
import copy
import json
import os
from pathlib import Path
import shutil
import socket
import tempfile
from types import SimpleNamespace

import pytest

from tests import test_linux_system_preinstall as root_card
from tests.test_host_install import REQUEST_ID, payload, update_frame
from tests.test_host_install_ingress import NODE_KEY, _read, _served, _exact_for, invoke

OTHER = "33333333-3333-4333-8333-333333333333"


def run_worker(module, value, plan, monkeypatch, *, request_id=None, fail=False, seen=None):
    """One admitted system worker run; ``fail`` makes its first native effect fail."""
    manager = copy.deepcopy(plan["manager"])
    monkeypatch.setattr(module, "manager_plan", lambda selected: copy.deepcopy(manager))

    def native(argv, effect=False):
        if seen is not None:
            seen.append(_note(module).exists())
        if fail:
            return 1
        manager["linger"] = True
        return 0
    monkeypatch.setattr(module, "native", native)
    request_id = request_id or value["request_id"]
    module.private_worker(request_id, module.artifact_path(value["artifact_sha256"]), None)
    return module.load(request_id)


def _admit_again(module, value, request_id):
    """The same system proposal admitted again under another request id."""
    record = module.load(value["request_id"])
    again = {key: item for key, item in record.items()
             if key not in ("invocation_id", "manager_observation", "native_returncode", "code")}
    again.update(request_id=request_id, state="dispatched", dispatch={"boot_id": module.boot_id()})
    module.save(again)


def _note(module):
    return module.SETTLED / (str(root_card.selection()["uid"]) + ".json")


def test_a_completed_system_request_leaves_its_accounts_settled_note(tmp_path, monkeypatch):
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    record = run_worker(module, value, plan, monkeypatch)
    assert record["state"] == "completed" and "settled" not in record
    note = _note(module)
    assert oct(note.stat().st_mode & 0o777) == oct(0o644) and oct(module.SETTLED.stat().st_mode & 0o777) == oct(0o755)
    value_read = json.loads(note.read_bytes())
    selected = root_card.selection()
    assert value_read == {"schema_version": 1, "kind": "system", "request_id": value["request_id"],
                          "artifact_sha256": value["artifact_sha256"], "account": selected["account"],
                          "uid": selected["uid"], "home": selected["home"], "node_key": selected["node_key"],
                          "completed_at": value_read["completed_at"]}
    assert note.read_bytes() == module.canonical(value_read)
    assert [path.name for path in module.SETTLED.iterdir()] == [note.name]


def test_the_next_admitted_system_request_removes_the_note_before_any_effect(tmp_path, monkeypatch):
    """A later run that fails leaves no note: its account reads unsettled until one completes."""
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    run_worker(module, value, plan, monkeypatch)
    assert _note(module).exists()
    _admit_again(module, value, OTHER)
    seen = []
    record = run_worker(module, value, plan, monkeypatch, request_id=OTHER, fail=True, seen=seen)
    assert record["state"] == "failed_partial" and "settled" not in record
    assert seen == [False] and not _note(module).exists()


def test_a_note_that_cannot_be_written_leaves_the_completed_request_as_it_is(tmp_path, monkeypatch):
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    def unwritable(record):
        raise OSError("read-only file system")
    monkeypatch.setattr(module, "settle", unwritable)
    record = run_worker(module, value, plan, monkeypatch)
    assert record["state"] == "completed" and "settled" not in record and not _note(module).exists()


def test_a_settled_path_that_is_not_a_folder_refuses_the_run_before_any_effect(tmp_path, monkeypatch):
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    module.SETTLED.write_text("not a folder")
    effects = []
    monkeypatch.setattr(module, "native", lambda argv, effect=False: effects.append(argv) or 0)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    record = module.load(value["request_id"])
    assert (record["state"], record["code"]) == ("failed_partial", "unsafe_settled") and effects == []


@pytest.mark.parametrize("mode", [0o700, 0o750])
def test_roots_settled_folder_with_a_narrower_mode_is_set_back_to_0755(tmp_path, monkeypatch, mode):
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    module.SETTLED.mkdir()
    module.SETTLED.chmod(mode)
    record = run_worker(module, value, plan, monkeypatch)
    assert record["state"] == "completed" and _note(module).exists()
    assert oct(module.SETTLED.stat().st_mode & 0o777) == oct(0o755)


@pytest.mark.parametrize("case", ["not_roots", "a_link", "writable_0777", "group_writable_0775", "sticky_1755"])
def test_a_settled_folder_that_is_not_roots_refuses_the_run_before_any_effect(tmp_path, monkeypatch, case):
    """Another owner, a link, or a mode beyond 0755: a folder others could ever write may hold planted
    entries, so it is refused, never repaired."""
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o755)
    modes = {"writable_0777": 0o777, "group_writable_0775": 0o775, "sticky_1755": 0o1755}
    if case in modes:
        module.SETTLED.mkdir()
        module.SETTLED.chmod(modes[case])
    elif case == "a_link":
        module.SETTLED.symlink_to(elsewhere)
    else:
        module.SETTLED.mkdir(mode=0o700)
        real = module.SETTLED

        class Foreign(type(real)):
            def lstat(self):  # the folder reads as another account's
                info = os.lstat(self)
                if str(self) != str(real):
                    return info
                fields = list(info)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
        monkeypatch.setattr(module, "SETTLED", Foreign(real))
    effects = []
    monkeypatch.setattr(module, "native", lambda argv, effect=False: effects.append(argv) or 0)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    record = module.load(value["request_id"])
    assert (record["state"], record["code"]) == ("failed_partial", "unsafe_settled") and effects == []
    assert list(elsewhere.iterdir()) == []
    if case in modes:
        assert module.SETTLED.stat().st_mode & 0o7777 == modes[case], "refused, not repaired"


# The account's own read.

@pytest.fixture
def reader(tmp_path, monkeypatch):
    """The root card's own note for the fixture account, and the host script set to read it here:
    its folder, a relay socket in a short folder, this test's uid standing in for root."""
    module, source, value, plan, invocation = root_card.admitted_worker_fixture(tmp_path, monkeypatch)
    run_worker(module, value, plan, monkeypatch)
    host = payload()
    run = Path(tempfile.mkdtemp(prefix="cl-", dir="/tmp"))  # a unix socket path is short
    relay = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    relay.bind(str(run / "claudlobby-owner-1001.sock"))
    os.chown(run / "claudlobby-owner-1001.sock", -1, os.getegid())  # this test's group standing in for root's
    os.chmod(run / "claudlobby-owner-1001.sock", 0o600)
    monkeypatch.setattr(host, "SETTLED", str(module.SETTLED))
    monkeypatch.setattr(host, "SETTLED_OWNER", os.geteuid())
    monkeypatch.setattr(host, "SETTLED_GROUP", os.getegid())
    monkeypatch.setattr(host, "RELAY_RUN", str(run))
    monkeypatch.setattr(host, "_root_folders", lambda path: None)
    monkeypatch.setattr(host.platform, "system", lambda: "Linux")
    monkeypatch.setattr(host.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="fixture"))
    try:
        yield SimpleNamespace(host=host, module=module, leaf=value["artifact_sha256"], run=run,
                              read=lambda **change: host.system_settled(
                                  change.get("leaf", value["artifact_sha256"]), change.get("node", NODE_KEY),
                                  Path(change.get("home", "/home/user")), change.get("uid", 1001)))
    finally:
        relay.close()
        shutil.rmtree(run, ignore_errors=True)


def test_the_accounts_read_finds_roots_note_settled(reader):
    assert reader.read() == "settled"


@pytest.mark.parametrize("change", [{"leaf": "c" * 64}, {"node": "nodekey:" + "d" * 64}, {"home": "/home/alice"},
                                    {"uid": 1002}])
def test_another_leaf_node_home_or_account_reads_unsettled(reader, change):
    assert reader.read(**change) == "unsettled"


def test_a_note_for_another_account_name_reads_unsettled(reader, monkeypatch):
    monkeypatch.setattr(reader.host.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="someone"))
    assert reader.read() == "unsettled"


def _note_names(reader, leaf):
    """Root's note, as written by a card whose leaf was `leaf`."""
    note = Path(reader.host.SETTLED) / "1001.json"
    value = json.loads(note.read_bytes())
    value["artifact_sha256"] = leaf
    note.write_bytes(reader.module.canonical(value))


EARLIER = "e" * 64


def _listing(reader, monkeypatch):
    """This script's ledger with one earlier leaf listed. The real one is empty whenever
    CONTRACT last changed; what the read does with an entry is the same for any leaf."""
    ledger = {**reader.host._ledger(), "SUFFICIENT": {EARLIER: ("b" * 64, "the card's wording")}}
    monkeypatch.setattr(reader.host, "_ledger", lambda: ledger)
    return ledger


def test_a_note_for_an_earlier_leaf_the_ledger_lists_reads_optional(reader, monkeypatch):
    """Optional only when asked about the ledger's own leaf: the website asks with the
    leaf it pins, and only this revision's ledger says what an earlier one leaves."""
    _note_names(reader, EARLIER)
    assert EARLIER not in reader.host._ledger()["SUFFICIENT"]
    assert reader.read(leaf=reader.host._ledger()["LEAF"]) == "unsettled"
    ledger = _listing(reader, monkeypatch)
    assert reader.read(leaf=ledger["LEAF"]) == "optional"
    assert reader.read(leaf="c" * 64) == "unsettled"
    _note_names(reader, "c" * 64)  # a leaf the ledger does not list
    assert reader.read(leaf=ledger["LEAF"]) == "unsettled"
    _note_names(reader, ledger["LEAF"])
    assert reader.read(leaf=ledger["LEAF"]) == "settled"


@pytest.mark.parametrize("change", [{"node": "nodekey:" + "d" * 64}, {"home": "/home/alice"}, {"uid": 1002}])
def test_an_earlier_leafs_note_for_another_node_home_or_account_reads_unsettled(reader, monkeypatch, change):
    ledger = _listing(reader, monkeypatch)
    _note_names(reader, EARLIER)
    assert reader.read(leaf=ledger["LEAF"], **change) == "unsettled"


def test_the_answers_are_the_words_the_website_decodes():
    """SYSTEM_WORDS and INGRESS_WORDS are what the readers can answer, and a longer
    system word would need the answer's room recounted."""
    import ast
    from tests.test_host_install import BODY
    host = payload()
    functions = {node.name: node for node in ast.walk(ast.parse(BODY)) if isinstance(node, ast.FunctionDef)}
    for name, words in (("system_settled", host.SYSTEM_WORDS), ("ingress", host.INGRESS_WORDS)):
        returned = [node.value for node in ast.walk(functions[name]) if isinstance(node, ast.Return)]
        answers = {item.value for value in returned
                   for item in ((value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,))
                   if isinstance(item, ast.Constant) and isinstance(item.value, str)}
        assert answers == set(words), name
    assert max(len(f',"system":"{word}"') for word in host.SYSTEM_WORDS) == 21


@pytest.mark.parametrize("listed", [False, True], ids=["exact_leaf", "listed_leaf"])
@pytest.mark.parametrize("damage", ["writable", "private", "not_roots", "extra_key", "a_string_uid", "removed",
                                    "no_relay", "relay_not_a_socket", "relay_group", "relay_mode", "mac"])
def test_a_note_or_relay_that_is_not_exactly_roots_reads_unsettled(reader, monkeypatch, damage, listed):
    note = Path(reader.host.SETTLED) / "1001.json"
    socket_path = reader.run / "claudlobby-owner-1001.sock"
    leaf = reader.leaf
    if listed:
        leaf = _listing(reader, monkeypatch)["LEAF"]
        _note_names(reader, EARLIER)
        assert reader.read(leaf=leaf) == "optional"
    else:
        assert reader.read() == "settled"
    if damage == "writable":
        note.chmod(0o666)
    elif damage == "private":
        note.chmod(0o600)
    elif damage == "not_roots":
        monkeypatch.setattr(reader.host, "SETTLED_OWNER", os.geteuid() + 1)
    elif damage in ("extra_key", "a_string_uid"):
        value = json.loads(note.read_bytes())
        value.update({"extra": True} if damage == "extra_key" else {"uid": "1001"})
        note.write_bytes(reader.module.canonical(value))
    elif damage == "removed":
        reader.module.unsettle(root_card.selection())
        assert not note.exists()
    elif damage == "no_relay":
        socket_path.unlink()
    elif damage == "relay_not_a_socket":
        socket_path.unlink()
        socket_path.write_text("")
    elif damage == "relay_group":
        monkeypatch.setattr(reader.host, "SETTLED_GROUP", os.getegid() + 1)
    elif damage == "relay_mode":
        socket_path.chmod(0o660)
    else:
        monkeypatch.setattr(reader.host.platform, "system", lambda: "Darwin")
    assert reader.read(leaf=leaf) == "unsettled"


def test_the_read_copies_the_root_cards_own_locations():
    host, root = payload(), root_card.payload()
    assert host.SETTLED == str(root.SETTLED) and host.RELAY_RUN == root.RELAY_RUN
    assert str(Path(host.RELAY_RUN) / "claudlobby-owner-1001.sock") == root.relay_socket(1001)


def test_update_status_reads_the_leaf_key_only_with_a_node():
    host = payload()
    leaf = "e" * 64
    value = _read(host, update_frame(ingress_node_key=NODE_KEY, system_leaf_sha256=leaf), "update-status")
    assert value == {"schema_version": 1, "expected_uid": os.getuid(), "ingress_node_key": NODE_KEY,
                     "system_leaf_sha256": leaf}
    for bad in (update_frame(system_leaf_sha256=leaf), update_frame(ingress_node_key=NODE_KEY, system_leaf_sha256="E" * 64),
                update_frame(ingress_node_key=NODE_KEY, system_leaf_sha256=leaf[:-1]),
                update_frame(ingress_node_key=NODE_KEY, system_leaf_sha256=None)):
        with pytest.raises(host.Refusal) as refused:
            _read(host, bad, "update-status")
        assert (refused.value.code, refused.value.exit_code) == ("invalid_request", 2)
    for action, own in (("update", {"expected_installed_revision": "a" * 40, "target_revision": "b" * 40}),
                        ("update-continue", {"request_id": REQUEST_ID})):
        with pytest.raises(host.Refusal):
            _read(host, update_frame(**own, ingress_node_key=NODE_KEY, system_leaf_sha256=leaf), action)


def test_update_status_answers_system_only_when_asked(tmp_path):
    """On a computer with no note (this test's): ``unsettled``, beside today's answer and ``ingress``."""
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    served = _served(_exact_for(home))
    result, plain, _reads = invoke(tmp_path, home, update_frame(ingress_node_key=NODE_KEY), served)
    assert result.returncode == 0 and "system" not in plain
    result, answer, _reads = invoke(tmp_path, home, update_frame(ingress_node_key=NODE_KEY,
                                                                 system_leaf_sha256="e" * 64), served)
    assert result.returncode == 0 and answer["system"] == "unsettled", answer
    assert {key: item for key, item in answer.items() if key != "system"} == plain


def test_the_carrier_document_names_the_system_key_and_its_answers():
    carrier = (Path(__file__).resolve().parents[1] / "documentation/architecture/owner-ssh-carrier.md").read_text()
    section = carrier.split("## Updating a started computer\n", 1)[1].split("\n## ", 1)[0]
    row = next(line for line in section.splitlines() if line.startswith("| `update-status`"))
    assert "`system_leaf_sha256` (optional, with `ingress_node_key`)" in row
    assert "`system` (`settled`, `optional` or `unsettled`)" in row
