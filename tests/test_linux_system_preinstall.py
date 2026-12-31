"""Standalone root candidate: native effects are always task-owned fixtures."""
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import types

import pytest

from tests.conftest import constructed_env

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "claudlobby/preinstall/linux-system-v1.sh"
SOURCE = ROOT / "claudlobby/preinstall/linux_system_payload.py"
# The official build stamp of the minimum release (plane/native_versions.py MINIMUM).
STAMP = "1.104.7-tfb3b9b296-g0651cc45e"


def payload():
    assert SCRIPT.is_file(), "bounded root payload has not been implemented"
    import shlex

    # Load exactly the Python program the pinned shell invokes. The fixture name
    # keeps the CLI entry idle while tests exercise its real operation functions.
    shell = SCRIPT.read_text()
    command = shell[shell.index("exec /usr/bin/python3 -I -S -B -c "):]
    program = shlex.split(command)[6]
    module = types.ModuleType("linux_system_fixture")
    exec(compile(program, str(SCRIPT), "exec"), module.__dict__)
    return module


def selection():
    return {"account": "fixture", "uid": 1001, "gid": 1001, "home": "/home/user",
            "node_key": "nodekey:" + "a" * 64, "profile_id": "p001"}


def minimal_selection():
    return {key:value for key,value in selection().items() if key in ("account","uid","node_key")}


def request(**changes):
    value = {"schema_version": 1, "request_id": "11111111-1111-4111-8111-111111111111",
             "artifact_sha256": "b" * 64, "selection": minimal_selection(), "kind": "system"}
    value.update(changes)
    return value


def test_unimplemented_payload_is_a_missing_contract_not_native_execution():
    module = payload()
    assert module.validate_request("inspect", request()) == request()


@pytest.mark.parametrize("change", [{"schema_version": True}, {"kind": "shell"}, {"extra": "argv"},
    {"request_id": "../escape"}, {"artifact_sha256": "main"}, {"selection": {**minimal_selection(), "uid": 0}},
    {"selection": {**selection(), "home": "/home/user/../root"}},
    {"selection": {**minimal_selection(), "account": "-other"}}, {"selection": {**selection(), "gid": True}}])
def test_wire_refuses_arbitrary_or_substituted_identity(change):
    module = payload()
    with pytest.raises(module.Refusal):
        module.validate_request("inspect", request(**change))


def test_apply_cannot_supply_replacement_plan():
    module = payload()
    value = request(selection=selection()); value.pop("kind")
    value.update(digest="c" * 64, decision="approve")
    assert module.validate_request("apply", value) == value
    with pytest.raises(module.Refusal):
        module.validate_request("apply", {**value, "packages": ["sudo"]})


def test_unknown_shell_verb_refuses_without_native_commands():
    result = subprocess.run(["/bin/sh", str(SCRIPT), "shell"], input=b"{}\n",
                            env=constructed_env(), capture_output=True, timeout=5)
    assert result.returncode == 2
    assert json.loads(result.stdout)["code"] == "invalid_request"
    assert not result.stderr


def test_apt_plan_discloses_exact_install_and_upgrade():
    module = payload()
    rows = module.parse_simulation("Inst git (1:2.43 Ubuntu:24.04/noble [amd64])\n"
                                   "Inst libthing [1.0] (1.1 Ubuntu:24.04/noble [amd64])\n"
                                   "Conf git (1:2.43 Ubuntu:24.04/noble [amd64])\n", "amd64")
    assert rows == [{"package": "git", "old": "-", "new": "1:2.43", "architecture": "amd64"},
                    {"package": "libthing", "old": "1.0", "new": "1.1", "architecture": "amd64"}]


def test_apt_plan_accepts_dependency_ordering_marks():
    # Ubuntu 24.04 apt 2.8 output for python3-venv beside Python security updates.
    module = payload()
    rows = module.parse_simulation(
        "Inst libexpat1 [2.6.1-2ubuntu0.6] (2.6.1-2ubuntu0.9 Ubuntu:24.04/noble-updates, "
        "Ubuntu:24.04/noble-security [amd64])\n"
        "Inst python3.12 [3.12.3-1ubuntu0.17] (3.12.3-1ubuntu0.18 Ubuntu:24.04/noble-updates, "
        "Ubuntu:24.04/noble-security [amd64]) []\n"
        "Inst python3.12-minimal [3.12.3-1ubuntu0.17] (3.12.3-1ubuntu0.18 Ubuntu:24.04/noble-updates, "
        "Ubuntu:24.04/noble-security [amd64]) [libpython3.12-minimal:amd64 ]\n"
        "Inst python3-pip-whl (24.0+dfsg-1ubuntu1.3 Ubuntu:24.04/noble-updates [all])\n", "amd64")
    assert rows == [{"package": "libexpat1", "old": "2.6.1-2ubuntu0.6", "new": "2.6.1-2ubuntu0.9", "architecture": "amd64"},
                    {"package": "python3-pip-whl", "old": "-", "new": "24.0+dfsg-1ubuntu1.3", "architecture": "all"},
                    {"package": "python3.12", "old": "3.12.3-1ubuntu0.17", "new": "3.12.3-1ubuntu0.18", "architecture": "amd64"},
                    {"package": "python3.12-minimal", "old": "3.12.3-1ubuntu0.17", "new": "3.12.3-1ubuntu0.18",
                     "architecture": "amd64"}]


@pytest.mark.parametrize("line", ["Remv unwanted [1.0]", "Inst systemd (255 Ubuntu [amd64])",
    "Inst libc6 (2.39 Ubuntu [amd64])", "Inst tailscale (1.0 Ubuntu [amd64])",
    "Inst linux-image-test (1.0 Ubuntu [amd64])", "Inst git (1.0 Ubuntu [arm64])",
    "Inst git malformed", "Purg unwanted [1.0]", "Inst git (1.0 Ubuntu [amd64]) [unclosed",
    "Inst git (1.0 Ubuntu [amd64]) [Bad Name ]", "Inst git (1.0 Ubuntu [amd64]) [] extra"])
def test_apt_refuses_removal_critical_foreign_and_unparseable_actions(line):
    module = payload()
    with pytest.raises(module.Refusal):
        module.parse_simulation(line + "\n", "amd64")


def hook_text(version="3", new="1:2.43", action="/var/cache/apt/archives/git.deb"):
    return f"VERSION {version}\nAPT::Architecture=amd64\n\ngit - - none < {new} amd64 none {action}\ngit - - none < {new} amd64 none **CONFIGURE**\n"


def test_apt3_hook_checks_exact_package_version_architecture_and_actions():
    module = payload()
    expected = [{"package": "git", "old": "-", "new": "1:2.43", "architecture": "amd64"}]
    assert module.verify_hook(hook_text(), expected) == {"unpack": 1, "configure": 1}
    for text in [hook_text(version="2"), hook_text(new="1:2.44"), hook_text(action="**REMOVE**"),
                 hook_text().replace("amd64 none", "arm64 none"), hook_text().split("git -", 1)[0],
                 hook_text() + "jq - - none < 1 amd64 none /var/cache/apt/archives/jq.deb\n"]:
        with pytest.raises(module.Refusal):
            module.verify_hook(text, expected)


def test_null_serve_and_other_routes_are_preserved_with_fixed_owner_socket():
    module = payload()
    expected = {"TCP": {"443": {"HTTPS": True}}, "Web": {"fixture.example.ts.net:443": {
        "Handlers": {"/": {"Proxy": "unix:/run/claudlobby-owner-1001.sock"}}}}}
    assert module.ingress_after(None, "fixture.example.ts.net", "/home/user", 1001) == expected
    old = {"TCP": {"8443": {"HTTPS": True}}, "Web": {"other.example.ts.net:8443": {
        "Handlers": {"/": {"Text": "other"}}}}, "AllowFunnel": {"other.example.ts.net:8443": True},
        "Services": {"svc:other": {"Tun": True}}}
    before = copy.deepcopy(old)
    after = module.ingress_after(old, "fixture.example.ts.net", "/home/user", 1001)
    assert old == before
    assert after["AllowFunnel"] == old["AllowFunnel"] and after["Services"] == old["Services"]
    assert after["TCP"]["8443"] == old["TCP"]["8443"]
    assert after["Web"]["other.example.ts.net:8443"] == old["Web"]["other.example.ts.net:8443"]


@pytest.mark.parametrize("old", [{"FutureField": {}}, {"Foreground": {"session": {}}},
    {"AllowFunnel": {"fixture.example.ts.net:443": True}}, {"TCP": {"443": {"TCPForward": "localhost:22"}}},
    {"Web": {"other.example.ts.net:443": {"Handlers": {"/": {"Text": "occupied"}}}}},
    {"Web": {"fixture.example.ts.net:443": {"Handlers": {"/other": {"Text": "occupied"}}}}},
    {"Services": {"svc:other": {"Future": True}}}])
def test_serve_refuses_unknown_schema_foreground_funnel_and_443_conflicts(old):
    module = payload()
    with pytest.raises(module.Refusal):
        module.ingress_after(old, "fixture.example.ts.net", "/home/user", 1001)


def root_fixture(module, tmp_path, monkeypatch, kind="system"):
    import hashlib
    store = tmp_path / "store"; store.mkdir(mode=0o700)
    monkeypatch.setattr(module, "STORE", store)
    monkeypatch.setattr(module, "SETTLED", tmp_path / "settled")
    monkeypatch.setattr(module, "OWNER", os.geteuid())
    # The test account cannot create root-owned ancestors. Keep file/lstat,
    # atomic fsync/replace and flock real; replace only the root ancestor gate.
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    source = tmp_path / "incoming.sh"; source.write_bytes(SCRIPT.read_bytes()); source.chmod(0o500)
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    value = request(artifact_sha256=sha, kind=kind)
    monkeypatch.setattr(module, "boot_id", lambda: "22222222-2222-4222-8222-222222222222")
    monkeypatch.setattr(module, "binding", lambda selected, api: {"selection": selected, "dns": "fixture.example.ts.net"})
    plan = {"kind": kind, "binding": {"selection": selection(), "dns": "fixture.example.ts.net"}}
    if kind == "system":
        plan.update(packages={"actions": [], "seeds": []}, manager={"linger": False, "units": {}, "ordinary_user_bus": "unproved"},
                    relay={"units": {}, "state": "present"})
        monkeypatch.setattr(module, "relay_plan", lambda selected: copy.deepcopy(plan["relay"]))
        monkeypatch.setattr(module, "relay_activate", lambda selected, planned: None)
    monkeypatch.setattr(module, "inspect_plan", lambda selected_kind, selected, api, approved=None: copy.deepcopy(plan))
    monkeypatch.setattr(module, "package_health", lambda: {})
    monkeypatch.setattr(module, "derive_selection", lambda selected, api: selection())
    monkeypatch.setattr(module, "manager_runtime", lambda selected: {})
    return source, value, plan


def approval(value, record):
    result = {k: v for k, v in value.items() if k != "kind"}
    return {**result, "selection": record["selection"], "digest": record["digest"], "decision": "approve"}


def test_dispatch_receipt_is_durable_before_unknown_submission_and_never_replayed(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None)
    assert record["state"] == "planned"
    submissions = []
    def native(argv, effect=False):
        assert not effect
        durable = module.load(value["request_id"])
        assert durable["state"] == "dispatched" and durable["dispatch"]["boot_id"]
        submissions.append(argv)
        raise subprocess.TimeoutExpired(argv, 15)
    monkeypatch.setattr(module, "native", native)
    monkeypatch.setattr(module, "unit_state", lambda unit: {"ActiveState": "inactive", "MainPID": "0"})
    result = module.execute("apply", approval(value, record), source, None)
    assert result["state"] == "dispatched" and result["submission"] == "unknown"
    result = module.execute("apply", approval(value, record), source, None)
    assert result["observation"]["state"] == "unknown" and len(submissions) == 1
    argv = submissions[0]
    assert "--service-type=exec" in argv and "--property=Restart=no" in argv
    assert "--property=RuntimeMaxSec=infinity" in argv and "--wait" not in argv and "--collect" not in argv
    assert argv[-3:] == [str(module.artifact_path(value["artifact_sha256"])), "_worker", value["request_id"]]


def test_expired_changed_or_edited_plan_refuses_before_dispatch(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None)
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("effect before original approval"))
    with pytest.raises(module.Refusal):
        module.execute("apply", {**approval(value, record), "digest": "d" * 64}, source, None)
    plan["new_drift"] = "changed"
    with pytest.raises(module.Refusal):
        module.execute("apply", approval(value, record), source, None)
    assert module.load(value["request_id"])["state"] == "planned"
    record["expires_at"] = 1; module.save(record)
    with pytest.raises(module.Refusal):
        module.execute("apply", approval(value, record), source, None)


def test_unknown_prior_identity_blocks_new_uuid_without_repair(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None); record["state"] = "unknown"; module.save(record)
    with pytest.raises(module.Refusal) as error:
        module.execute("inspect", {**value, "request_id": "33333333-3333-4333-8333-333333333333"}, source, None)
    assert error.value.code == "prior_operation_uncertain"
    assert module.load(value["request_id"])["state"] == "unknown"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "mode", "oversize"])
def test_private_receipt_files_refuse_redirected_or_foreign_storage(tmp_path, monkeypatch, kind):
    module = payload(); monkeypatch.setattr(module, "OWNER", os.geteuid())
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    path = tmp_path / "record"; path.write_bytes(b"{}"); path.chmod(0o600)
    if kind == "symlink":
        target = tmp_path / "elsewhere"; path.rename(target); path.symlink_to(target)
    elif kind == "hardlink":
        os.link(path, tmp_path / "other")
    elif kind == "mode":
        path.chmod(0o644)
    else:
        path.write_bytes(b"x" * 262145)
    with pytest.raises((module.Refusal, OSError)):
        module.read_file(path)


def test_ingress_one_original_etag_post_with_whole_after_compare_and_no_socket_probe(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    after = module.ingress_after(None, "fixture.example.ts.net", selection()["home"], 1001)
    plan.update(before=None, etag="original-etag", after=after)
    calls = []
    def api(method, endpoint, body=None, etag=None):
        calls.append((method, endpoint, copy.deepcopy(body), etag))
        return (200, "after-etag", after if method == "GET" else None)
    record = module.execute("inspect", value, source, api)
    result = module.execute("apply", approval(value, record), source, api)
    assert result["state"] == "completed"
    assert calls == [("POST", "serve-config", after, "original-etag"), ("GET", "serve-config", None, None)]
    module.execute("apply", approval(value, record), source, api)
    assert sum(method == "POST" for method, *_ in calls) == 1


@pytest.mark.parametrize("outcome", ["412", "lost", "changed"])
def test_ingress_conflict_unknown_and_whole_state_drift_are_never_retried(tmp_path, monkeypatch, outcome):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    after = module.ingress_after(None, "fixture.example.ts.net", selection()["home"], 1001)
    plan.update(before=None, etag="approved-original", after=after)
    posts = []
    def api(method, endpoint, body=None, etag=None):
        if method == "POST":
            posts.append(etag)
            if outcome == "lost": raise OSError("lost reply")
            return (412 if outcome == "412" else 200, None, None)
        return (200, "later", {**after, "AllowFunnel": {"elsewhere.example.ts.net:8443": True}})
    record = module.execute("inspect", value, source, api)
    result = module.execute("apply", approval(value, record), source, api)
    assert result["state"] == ("conflict" if outcome == "412" else "unknown")
    module.execute("apply", approval(value, record), source, api)
    assert posts == ["approved-original"]


def test_private_worker_requires_current_process_unit_identity_and_records_real_linger(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None)
    record["state"] = "dispatched"; record["dispatch"] = {"boot_id": module.boot_id()}; module.save(record)
    invocation = "1" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    monkeypatch.setattr(module, "unit_state", lambda name: {"InvocationID": invocation, "MainPID": str(os.getpid())})
    monkeypatch.setattr(module, "package_plan", lambda: plan["packages"])
    manager = copy.deepcopy(plan["manager"])
    monkeypatch.setattr(module, "manager_plan", lambda selected: copy.deepcopy(manager))
    effects = []
    def native(argv, effect=False):
        assert effect and argv == ["/usr/bin/loginctl", "enable-linger", "fixture"]
        assert module.load(value["request_id"])["state"] == "running"
        manager["linger"] = True; effects.append(argv); return 0
    monkeypatch.setattr(module, "native", native)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    result = module.load(value["request_id"])
    assert result["state"] == "completed" and result["invocation_id"] == invocation
    assert result["manager_observation"]["ordinary_user_bus"] == "unproved" and len(effects) == 1
    with pytest.raises(module.Refusal):
        module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)


def test_no_package_success_when_native_skips_verifier(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    plan["packages"]["actions"] = [{"package": "git", "old": "-", "new": "1:2.43", "architecture": "amd64"}]
    plan["packages"]["seeds"] = ["git"]
    record = module.execute("inspect", value, source, None); record["state"] = "dispatched"
    record["dispatch"] = {"boot_id": module.boot_id()}; module.save(record)
    invocation = "2" * 32; monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    monkeypatch.setattr(module, "unit_state", lambda name: {"InvocationID": invocation, "MainPID": str(os.getpid())})
    monkeypatch.setattr(module, "package_plan", lambda: plan["packages"])
    monkeypatch.setattr(module, "manager_plan", lambda selected: plan["manager"])
    effects = []
    def native(argv, effect=False):
        effects.append(argv); return 0
    monkeypatch.setattr(module, "native", native)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    result = module.load(value["request_id"])
    assert result["state"] == "failed_partial" and result["code"] == "apt_verifier_not_observed"
    assert all(argv[0] != "/usr/bin/loginctl" for argv in effects)
    apt = effects[0]
    artifact = str(module.artifact_path(value["artifact_sha256"]))
    assert "DPkg::Pre-Install-Pkgs::=" + artifact + " _hook " + value["request_id"] in apt
    assert "DPkg::Tools::Options::" + artifact + "::Version=3" in apt
    assert all("DPkg::Tools::Options::/bin/sh" not in arg for arg in apt)



def test_transition_lock_can_wait_for_frontend_without_replaying_effect(tmp_path, monkeypatch):
    import threading
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    module.execute("inspect", value, source, None)
    frontend = module.lock_store(); acquired = threading.Event()
    def worker():
        fd = module.lock_store(blocking=True)
        acquired.set(); os.close(fd)
    thread = threading.Thread(target=worker); thread.start()
    assert not acquired.wait(0.05)
    os.close(frontend); thread.join(2)
    assert acquired.is_set() and not thread.is_alive()


def test_status_after_reboot_preserves_running_receipt_and_reports_unknown(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None); record["state"] = "running"
    record["dispatch"] = {"boot_id": "33333333-3333-4333-8333-333333333333"}; record["invocation_id"] = "4" * 32
    module.save(record)
    monkeypatch.setattr(module, "unit_state", lambda name: {"InvocationID": "5" * 32, "ActiveState": "active", "MainPID": "987"})
    value.pop("kind")
    result = module.execute("status", value, source, None)
    assert result["record"]["state"] == "running" and result["observation"]["state"] == "unknown"
    assert module.load(value["request_id"])["dispatch"]["boot_id"] == "33333333-3333-4333-8333-333333333333"


def test_private_worker_refuses_artifact_substitution_before_native_effect(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    module.execute("inspect", value, source, None)
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    with pytest.raises(module.Refusal) as error:
        module.private_record(value["request_id"], source)
    assert error.value.code == "private_artifact_required"
    artifact = module.artifact_path(value["artifact_sha256"])
    artifact.chmod(0o700)
    with pytest.raises(module.Refusal):
        module.private_record(value["request_id"], artifact)


def test_ingress_existing_exact_route_is_observed_without_another_post(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    after = module.ingress_after(None, "fixture.example.ts.net", selection()["home"], 1001)
    plan.update(before=after, after=after, etag="unchanged", no_op=True)
    def api(method, endpoint, body=None, etag=None):
        assert method == "GET", "an exact existing route must never be rewritten"
        return 200, "unchanged", after
    record = module.execute("inspect", value, source, api)
    result = module.execute("apply", approval(value, record), source, api)
    assert result["state"] == "completed" and result["effect"] == "none_existing_exact_route"


def gh_fixture(module, monkeypatch, gh="missing", required_ok=True):
    """gh: missing (no candidate), flaky (fails once, then resolves) or present (resolves)."""
    installed = {name: {"version": "1", "architecture": "amd64"} for name in ("git", "python3-venv", "ca-certificates", "tmux", "jq")}
    monkeypatch.setattr(module, "package_health", lambda: installed if required_ok else {})
    asked = []
    def native(argv, effect=False):
        assert not effect
        if argv == ["/usr/bin/apt-get", "--version"]: return "apt 2.8.3\n"
        if argv == ["/usr/bin/dpkg", "--print-architecture"]: return "amd64\n"
        if argv == ["/usr/bin/dpkg", "--print-foreign-architectures"]: return ""
        if argv == ["/usr/bin/apt-config", "dump"]: return 'APT::Architecture "amd64";\n'
        if argv == ["/usr/bin/apt-mark", "showhold"]: return ""
        if argv[:2] == ["/usr/bin/apt-cache", "policy"]:
            asked.append(argv[-1:])
            return "gh:\n  Installed: (none)\n  Candidate: " + ("(none)" if gh == "missing" else "2.45.0") + "\n"
        names = argv[argv.index("--") + 1:]
        asked.append(names)
        if gh == "missing" and "gh" in names or gh == "flaky" and len(asked) == 1: raise module.Refusal("native_inspection_failed")
        if "gh" not in names: raise module.Refusal("native_inspection_failed")
        return "Inst gh (2.45.0-1ubuntu0.3 Ubuntu:24.04/noble [amd64])\n"
    monkeypatch.setattr(module, "native", native)
    return asked


def test_gh_is_a_system_tools_seed_from_ubuntus_own_sources(monkeypatch):
    module = payload(); asked = gh_fixture(module, monkeypatch, "present")
    result = module.package_plan()
    assert asked == [["gh"]] and result["seeds"] == ["gh"] and module.DROPPED == []
    assert [row["package"] for row in result["actions"]] == ["gh"]


def test_a_computer_whose_sources_lack_gh_sets_up_without_it(monkeypatch):
    module = payload(); asked = gh_fixture(module, monkeypatch, "missing")
    result = module.package_plan()
    # Nothing else was missing, so there is nothing left to install and no refusal.
    assert result["seeds"] == [] and result["actions"] == [] and module.DROPPED == ["gh"]
    assert asked == [["gh"], ["gh"], ["gh"]]  # the list, apt's policy, then gh alone
    assert set(result) == {"seeds", "actions", "architecture", "config_digest", "hooks"}


def test_a_passing_failure_never_silently_drops_gh(monkeypatch):
    module = payload(); gh_fixture(module, monkeypatch, "flaky")
    # The first simulate fails, but apt shows gh has a candidate: refuse, never drop.
    with pytest.raises(module.Refusal) as refused:
        module.package_plan()
    assert refused.value.code == "native_inspection_failed" and module.DROPPED == []


def test_a_missing_required_package_still_refuses_the_whole_step(monkeypatch):
    module = payload(); gh_fixture(module, monkeypatch, "missing", required_ok=False)
    with pytest.raises(module.Refusal) as refused:
        module.package_plan()
    assert refused.value.code == "native_inspection_failed" and module.DROPPED == []


def test_the_card_says_what_gh_does_on_this_computer(monkeypatch):
    module = payload()
    def disclosure(seeds, dropped):
        monkeypatch.setattr(module, "binding", lambda selected, api: {"selection": selected})
        monkeypatch.setattr(module, "manager_plan", lambda selected: {"linger": False})
        monkeypatch.setattr(module, "relay_plan", lambda selected: {})
        def package_plan():
            module.DROPPED.extend(dropped)
            return {"seeds": seeds, "actions": [], "architecture": "amd64", "config_digest": "d" * 64, "hooks": []}
        monkeypatch.setattr(module, "package_plan", package_plan)
        monkeypatch.setattr(module, "page_browser_look", lambda: "")
        plan = module.inspect_plan("system", dict(selection(), account="fixture"), None)
        return plan["disclosure"], plan["packages"]["seeds"]
    text, seeds = disclosure(["gh"], [])
    assert module.GH_LINE in text and "gh" in seeds
    text, seeds = disclosure([], ["gh"])
    assert module.GH_DROPPED_LINE in text and module.GH_LINE not in text and "gh" not in seeds
    text, seeds = disclosure([], [])
    assert module.GH_PRESENT_LINE in text and module.GH_LINE not in text


def test_index_refresh_proposal_binds_and_discloses_configured_update_hooks(tmp_path, monkeypatch):
    module = payload(); source, value, _plan = root_fixture(module, tmp_path, monkeypatch, "index-refresh")
    # Exercise production inspection, replacing only native root facts/calls.
    del source, value
    real = payload()
    monkeypatch.setattr(real, "binding", lambda selected, api: {"selection": selected})
    monkeypatch.setattr(real, "manager_plan", lambda selected: {"linger": False})
    monkeypatch.setattr(real, "package_health", lambda: {})
    config = 'APT::Update::Post-Invoke:: "/root/fixed-operator-hook";\n'
    def native(argv, effect=False):
        assert not effect
        return "apt 2.8.3\n" if argv == ["/usr/bin/apt-get", "--version"] else config if argv == ["/usr/bin/apt-config", "dump"] else pytest.fail(f"unexpected native {argv}")
    monkeypatch.setattr(real, "native", native)
    result = real.inspect_plan("index-refresh", selection(), None)
    assert result["apt"]["hooks"] == ['APT::Update::Post-Invoke:: "/root/fixed-operator-hook";']
    assert len(result["apt"]["config_digest"]) == 64


def test_missing_seed_plan_uses_only_fixed_missing_seeds_without_index_refresh(monkeypatch):
    module = payload(); calls = []
    monkeypatch.setattr(module, "package_health", lambda: {"git": {"version": "2", "architecture": "amd64"},
        "python3-venv": {"version": "3", "architecture": "amd64"}, "ca-certificates": {"version": "1", "architecture": "all"},
        "tmux": {"version": "3", "architecture": "amd64"}, "gh": {"version": "2", "architecture": "amd64"}})
    def native(argv, effect=False):
        assert not effect; calls.append(argv)
        if argv == ["/usr/bin/apt-get", "--version"]: return "apt 2.8.3\n"
        if argv == ["/usr/bin/dpkg", "--print-architecture"]: return "amd64\n"
        if argv == ["/usr/bin/dpkg", "--print-foreign-architectures"]: return ""
        if argv == ["/usr/bin/apt-config", "dump"]: return 'APT::Architecture "amd64";\n'
        if argv == ["/usr/bin/apt-mark", "showhold"]: return ""
        assert argv[-4:] == ["--simulate", "install", "--", "jq"]
        assert "--no-install-recommends" in argv and "--no-remove" in argv
        return "Inst jq (1.7 Ubuntu [amd64])\nConf jq (1.7 Ubuntu [amd64])\n"
    monkeypatch.setattr(module, "native", native)
    result = module.package_plan()
    assert result["seeds"] == ["jq"] and result["actions"] == [{"package": "jq", "old": "-", "new": "1.7", "architecture": "amd64"}]
    assert all("update" not in argv and "upgrade" not in argv for argv in calls)


def test_masked_manager_refuses_without_enabling_linger(monkeypatch):
    module = payload()
    monkeypatch.setattr(module.Path, "is_dir", lambda path: True)
    monkeypatch.setattr(module, "native", lambda argv, effect=False: "systemd 255 (255.4)\n" if argv == ["/usr/bin/systemctl", "--version"] else pytest.fail("unexpected effect"))
    monkeypatch.setattr(module, "unit_state", lambda name: {"LoadState": "masked", "DropInPaths": ""})
    with pytest.raises(module.Refusal) as error:
        module.manager_plan(selection())
    assert error.value.code == "manager_masked_or_custom"


@pytest.mark.parametrize("fragment", ["/etc/systemd/system/user@.service",
    "/etc/systemd/system/user@1001.service", "/run/systemd/generator/user@.service",
    "/usr/lib/systemd/system/user@1001.service", "/lib/systemd/system/user@.service"])
def test_loaded_custom_manager_fragment_refuses_without_effect(monkeypatch, fragment):
    module = payload()
    monkeypatch.setattr(module.Path, "is_dir", lambda path: True)
    monkeypatch.setattr(module, "native", lambda argv, effect=False: "systemd 255 (255.4)\n" if argv == ["/usr/bin/systemctl", "--version"] else pytest.fail("unexpected native operation"))
    monkeypatch.setattr(module, "unit_state", lambda name: {"LoadState": "loaded", "DropInPaths": "", "FragmentPath": fragment})
    with pytest.raises(module.Refusal) as error:
        module.manager_plan(selection())
    assert error.value.code == "manager_masked_or_custom"


def manager_vendor_fixture(monkeypatch):
    import stat
    from types import SimpleNamespace
    module = payload(); checked = []
    monkeypatch.setattr(module.Path, "is_dir", lambda path: True)
    monkeypatch.setattr(module, "native", lambda argv, effect=False: "systemd 255 (255.4)\n" if argv == ["/usr/bin/systemctl", "--version"] else pytest.fail("unexpected native operation"))
    monkeypatch.setattr(module, "trusted_parents", lambda path: checked.append(str(path)))
    monkeypatch.setattr(module.Path, "lstat", lambda path: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_nlink=1))
    states = {name + "1001.service": {"LoadState": "loaded", "FragmentPath": "/usr/lib/systemd/system/" + name + ".service", "DropInPaths": ""}
              for name in ("user@", "user-runtime-dir@")}
    monkeypatch.setattr(module, "unit_state", lambda name: states[name])
    return module, states, checked


@pytest.mark.parametrize("drops", [[], ["10-login-barrier.conf"], ["timeout.conf"], ["10-login-barrier.conf", "timeout.conf"]])
def test_vendor_manager_templates_and_known_dropins_are_admitted(monkeypatch, drops):
    module, states, checked = manager_vendor_fixture(monkeypatch)
    paths = ["/usr/lib/systemd/system/user@.service.d/" + suffix for suffix in drops]
    states["user@1001.service"]["DropInPaths"] = " ".join(paths)
    result = module.manager_plan(selection())
    assert result["units"] == states and result["ordinary_user_bus"] == "unproved"
    assert checked == ["/usr/lib/systemd/system/user@.service", *paths,
                       "/usr/lib/systemd/system/user-runtime-dir@.service"]


@pytest.mark.parametrize("unit,drop", [("user@1001.service", "/etc/systemd/system/user@.service.d/timeout.conf"),
    ("user@1001.service", "/usr/lib/systemd/system/user@.service.d/custom.conf"),
    ("user-runtime-dir@1001.service", "/usr/lib/systemd/system/user@.service.d/timeout.conf"),
    ("user@1001.service", " ".join(["/usr/lib/systemd/system/user@.service.d/timeout.conf"] * 2))])
def test_custom_or_duplicate_manager_dropin_refuses(monkeypatch, unit, drop):
    module, states, checked = manager_vendor_fixture(monkeypatch)
    states[unit]["DropInPaths"] = drop
    with pytest.raises(module.Refusal) as error:
        module.manager_plan(selection())
    assert error.value.code == "manager_masked_or_custom"


@pytest.mark.parametrize("metadata", [{"st_uid": 1001}, {"st_mode": 0o100664},
    {"st_mode": 0o120777}, {"st_nlink": 2}])
def test_vendor_manager_file_must_be_root_regular_and_not_writable(monkeypatch, metadata):
    from types import SimpleNamespace
    module, states, checked = manager_vendor_fixture(monkeypatch)
    monkeypatch.setattr(module.Path, "lstat", lambda path: SimpleNamespace(**{
        **{"st_mode": 0o100644, "st_uid": 0, "st_nlink": 1}, **metadata}))
    with pytest.raises(module.Refusal) as error:
        module.manager_plan(selection())
    assert error.value.code == "manager_masked_or_custom"


def test_native_binding_rechecks_selected_account_node_profile_and_daemon(monkeypatch):
    from types import SimpleNamespace
    module = payload()
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_dir="/home/user", pw_shell="/bin/bash"))
    monkeypatch.setattr(module.Path, "read_text", lambda path: 'ID=ubuntu\nVERSION_ID="24.04"\n' if str(path)=="/etc/os-release" else pytest.fail("unexpected file"))
    monkeypatch.setattr(module.Path, "read_bytes", lambda path: b"synthetic-machine" if str(path)=="/etc/machine-id" else pytest.fail("unexpected file"))
    class API:
        identity = {"pid": 123, "start": "456", "binary_digest": "c" * 64, "socket_inode": 789}
        drift = None
        version = "1.104.7-tfb3b9b296-g0651cc45e"
        def __call__(self, method, endpoint, body=None, etag=None):
            assert method == "GET"
            if endpoint == "profiles/current":
                if self.drift == "daemon": self.identity = {**self.identity, "pid": 124}
                return 200, None, {"ID": "wrong" if self.drift == "profile" else "p001"}
            assert endpoint == "status"
            return 200, None, {"Version": self.version, "BackendState": "Running", "TUN": True,
                "Self": {"PublicKey": "nodekey:" + ("d" if self.drift == "node" else "a") * 64,
                         "DNSName": "fixture.example.ts.net."}, "CertDomains": ["fixture.example.ts.net"]}
    api = API(); result = module.binding(selection(), api)
    assert result["daemon"] == api.identity
    for drift in ("daemon", "profile", "node"):
        api = API(); api.drift = drift
        with pytest.raises(module.Refusal): module.binding(selection(), api)
    with pytest.raises(module.Refusal):
        module.binding({**selection(), "uid": 1002}, API())
    # Any well-formed official build at or above the minimum is admitted; the
    # version is retained in the binding as the daemon reported it.
    for version in (STAMP, "1.104.8-t1a2b3c4d5-g6e7f8a9b0", "1.106.4-t1a2b3c4d5-g6e7f8a9b0",
                    "2.0.0-t1a2b3c4d5e6f-g6e7f8a9b0c1d"):
        api = API(); api.version = version
        assert module.binding(selection(), api)["version"] == version
    refused = {"1.104.7": "unrecognized", "1.105.0": "unrecognized", "1.104.7-tfb3b9b296-g0651cc45e-dev": "unrecognized",
               "1.104.7-tcbc74fe48": "unrecognized", "1.104.7-TFB3B9B296-G0651CC45E": "unrecognized",
               "01.104.7-tfb3b9b296-g0651cc45e": "unrecognized", "1.104.7-tfb3b9b2-g0651cc45e": "unrecognized",
               "1.104.7-tfb3b9b296-g0651cc45e\n": "unrecognized", "": "unrecognized", "1.104.6-tfb3b9b296-g0651cc45e": "1.104.6",
               "1.98.0-t1a2b3c4d5-g6e7f8a9b0": "1.98.0", "0.200.0-t1a2b3c4d5-g6e7f8a9b0": "0.200.0"}
    for version, found in refused.items():
        api = API(); api.version = version
        with pytest.raises(module.Refusal) as error: module.binding(selection(), api)
        assert error.value.code == "native_version_unqualified"
        assert error.value.detail == {"found": found, "minimum": "1.104.7"}
    for version in (None, 1104, ["1.106.4-t1a2b3c4d5-g6e7f8a9b0"]):
        api = API(); api.version = version
        with pytest.raises(module.Refusal) as error: module.binding(selection(), api)
        assert error.value.detail == {"found": "unrecognized", "minimum": "1.104.7"}


def test_an_unqualified_release_is_refused_with_validated_tokens(monkeypatch, capsys):
    """The structured answer names the release found and the minimum, both tokens,
    and never the daemon's own text."""
    module = payload()
    def refuse(verb, value, source, api):
        raise module.VersionRefusal("1.98.0-t1a2b3c4d5-g6e7f8a9b0")
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(module, "read_request", lambda verb: request())
    monkeypatch.setattr(module, "execute", refuse)
    monkeypatch.setattr(module.sys, "argv", ["leaf", "inspect", "/fixture/bundle.sh"])
    assert module.main() == 4
    answer = json.loads(capsys.readouterr().out)
    assert answer == {"schema_version": 1, "state": "refused", "code": "native_version_unqualified",
                      "found": "1.98.0", "minimum": "1.104.7"}
    assert all(module.TOKEN.fullmatch(answer[key]) for key in ("found", "minimum"))
    def hostile(verb, value, source, api):
        raise module.VersionRefusal('1.200.0"><script>')
    monkeypatch.setattr(module, "execute", hostile)
    assert module.main() == 4
    assert json.loads(capsys.readouterr().out)["found"] == "unrecognized"
    # Every other refusal keeps its three keys.
    def other(verb, value, source, api):
        raise module.Refusal("node_or_profile_changed")
    monkeypatch.setattr(module, "execute", other)
    assert module.main() == 4
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "state": "refused",
                                                   "code": "node_or_profile_changed"}


def test_reconcile_continuity_survives_a_tailscale_update():
    """A daemon restart, an automatic update among them, leaves the context as it was."""
    module = payload()
    before = {"selection": selection(), "dns": DNS, "version": STAMP, "profile_digest": "e" * 64,
              "daemon": {"pid": 1}, "machine": "9" * 64}
    after = {**before, "version": "1.106.4-t1a2b3c4d5-g6e7f8a9b0", "daemon": {"pid": 2}}
    assert module.continuity(before) == module.continuity(after)
    assert module.continuity(before) != module.continuity({**after, "dns": "other.example.ts.net"})


@pytest.mark.parametrize("mutation", ["trailing", "duplicate", "noncanonical", "float", "oversize", "multi", "nonascii"])
def test_public_reader_requires_one_bounded_canonical_ascii_frame(mutation):
    module = payload(); value = request(); raw = module.canonical(value) + b"\n"
    if mutation == "trailing": raw += b"x"
    elif mutation == "duplicate": raw = raw.replace(b'"schema_version":1', b'"schema_version":1,"schema_version":1')
    elif mutation == "noncanonical": raw = b" " + raw
    elif mutation == "float": raw = raw.replace(b'"schema_version":1', b'"schema_version":1.0')
    elif mutation == "oversize": raw = b"x" * 4097
    elif mutation == "multi": raw += raw
    else: raw = b"\xff\n"
    reader, writer = os.pipe()
    try:
        os.write(writer, raw); os.close(writer)
        with pytest.raises(module.Refusal): module.read_request("inspect", reader)
    finally:
        os.close(reader)


def test_public_reader_accepts_original_finite_frame_and_ordinary_execution_refuses():
    module = payload(); value = request(); reader, writer = os.pipe()
    try:
        os.write(writer, module.canonical(value) + b"\n"); os.close(writer)
        assert module.read_request("inspect", reader) == value
    finally:
        os.close(reader)
    if os.geteuid() != 0:
        result = subprocess.run(["/bin/sh", str(SCRIPT), "inspect"], input=module.canonical(value) + b"\n",
                                env=constructed_env(), capture_output=True, timeout=5)
        assert result.returncode == 4 and json.loads(result.stdout)["code"] == "root_required"
        assert not result.stderr


def test_missing_original_etag_refuses_before_producing_ingress_proposal(monkeypatch):
    module = payload(); monkeypatch.setattr(module, "binding", lambda selected, api: {"dns": "fixture.example.ts.net"})
    for etag in (None, "", "bad\rheader"):
        with pytest.raises(module.Refusal) as error:
            module.inspect_plan("ingress", selection(), lambda method, endpoint: (200, etag, None))
        assert error.value.code == "missing_etag"


def test_partial_package_state_blocks_new_ingress_identity_without_repair(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None)
    record["state"] = "failed_partial"; record["dispatch"] = {"boot_id": module.boot_id()}; module.save(record)
    monkeypatch.setattr(module, "unit_state", lambda name: {"LoadState": "loaded", "ActiveState": "inactive", "MainPID": "0"})
    def dirty(): raise module.Refusal("package_intervention_required")
    monkeypatch.setattr(module, "package_health", dirty)
    with pytest.raises(module.Refusal) as error:
        module.execute("inspect", {**value, "kind": "ingress", "request_id": "44444444-4444-4444-8444-444444444444"}, source, None)
    assert error.value.code == "package_intervention_required"
    assert module.load(value["request_id"])["state"] == "failed_partial"


@pytest.mark.parametrize("config", ['APT::Get::Fix-Broken "true";\n', 'APT::Get::Fix-Missing "1";\n',
    'DPkg::Options:: "--force-confnew";\n', 'DPkg::Options:: "--force-all";\n'])
def test_apt_configuration_cannot_enable_implicit_repair_or_replace_local_conffiles(monkeypatch, config):
    module = payload()
    monkeypatch.setattr(module, "native", lambda argv, effect=False: "apt 2.8.4\n" if argv[-1] == "--version" else config)
    with pytest.raises(module.Refusal): module.apt_configuration()


@pytest.mark.parametrize("word", ["yes", "with", "on", "enable"])
def test_native_apt_truth_forms_and_force_variants_refuse(monkeypatch, word):
    module = payload()
    configs = [f'APT::Get::Fix-Broken "{word}";\n', f'Acquire::AllowDowngradeToInsecureRepositories "{word}";\n',
               'DPkg::Options:: "--force=all";\n', 'DPkg::Options:: "--force-depends";\n']
    for config in configs:
        monkeypatch.setattr(module, "native", lambda argv, effect=False: "apt 2.8.4\n" if argv[-1] == "--version" else config)
        with pytest.raises(module.Refusal): module.apt_configuration()


def test_native_apt_fixed_false_policies_cover_all_effect_doors():
    module = payload(); argv = module.apt_base()
    for key in ("APT::Get::Fix-Broken", "APT::Get::Fix-Missing", "APT::Get::AllowUnauthenticated",
                "Acquire::AllowInsecureRepositories", "Acquire::AllowWeakRepositories",
                "Acquire::AllowDowngradeToInsecureRepositories", "APT::Get::allow-Downgrades",
                "APT::Get::allow-Change-Held-Packages"):
        assert key + "=false" in argv


def test_manager_proposal_ignores_session_runtime_churn(monkeypatch):
    module, states, checked = manager_vendor_fixture(monkeypatch)
    first = copy.deepcopy(module.manager_plan(selection()))
    for state in states.values():
        state.update(ActiveState="active", SubState="running", InvocationID="f"*32, MainPID="1999", Result="success", ExecMainStatus="0")
    assert module.manager_plan(selection()) == first


@pytest.mark.parametrize("different_boot,load,active,allowed", [(False,"loaded","inactive",True),
    (False,"not-found","inactive",False), (True,"not-found","inactive",True),
    (True,"loaded","active",False)])
def test_unknown_prior_operation_can_only_advance_with_positive_inactivity(tmp_path, monkeypatch, different_boot, load, active, allowed):
    module = payload(); source,value,plan = root_fixture(module,tmp_path,monkeypatch)
    old = module.execute("inspect",value,source,None); old.update(state="unknown",dispatch={"boot_id": OTHER_BOOT if different_boot else module.boot_id()}); module.save(old)
    monkeypatch.setattr(module,"unit_state",lambda name:{"LoadState":load,"ActiveState":active,"MainPID":"0"})
    new = {**value,"request_id":"55555555-5555-4555-8555-555555555555"}
    if allowed:
        assert module.execute("inspect",new,source,None)["state"] == "planned"
    else:
        with pytest.raises(module.Refusal): module.execute("inspect",new,source,None)
    assert module.load(value["request_id"])["state"] == "unknown"


@pytest.mark.parametrize("state,active,expected", [("running","active","running"),("completed","inactive","completed")])
def test_health_failure_preserves_execution_observation(tmp_path,monkeypatch,state,active,expected):
    module=payload(); source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    record=module.execute("inspect",value,source,None); record.update(state=state,invocation_id="1"*32,dispatch={"boot_id":module.boot_id()})
    monkeypatch.setattr(module,"unit_state",lambda name:{"LoadState":"loaded","ActiveState":active,"MainPID":"123" if active=="active" else "0","InvocationID":"1"*32})
    def dirty(): raise module.Refusal("package_intervention_required")
    monkeypatch.setattr(module,"package_health",dirty)
    result=module.observe(record,None)
    assert result["state"] == expected and result["package_health"] == ("in_progress" if expected=="running" else "unknown")


def admitted_worker_fixture(tmp_path,monkeypatch):
    module=payload(); source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    record=module.execute("inspect",value,source,None); record.update(state="dispatched",dispatch={"boot_id":module.boot_id()}); module.save(record)
    invocation="6"*32; monkeypatch.setenv("INVOCATION_ID",invocation)
    monkeypatch.setattr(module,"private_record",lambda rid,path:module.load(rid))
    monkeypatch.setattr(module,"unit_state",lambda name:{"InvocationID":invocation,"MainPID":str(os.getpid())})
    monkeypatch.setattr(module,"package_plan",lambda:plan["packages"])
    monkeypatch.setattr(module,"manager_plan",lambda selected:copy.deepcopy(plan["manager"]))
    return module,source,value,plan,invocation


def test_admitted_worker_binding_failure_is_terminal_without_effect(tmp_path,monkeypatch):
    module,source,value,plan,invocation=admitted_worker_fixture(tmp_path,monkeypatch)
    monkeypatch.setattr(module,"binding",lambda *args:{"changed":True})
    monkeypatch.setattr(module,"native",lambda *args,**kwargs:pytest.fail("unexpected effect"))
    module.private_worker(value["request_id"],module.artifact_path(value["artifact_sha256"]),None)
    assert module.load(value["request_id"])["state"] == "failed_partial"


def test_worker_internal_failure_keeps_hook_proof_and_prior_fields(tmp_path,monkeypatch):
    module,source,value,plan,invocation=admitted_worker_fixture(tmp_path,monkeypatch)
    plan["packages"]["actions"]=[{"package":"git","old":"-","new":"2","architecture":"amd64"}]
    plan["packages"]["seeds"]=["git"]
    # Recreate immutable proposal fixture before admission, never edit real approved state.
    record=module.load(value["request_id"]);record["proposal"]=copy.deepcopy(plan);record["digest"]=module.digest(plan);module.save(record)
    def native(argv,effect=False):
        current=module.load(value["request_id"]);current["hook_verified"]={"invocation_id":invocation,"proof":"retained"};current["retained_observation"]="original";module.save(current)
        raise ValueError("must not leak internal details")
    monkeypatch.setattr(module,"native",native)
    module.private_worker(value["request_id"],module.artifact_path(value["artifact_sha256"]),None)
    result=module.load(value["request_id"])
    assert result["state"]=="failed_partial" and result["code"]=="worker_internal_failure"
    assert result["hook_verified"]=={"invocation_id":invocation,"proof":"retained"} and result["retained_observation"]=="original"
    assert "must not leak" not in module.canonical(result).decode()


def test_worker_installs_only_versioned_seeds_and_observes_manager_transition(tmp_path,monkeypatch):
    module,source,value,plan,invocation=admitted_worker_fixture(tmp_path,monkeypatch)
    actions=[{"package":"git","old":"-","new":"2","architecture":"amd64"},
             {"package":"dependency","old":"-","new":"1","architecture":"all"}]
    plan["packages"].update(actions=actions,seeds=["git"])
    record=module.load(value["request_id"]);record["proposal"]=copy.deepcopy(plan);record["digest"]=module.digest(plan);module.save(record)
    states=iter([{"user":{"ActiveState":"activating"}},{"user":{"ActiveState":"activating"}},{"user":{"ActiveState":"active"}}])
    monkeypatch.setattr(module,"manager_runtime",lambda selected:next(states))
    monkeypatch.setattr(module.time,"sleep",lambda seconds:None)
    calls=[]
    def native(argv,effect=False):
        calls.append(argv)
        if argv[0]=="/usr/bin/apt-get":
            assert argv[argv.index("--")+1:]==["git=2"]
            current=module.load(value["request_id"]);current["hook_verified"]={"invocation_id":invocation,"actions_digest":module.digest(actions),"counts":{"unpack":2,"configure":2}};module.save(current)
        else: plan["manager"]["linger"]=True
        return 0
    monkeypatch.setattr(module,"native",native)
    module.private_worker(value["request_id"],module.artifact_path(value["artifact_sha256"]),None)
    assert module.load(value["request_id"])["state"]=="completed" and len(calls)==2


def test_held_installed_package_is_healthy_outside_transaction(monkeypatch):
    module=payload()
    monkeypatch.setattr(module,"native",lambda argv,effect=False:"" if argv[-1]=="--audit" else "hi  held-example 1 amd64\nii  git 2 amd64\n")
    assert "held-example" in module.package_health()


def test_valid_private_staging_remnant_is_preserved_not_a_foreign_receipt(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    remnant=module.STORE/".write-abcdefgh";remnant.write_bytes(b"partial");remnant.chmod(0o600)
    assert module.execute("inspect",value,source,None)["state"]=="planned"
    assert remnant.read_bytes()==b"partial"


def test_relative_source_refuses_before_artifact_read(tmp_path,monkeypatch):
    module=payload(); monkeypatch.setattr(module,"verify_artifact",lambda *args:pytest.fail("relative source read"))
    with pytest.raises(module.Refusal):module.execute("inspect",request(),Path("relative.sh"),None)


def test_large_proposal_refuses_before_durable_admission(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    plan["large"]="x"*(module.LIMIT-4096)
    with pytest.raises(module.Refusal):module.execute("inspect",value,source,None)
    assert not module.receipt_path(value["request_id"]).exists()


def test_ingress_status_separates_exact_config_from_context_continuity(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch,"ingress")
    plan["after"]={"TCP":{"443":{"HTTPS":True}}}
    record=module.execute("inspect",value,source,None);record["state"]="unknown"
    monkeypatch.setattr(module,"binding",lambda *args:{"different":"daemon"})
    result=module.observe(record,lambda *args:(200,"etag",plan["after"]))
    assert result["postcondition_observed"] is True and result["context_continuity_observed"] is False
    assert result["causality"]=="not_proved_by_status"
    # A real automatic update: a new release, and tailscaled restarted from a new
    # binary. The account, node and profile it ran for are the same context.
    recorded=record["proposal"]["binding"]
    update={"version":"1.106.4-t1a2b3c4d5-g6e7f8a9b0","daemon":{"pid":913,"start":"5151","binary_sha256":"e"*64,
            "binary":[64768,132,1800000000000000000,31000000],"socket":[25,1021,2]}}
    assert update["daemon"]!=recorded.get("daemon") and update["version"]!=recorded.get("version")
    monkeypatch.setattr(module,"binding",lambda *args:{**recorded,**update})
    assert module.observe(record,lambda *args:(200,"etag",plan["after"]))["context_continuity_observed"] is True
    for changed in ({"dns":"other.example.ts.net"},{"machine":"8"*64},{"profile_digest":"d"*64}):
        monkeypatch.setattr(module,"binding",lambda *args,changed=changed:{**recorded,**update,**changed})
        assert module.observe(record,lambda *args:(200,"etag",plan["after"]))["context_continuity_observed"] is False, changed


def test_manager_wait_is_bounded_and_never_repairs(monkeypatch):
    module=payload(); sleeps=[]; probes=[]
    config={"linger":True,"units":{"user":{"FragmentPath":"vendor"}}}
    monkeypatch.setattr(module,"manager_plan",lambda selected:copy.deepcopy(config))
    def runtime(selected):probes.append(True);return {"user":{"ActiveState":"activating"}}
    monkeypatch.setattr(module,"manager_runtime",runtime)
    monkeypatch.setattr(module.time,"sleep",sleeps.append)
    monkeypatch.setattr(module,"native",lambda *args,**kwargs:pytest.fail("wait cannot start or repair services"))
    with pytest.raises(module.Refusal) as error:module.wait_manager(selection(),config)
    assert error.value.code=="manager_postcondition_unproved" and len(probes)==module.MANAGER_POLLS
    assert len(sleeps)==module.MANAGER_POLLS-1


@pytest.mark.parametrize("matching",[False,True])
def test_unknown_ingress_allows_new_identity_only_after_exact_positive_observation(tmp_path,monkeypatch,matching):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch,"ingress")
    plan["after"]={"TCP":{"443":{"HTTPS":True}}}
    old=module.execute("inspect",value,source,None);old["state"]="unknown";module.save(old)
    new={**value,"request_id":"77777777-7777-4777-8777-777777777777"}
    def api(method,endpoint,*args):
        assert method=="GET"
        return 200,"etag",plan["after"] if matching else None
    if matching:assert module.execute("inspect",new,source,api)["state"]=="planned"
    else:
        with pytest.raises(module.Refusal):module.execute("inspect",new,source,api)
    assert module.load(value["request_id"])["state"]=="unknown"


def test_prepost_binding_refusal_is_terminal_and_never_posts(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch,"ingress")
    plan.update(etag="original",after={"TCP":{"443":{"HTTPS":True}}})
    record=module.execute("inspect",value,source,None)
    monkeypatch.setattr(module,"binding",lambda *args:{"changed":True})
    result=module.execute("apply",approval(value,record),source,lambda *args:pytest.fail("must not POST"))
    assert result["state"]=="failed_partial" and result["post_attempted"] is False


def test_index_refresh_uses_fixed_policy_overrides(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch,"index-refresh")
    record=module.execute("inspect",value,source,None);record.update(state="dispatched",dispatch={"boot_id":module.boot_id()});module.save(record)
    invocation="7"*32;monkeypatch.setenv("INVOCATION_ID",invocation)
    monkeypatch.setattr(module,"private_record",lambda rid,path:module.load(rid))
    monkeypatch.setattr(module,"unit_state",lambda name:{"InvocationID":invocation,"MainPID":str(os.getpid())})
    calls=[]
    monkeypatch.setattr(module,"native",lambda argv,effect=False:calls.append(argv) or 0)
    module.private_worker(value["request_id"],module.artifact_path(value["artifact_sha256"]),None)
    assert calls==[module.apt_base()+["update"]] and module.load(value["request_id"])["state"]=="completed"


@pytest.mark.parametrize("force",["--force-confdef","--force-confold","--force=confdef,confold"])
def test_native_apt_keeps_only_known_conffile_force_policy(monkeypatch,force):
    module=payload();config=f'DPkg::Options:: "{force}";\n'
    monkeypatch.setattr(module,"native",lambda argv,effect=False:"apt 2.8.4\n" if argv[-1]=="--version" else config)
    assert module.apt_configuration()["hooks"]==[]


@pytest.mark.parametrize("kind",["symlink","mode","unbounded_count","unknown_name"])
def test_staging_remnant_exception_is_narrow_and_preserves_every_file(tmp_path,monkeypatch,kind):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    name=".write-abcdefgh" if kind!="unknown_name" else ".write-arbitrary"
    path=module.STORE/name;path.write_bytes(b"partial");path.chmod(0o600)
    if kind=="symlink":
        path.unlink();path.symlink_to(source)
    elif kind=="mode":path.chmod(0o644)
    elif kind=="unbounded_count":
        for index in range(17):
            extra=module.STORE/(".write-"+str(index).zfill(8));extra.write_bytes(b"partial");extra.chmod(0o600)
    with pytest.raises((module.Refusal,OSError)):module.execute("inspect",value,source,None)
    assert path.exists() or path.is_symlink()


def test_inspect_and_status_accept_only_minimal_selection_apply_requires_full():
    module=payload();value=request(selection=minimal_selection())
    assert module.validate_request("inspect",value)==value
    status={key:item for key,item in value.items() if key!="kind"}
    assert module.validate_request("status",status)==status
    with pytest.raises(module.Refusal):module.validate_request("inspect",request(selection=selection()))
    with pytest.raises(module.Refusal):module.validate_request("apply",{**status,"digest":"c"*64,"decision":"approve"})
    assert module.validate_request("apply",{**status,"selection":selection(),"digest":"c"*64,"decision":"approve"})["selection"]==selection()


def test_new_minimal_inspection_retains_core_derived_full_selection(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    derived=[]
    monkeypatch.setattr(module,"derive_selection",lambda selected,api:derived.append(selected) or selection(),raising=False)
    value["selection"]=minimal_selection()
    record=module.execute("inspect",value,source,None)
    assert record["selection"]==selection() and derived==[minimal_selection()]
    assert module.load(value["request_id"])["selection"]==selection()


def test_original_inspect_and_lost_response_status_use_retained_context_only(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    record=module.execute("inspect",value,source,None)
    before=module.receipt_path(value["request_id"]).read_bytes()
    monkeypatch.setattr(module,"derive_selection",lambda *args:pytest.fail("must not rederive original context"),raising=False)
    monkeypatch.setattr(module,"inspect_plan",lambda *args:pytest.fail("must not inspect replacement plan"))
    value["selection"]=minimal_selection()
    assert module.execute("inspect",value,source,None)==record
    status={key:item for key,item in value.items() if key!="kind"}
    assert module.execute("status",status,source,None)["record"]==record
    assert module.receipt_path(value["request_id"]).read_bytes()==before


@pytest.mark.parametrize("change",[{"account":"other"},{"uid":1002},{"node_key":"nodekey:"+"b"*64}])
def test_retained_minimal_identity_mismatch_cannot_adopt_existing_uuid(tmp_path,monkeypatch,change):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    module.execute("inspect",value,source,None)
    value["selection"]={**minimal_selection(),**change}
    with pytest.raises(module.Refusal) as error:module.execute("inspect",value,source,None)
    assert error.value.code=="request_identity_conflict"


def test_core_derives_account_gid_home_and_current_profile_then_verifies_full_binding(monkeypatch):
    from types import SimpleNamespace
    module=payload();bound=[];calls=[]
    monkeypatch.setattr(module.pwd,"getpwnam",lambda name:SimpleNamespace(pw_name=name,pw_uid=1001,pw_gid=1002,pw_dir="/home/user",pw_shell="/bin/bash"))
    monkeypatch.setattr(module,"binding",lambda selected,api:bound.append(copy.deepcopy(selected)))
    def api(method,endpoint):
        calls.append((method,endpoint));return 200,None,{"ID":"current-profile"}
    derived=module.derive_selection(minimal_selection(),api)
    assert derived=={**selection(),"gid":1002,"profile_id":"current-profile"} and bound==[derived]
    assert calls==[("GET","profiles/current")]


@pytest.mark.parametrize("field,value",[("pw_uid",1002),("pw_name","other"),("pw_gid",0),
    ("pw_dir","/"),("pw_shell","/usr/sbin/nologin")])
def test_derived_account_must_match_ordinary_selected_identity(monkeypatch,field,value):
    from types import SimpleNamespace
    module=payload();account={"pw_name":"fixture","pw_uid":1001,"pw_gid":1001,"pw_dir":"/home/user","pw_shell":"/bin/bash"}
    account[field]=value
    monkeypatch.setattr(module.pwd,"getpwnam",lambda name:SimpleNamespace(**account))
    monkeypatch.setattr(module,"binding",lambda *args:pytest.fail("invalid derived account admitted"))
    with pytest.raises(module.Refusal):module.derive_selection(minimal_selection(),lambda *args:(200,None,{"ID":"current-profile"}))


def test_status_missing_original_receipt_never_derives_stages_or_launches(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    module.execute("inspect",value,source,None)
    before={path.name:path.read_bytes() for path in module.STORE.iterdir()}
    monkeypatch.setattr(module,"derive_selection",lambda *args:pytest.fail("status cannot derive context"))
    monkeypatch.setattr(module,"write_file",lambda *args,**kwargs:pytest.fail("status cannot stage or save"))
    monkeypatch.setattr(module,"native",lambda *args,**kwargs:pytest.fail("status missing receipt cannot launch"))
    status={key:item for key,item in value.items() if key!="kind"};status["request_id"]="88888888-8888-4888-8888-888888888888"
    with pytest.raises(module.Refusal) as error:module.execute("status",status,source,None)
    assert error.value.code=="original_receipt_absent"
    assert {path.name:path.read_bytes() for path in module.STORE.iterdir()}==before


def test_apply_still_rejects_replacement_full_derived_context(tmp_path,monkeypatch):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    record=module.execute("inspect",value,source,None)
    apply=approval(value,record);apply["selection"]={**record["selection"],"profile_id":"replacement-profile"}
    monkeypatch.setattr(module,"native",lambda *args,**kwargs:pytest.fail("replacement context effect"))
    with pytest.raises(module.Refusal) as error:module.execute("apply",apply,source,None)
    assert error.value.code=="request_identity_conflict"


@pytest.mark.parametrize("state,active,pid,dirty,allowed",[
    ("completed","inactive","0",False,True),
    ("failed_partial","inactive","0",False,True),
    ("unknown","inactive","0",False,False),
    ("completed","active","12",False,False),
    ("completed","inactive","0",True,False)])
def test_collected_terminal_worker_can_advance_but_uncertain_active_or_dirty_cannot(tmp_path,monkeypatch,state,active,pid,dirty,allowed):
    module=payload();source,value,plan=root_fixture(module,tmp_path,monkeypatch)
    old=module.execute("inspect",value,source,None)
    old.update(state=state,dispatch={"boot_id":module.boot_id()})
    if state in module.TERMINAL:old["native_returncode"]=0
    module.save(old);original=module.receipt_path(value["request_id"]).read_bytes()
    monkeypatch.setattr(module,"unit_state",lambda name:{"LoadState":"not-found","ActiveState":active,"MainPID":pid})
    if dirty:
        def health():raise module.Refusal("package_intervention_required")
        monkeypatch.setattr(module,"package_health",health)
    monkeypatch.setattr(module,"inspect_plan",lambda kind,selected,api,approved=None:{**copy.deepcopy(plan),"kind":kind})
    new={**value,"kind":"ingress","request_id":"99999999-9999-4999-8999-999999999999"}
    if allowed:
        record=module.execute("inspect",new,source,None)
        assert record["state"]=="planned" and record["proposal"]["kind"]=="ingress"
    else:
        with pytest.raises(module.Refusal) as error:module.execute("inspect",new,source,None)
        assert error.value.code==("package_intervention_required" if dirty else "prior_operation_not_inactive")
    assert module.receipt_path(value["request_id"]).read_bytes()==original


# The team account, claudlobby (16-02 C2). Fixtures stand in for native root
# facts only: account databases, root files, units, apt and the daemon.

NODE_KEY = "nodekey:" + "a" * 64
DNS = "fixture.example.ts.net"


class Daemon:
    """The system tailscaled's local API, read-only, as the leaf sees it."""
    identity = {"pid": 812, "start": "4242", "binary_sha256": "f" * 64,
                "binary": [64768, 131, 1700000000000000000, 30000000], "socket": [25, 1020, 1]}

    def __init__(self, version, serve=None):
        self.version, self.serve, self.reads = version, serve, []

    def __call__(self, method, endpoint, body=None, etag=None):
        assert method == "GET", "inspection never writes Serve"
        self.reads.append(endpoint)
        if endpoint == "status":
            return 200, None, {"Version": self.version, "BackendState": "Running", "TUN": True,
                               "Self": {"PublicKey": NODE_KEY, "DNSName": DNS + "."}, "CertDomains": [DNS]}
        if endpoint == "profiles/current":
            return 200, None, {"ID": "p001", "Name": "fixture"}
        assert endpoint == "serve-config"
        return 200, "fixture-etag", copy.deepcopy(self.serve)


NATIVE = {
    ("/usr/bin/systemctl", "--version"): "systemd 255 (255.4-1ubuntu8)\n",
    ("/usr/bin/apt-get", "--version"): "apt 2.8.3 (amd64)\n",
    ("/usr/bin/apt-config", "dump"): 'APT::Architecture "amd64";\nDPkg::Post-Invoke:: "/usr/bin/fixture-hook";\n',
    ("/usr/bin/dpkg", "--audit"): "",
    ("/usr/bin/dpkg", "--print-architecture"): "amd64\n",
    ("/usr/bin/dpkg", "--print-foreign-architectures"): "",
    ("/usr/bin/apt-mark", "showhold"): "",
}
INSTALLED = ("ii  git 1:2.43.0-1ubuntu7 amd64\nii  python3-venv 3.12.3-0ubuntu1 amd64\n"
             "ii  ca-certificates 20240203 all\nii  tmux 3.4-1build1 amd64\nii  gh 2.45.0-1ubuntu0.3 amd64\n")
SIMULATED = ("Inst libjq1 (1.7.1-3build1 Ubuntu:24.04/noble [amd64])\n"
             "Inst jq (1.7.1-3build1 Ubuntu:24.04/noble [amd64])\n")
# What the page browser's libraries would add, beside this card's own packages.
PAGE_LIBRARIES = ("Inst libnspr4 (2:4.35-1.1build1 Ubuntu:24.04/noble [amd64])\n"
                  "Inst libnss3 (2:3.98-1build1 Ubuntu:24.04/noble [amd64])\n")


def native_root(module, monkeypatch, accounts=None, units=None, effects=None):
    """The real binding, manager, package and proposal code, as root on a
    fixture Ubuntu 24.04. accounts maps a name to its pwd fields; absent names
    raise KeyError as NSS does. units overrides unit states by name. effects,
    when given, answers every effect and systemd-run. Returns every argv."""
    import stat
    from types import SimpleNamespace
    accounts = {"fixture": {"pw_uid": 1001, "pw_gid": 1001, "pw_dir": "/home/user"}} if accounts is None else accounts

    def entry(name):
        fields = {"pw_name": name, "pw_shell": "/bin/bash", "pw_passwd": "x", **accounts[name]}
        return SimpleNamespace(**fields)
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(module.pwd, "getpwnam", entry)
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    # The relay's own files, units and socket have their tests below; here it is as installed.
    monkeypatch.setattr(module, "relay_proxy", lambda: None)
    monkeypatch.setattr(module, "relay_state", lambda uid, account, home: "install")
    monkeypatch.setattr(module, "relay_ready", lambda uid, account, home: None)
    monkeypatch.setattr(module, "relay_activate", lambda selection, planned: None)
    monkeypatch.setattr(module.Path, "read_text", lambda path: 'ID=ubuntu\nVERSION_ID="24.04"\n'
                        if str(path) == "/etc/os-release" else pytest.fail(f"unexpected read {path}"))
    monkeypatch.setattr(module.Path, "read_bytes", lambda path: b"synthetic-machine"
                        if str(path) == "/etc/machine-id" else pytest.fail(f"unexpected read {path}"))
    is_dir, lstat = module.Path.is_dir, module.Path.lstat
    monkeypatch.setattr(module.Path, "is_dir", lambda path: str(path) == "/run/systemd/system" or is_dir(path))
    monkeypatch.setattr(module.Path, "lstat", lambda path: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_nlink=1)
                        if str(path).startswith("/usr/lib/systemd/system/") else lstat(path))
    states = {} if units is None else units

    def unit_state(name):
        template = name.split("@", 1)[0] + "@.service"
        return {"LoadState": "loaded", "FragmentPath": "/usr/lib/systemd/system/" + template, "DropInPaths": "",
                "ActiveState": "inactive", "SubState": "dead", "MainPID": "0", **states.get(name, {})}
    monkeypatch.setattr(module, "unit_state", unit_state)
    calls = []

    def native(argv, effect=False):
        calls.append(argv)
        if effect or argv[0] == "/usr/bin/systemd-run":
            assert effects, f"unexpected effect {argv}"
            return effects(argv)
        if tuple(argv) in NATIVE:
            return NATIVE[tuple(argv)]
        if argv[0] == "/usr/bin/dpkg-query":
            return INSTALLED
        assert argv[:3] == ["/usr/bin/apt-get", "--no-install-recommends", "--no-remove"]
        assert argv[3:][argv[3:].index("--simulate"):][:4] == ["--simulate", "install", "--", "jq"]
        assert argv[argv.index("--") + 2:] in ([], [*module.PAGE_BROWSER_SEEDS])
        # Two of them at once: only the package plan's own takes apt's lock.
        assert ("Debug::NoLocking=true" in argv) == (argv[-1] != "jq")
        return SIMULATED + (PAGE_LIBRARIES if argv[-1] != "jq" else "")
    monkeypatch.setattr(module, "native", native)
    return calls


GOLDEN = json.loads((ROOT / "tests/fixtures/linux-system-other-account-golden.json").read_text())


@pytest.mark.parametrize("kind", ["system", "index-refresh", "ingress"])
def test_other_accounts_proposals_match_the_golden_copy(monkeypatch, kind):
    """Byte for byte what the leaf proposed for them before the team account."""
    module = payload()
    native_root(module, monkeypatch)
    api = Daemon(STAMP)
    derived = module.derive_selection(minimal_selection(), api)
    assert module.canonical(derived).decode() == GOLDEN["selection"]
    assert module.canonical(module.inspect_plan(kind, derived, api)).decode() == GOLDEN["proposals"][kind]
    assert api.reads.count("serve-config") == (kind == "ingress")


RID = "11111111-1111-4111-8111-111111111111"
LATER = "55555555-5555-4555-8555-555555555555"
TEAM_HOME = "/home/claudlobby"
USERADD = ["/usr/sbin/useradd", "--uid", "1002", "--user-group", "--create-home", "--home-dir", TEAM_HOME,
           "--shell", "/bin/bash", "--comment", "Claudlobby team", "--expiredate", "", "--inactive", "-1",
           "--key", "HOME_MODE=0700", "--key", "SUB_UID_COUNT=0", "--key", "SUB_GID_COUNT=0",
           "--key", "PASS_MAX_DAYS=-1", "--", "claudlobby"]
# The record keys the website's decoder admits (lib/linux-system-transport.ts).
RECORD_KEYS = {"schema_version", "request_id", "selection", "artifact_sha256", "proposal", "digest", "created_at",
               "expires_at", "state", "effect", "dispatch", "submission", "response_code", "after_etag", "after_digest",
               "post_attempted", "invocation_id", "hook_verified", "manager_observation", "native_returncode", "code"}
ROOT_FILES = ("passwd", "group", "shadow", "gshadow", "subuid", "subgid", "nsswitch", "sudoers")
# Ubuntu 24.04's own /etc/sudoers, cut to the lines that matter here.
UBUNTU_SUDOERS = ("#\n# This file MUST be edited with the visudo command as root.\n#\nDefaults\tenv_reset\n"
                  "Defaults\tuse_pty\n# (#1011624)\n#Defaults:%sudo env_keep += \"EDITOR\"\n"
                  "root\tALL=(ALL:ALL) ALL\n%admin ALL=(ALL) ALL\n%sudo\tALL=(ALL:ALL) ALL\n\n"
                  "# See sudoers(5) for more information on \"@include\" directives:\n\n@includedir /etc/sudoers.d\n")


def node(kind, mode, uid, size=0):
    from types import SimpleNamespace
    return SimpleNamespace(st_mode=kind | mode, st_uid=uid, st_size=size, st_nlink=1)


def directory_node(mode=0o700, uid=1002):
    import stat
    return node(stat.S_IFDIR, mode, uid)


class Computer:
    """A fixture Ubuntu computer for the team account. NSS answers from the
    same entries its /etc files are written from; the useradd model adds the
    team as Ubuntu does with the leaf's fixed arguments."""

    def __init__(self, module, monkeypatch, tmp_path):
        import hashlib
        from types import SimpleNamespace
        self.module, self.monkeypatch = module, monkeypatch
        self.users = {"root": {"pw_uid": 0, "pw_gid": 0, "pw_dir": "/root"},
                      "fixture": {"pw_uid": 1001, "pw_gid": 1001, "pw_dir": "/home/user"},
                      "nobody": {"pw_uid": 65534, "pw_gid": 65534, "pw_dir": "/nonexistent",
                                 "pw_shell": "/usr/sbin/nologin"}}
        self.groups = {"root": {"gid": 0, "mem": []}, "sudo": {"gid": 27, "mem": ["fixture"]},
                       "fixture": {"gid": 1001, "mem": []}, "nogroup": {"gid": 65534, "mem": []}}
        self.shadow = {"root": "root:*:20000:0:99999:7:::", "fixture": "fixture:$6$salt$hash:20000:0:99999:7:::"}
        self.gshadow = {"root": "root:*::", "sudo": "sudo:*::fixture", "fixture": "fixture:!::"}
        self.extra = {"nsswitch": "passwd:         files systemd\ngroup:          files systemd\nshadow:         files\n",
                      "subuid": "fixture:100000:65536\n", "subgid": "fixture:100000:65536\n",
                      "sudoers": UBUNTU_SUDOERS}
        self.sudoers_d = {"README": "# Files here are read unless a name ends in ~ or holds a dot.\n",
                          "90-cloud-init-users": "# User rules for fixture\nfixture ALL=(ALL) NOPASSWD:ALL\n"}
        self.passwd_tail = ""           # raw lines NSS does not answer for
        self.nss_uids, self.nss_gids = set(), set()  # ids NSS answers for beyond the files
        self.nodes, self.units, self.effects = {}, {}, []
        self.useradd_rc, self.apt_rc, self.made_shell = 0, 0, "/bin/bash"
        self.daemon = Daemon(STAMP)
        # The store and staged source first: native_root fences pathlib reads.
        store = tmp_path / "store"
        store.mkdir(mode=0o700)
        monkeypatch.setattr(module, "STORE", store)
        monkeypatch.setattr(module, "SETTLED", tmp_path / "settled")
        self.source = tmp_path / "incoming.sh"
        self.source.write_bytes(SCRIPT.read_bytes())
        self.source.chmod(0o500)
        self.sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.files = tmp_path / "root"
        (self.files / "proc").mkdir(parents=True)
        self.process(1, uid=0)
        self.process(4242, uid=1001)
        paths = {name: str(self.files / name) for name in ROOT_FILES + ("sudoers.d",)}
        monkeypatch.setattr(module, "PATHS", {**module.PATHS, **paths, "proc": str(self.files / "proc")})
        monkeypatch.setattr(module, "OWNER", os.geteuid())
        native_root(module, monkeypatch, accounts=self.users, units=self.units, effects=self.effect)

        def user(name):
            return SimpleNamespace(**{"pw_name": name, "pw_shell": "/bin/bash", "pw_passwd": "x", **self.users[name]})

        def group(name):
            entry = self.groups[name]
            return SimpleNamespace(gr_name=name, gr_gid=entry["gid"], gr_mem=list(entry["mem"]),
                                   gr_passwd=entry.get("passwd", "x"))

        def by_uid(uid):
            for name, entry in self.users.items():
                if entry["pw_uid"] == uid:
                    return user(name)
            if uid in self.nss_uids:
                return SimpleNamespace(pw_name="dynamic", pw_uid=uid, pw_gid=uid, pw_dir="/", pw_shell="/bin/false")
            raise KeyError(uid)

        def by_gid(gid):
            for name, entry in self.groups.items():
                if entry["gid"] == gid:
                    return group(name)
            if gid in self.nss_gids:
                return SimpleNamespace(gr_name="dynamic", gr_gid=gid, gr_mem=[], gr_passwd="x")
            raise KeyError(gid)
        monkeypatch.setattr(module.pwd, "getpwnam", user)
        monkeypatch.setattr(module.pwd, "getpwuid", by_uid)
        monkeypatch.setattr(module.pwd, "getpwall", lambda: [user(name) for name in self.users])
        monkeypatch.setattr(module.grp, "getgrnam", group)
        monkeypatch.setattr(module.grp, "getgrgid", by_gid)
        monkeypatch.setattr(module.grp, "getgrall", lambda: [group(name) for name in self.groups])
        monkeypatch.setattr(module.os, "getgrouplist", lambda name, gid: [gid] + [
            entry["gid"] for entry in self.groups.values() if name in entry["mem"]])
        monkeypatch.setattr(module, "lstat", lambda path: self.nodes.get(str(path)))
        monkeypatch.setattr(module, "boot_id", lambda: "22222222-2222-4222-8222-222222222222")
        # The manager wait has its own tests; here lingering is an effect seen.
        monkeypatch.setattr(module, "wait_manager", lambda selected, expected: {
            "configuration": expected, "runtime": {}, "ordinary_user_bus": "unproved"})
        self.write()

    def write(self):
        passwd = "".join(f"{name}:{entry.get('pw_passwd', 'x')}:{entry['pw_uid']}:{entry['pw_gid']}::"
                         f"{entry['pw_dir']}:{entry.get('pw_shell', '/bin/bash')}\n" for name, entry in self.users.items())
        group = "".join(f"{name}:{entry.get('passwd', 'x')}:{entry['gid']}:{','.join(entry['mem'])}\n"
                        for name, entry in self.groups.items())
        contents = {"passwd": passwd + self.passwd_tail, "group": group,
                    "shadow": "".join(line + "\n" for line in self.shadow.values()),
                    "gshadow": "".join(line + "\n" for line in self.gshadow.values()), **self.extra}
        for name in ROOT_FILES:
            path = self.files / name
            if name in contents:
                path.write_text(contents[name])
            elif path.exists():
                path.unlink()
        folder = self.files / "sudoers.d"
        folder.mkdir(exist_ok=True)
        for path in folder.iterdir():
            path.unlink()
        for name, text in self.sudoers_d.items():
            (folder / name).write_text(text)

    def process(self, pid, uid=None, gid=None):
        uid, gid = (uid, uid if gid is None else gid) if uid is not None else (0, gid)
        (self.files / "proc" / str(pid)).mkdir(exist_ok=True)
        (self.files / "proc" / str(pid) / "status").write_bytes(
            b"Name:\tfixture\nUid:\t%d\t%d\t%d\t%d\nGid:\t%d\t%d\t%d\t%d\n" % ((uid,) * 4 + (gid,) * 4))

    def add_team(self, uid, shell="/bin/bash"):
        """What useradd makes with the leaf's arguments on Ubuntu 24.04."""
        self.users["claudlobby"] = {"pw_uid": uid, "pw_gid": uid, "pw_dir": TEAM_HOME, "pw_shell": shell}
        self.groups["claudlobby"] = {"gid": uid, "mem": []}
        self.shadow["claudlobby"] = "claudlobby:!:20000:0::7:::"
        self.gshadow["claudlobby"] = "claudlobby:!::"
        self.nodes[TEAM_HOME] = directory_node(uid=uid)
        self.write()

    def effect(self, argv):
        self.effects.append(argv)
        if argv[0] == "/usr/bin/systemd-run":
            return ""
        if argv[0] == "/usr/sbin/useradd":
            if self.useradd_rc == 0:
                self.add_team(int(argv[argv.index("--uid") + 1]), self.made_shell)
            return self.useradd_rc
        if argv[:1] == ["/usr/bin/apt-get"] and argv[-1] != "update":
            request_id = next(a for a in argv if a.startswith("DPkg::Pre-Install-Pkgs::=")).rsplit(" ", 1)[1]
            current = self.module.load(request_id)
            actions = current["proposal"]["packages"]["actions"]
            current["hook_verified"] = {"invocation_id": current["invocation_id"], "actions_digest": self.module.digest(actions),
                                        "counts": {"unpack": len(actions), "configure": len(actions)}}
            self.module.save(current)
            return self.apt_rc
        assert argv[0] in ("/usr/bin/apt-get", "/usr/bin/loginctl"), argv
        return 0

    def done(self):
        """The effects that change the computer, in order."""
        return [argv for argv in self.effects if argv[0] != "/usr/bin/systemd-run"]

    def inspect(self, kind="system", uid=1002, request_id=RID, account="claudlobby"):
        value = {"schema_version": 1, "request_id": request_id, "artifact_sha256": self.sha, "kind": kind,
                 "selection": {"account": account, "uid": uid, "node_key": NODE_KEY}}
        return self.module.execute("inspect", value, self.source, self.daemon)

    def apply(self, record):
        value = {"schema_version": 1, "request_id": record["request_id"], "artifact_sha256": self.sha,
                 "selection": record["selection"], "digest": record["digest"], "decision": "approve"}
        return self.module.execute("apply", value, self.source, self.daemon)

    def work(self, request_id=RID):
        invocation = "6" * 32
        self.monkeypatch.setenv("INVOCATION_ID", invocation)
        unit = self.module.unit_name(request_id)
        self.units[unit] = {"InvocationID": invocation, "MainPID": str(os.getpid()), "ActiveState": "active"}
        self.module.private_worker(request_id, self.module.artifact_path(self.sha), self.daemon)
        self.units[unit] = {"InvocationID": "", "MainPID": "0", "ActiveState": "inactive"}
        return self.module.load(request_id)

    def run(self, request_id=RID, uid=1002):
        record = self.inspect(uid=uid, request_id=request_id)
        assert self.apply(record)["submission"] == "exec_acknowledged"
        return self.work(request_id)


@pytest.fixture
def computer(tmp_path, monkeypatch):
    return Computer(payload(), monkeypatch, tmp_path)


def test_an_absent_team_account_gets_a_create_proposal(computer):
    module = computer.module
    assert module.team_state() == "absent"
    record = computer.inspect()
    team = {"account": "claudlobby", "uid": 1002, "gid": 1002, "home": TEAM_HOME, "node_key": NODE_KEY, "profile_id": "p001"}
    assert record["selection"] == team and record["proposal"]["binding"]["selection"] == team
    proposal = record["proposal"]
    assert set(proposal) == {"kind", "binding", "packages", "manager", "relay", "page_browser", "disclosure", "login"}
    assert list(proposal["login"]) == ["account", "uid", "gid", "home", "shell", "state"]
    assert proposal["login"] == {"account": "claudlobby", "uid": 1002, "gid": 1002, "home": TEAM_HOME,
                                 "shell": "/bin/bash", "state": "create"}
    assert proposal["disclosure"] == " ".join((module.DISCLOSURE.replace(module.GH_LINE, module.GH_PRESENT_LINE), module.TEAM_DISCLOSURE, module.RELAY_DISCLOSURE,
                                               module.PAGE_BROWSER_DISCLOSURE, module.SETTLED_DISCLOSURE))
    assert "Setup never removes this account." in proposal["disclosure"]
    assert "serve-config" in computer.daemon.reads and computer.effects == []
    # Only the team's system proposal carries the block.
    refresh = computer.inspect(kind="index-refresh", request_id=LATER)["proposal"]
    assert "login" not in refresh and refresh["binding"]["selection"] == team
    with pytest.raises(module.Refusal) as error:
        computer.inspect(kind="ingress", request_id="66666666-6666-4666-8666-666666666666")
    assert error.value.code == "account_changed"


def test_routes_on_other_ports_and_local_account_sources_are_admitted(computer):
    computer.daemon.serve = {"TCP": {"8443": {"HTTPS": True}},
                             "Web": {"other.example.ts.net:8443": {"Handlers": {"/": {"Text": "other"}}}}}
    # glibc: a name ends at a colon or a space, a line starting with # names
    # no database, and a later line replaces an earlier one; an action on
    # another database does not touch accounts.
    computer.extra["nsswitch"] = ("# local\npasswd: files\ngroup:files\n\tgroup files systemd\n"
                                  "hosts: files mdns4_minimal [NOTFOUND=return] dns\n")
    computer.extra["subuid"] = "fixture:100000:65536\nmalformed\n"
    computer.write()
    assert computer.inspect()["proposal"]["login"]["state"] == "create"


UBUNTU_NSSWITCH = ("passwd:         files systemd\ngroup:          files systemd\nshadow:         files systemd\n"
                   "gshadow:        files systemd\n\nhosts:          files mdns4_minimal [NOTFOUND=return] dns\n"
                   "networks:       files\n\nprotocols:      db files\nservices:       db files\nethers:         db files\n"
                   "rpc:            db files\n\nnetgroup:       nis\n")


@pytest.mark.parametrize("present", [False, True])
def test_ubuntu_s_own_nsswitch_is_admitted(computer, present):
    if present:
        computer.add_team(1500)
    computer.extra["nsswitch"] = UBUNTU_NSSWITCH
    computer.write()
    assert computer.inspect(uid=1500 if present else 1002)["proposal"]["login"]["state"] == (
        "present" if present else "create")


@pytest.mark.parametrize("kind", ["link", "folder"])
def test_a_link_or_folder_in_sudoers_d_refuses_before_any_effect(computer, kind):
    # Stricter than sudo, which follows a link and skips a folder. A link is
    # never opened (main answers its OSError as inspection_unavailable).
    computer.write()
    entry = computer.files / "sudoers.d" / "team"
    entry.symlink_to(computer.files / "sudoers") if kind == "link" else entry.mkdir()
    with pytest.raises((computer.module.Refusal, OSError)) as error:
        computer.inspect()
    assert kind == "link" and isinstance(error.value, OSError) or error.value.code == "unsafe_file"
    assert not computer.module.receipt_path(RID).exists() and computer.effects == []


def test_the_uid_is_the_next_one_by_the_rule_over_the_raw_files(computer):
    # A line NSS does not answer for still counts, as in the probe.
    computer.passwd_tail = "#old:x:2500:2500\n"
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.inspect()
    assert error.value.code == "team_uid_changed"
    assert computer.inspect(uid=2501)["proposal"]["login"]["uid"] == 2501


RULE = json.loads((ROOT / "tests/fixtures/next-uid-rule.json").read_text())


@pytest.mark.parametrize("case", RULE["cases"], ids=[case["case"] for case in RULE["cases"]])
def test_the_leaf_computes_the_probes_next_uid_rule(case):
    """The table tests/test_host_readiness_probe.py runs against the probe."""
    module = payload()
    passwd, group = (b"".join(text.encode("latin-1") * count for text, count in case[name]) for name in ("passwd", "group"))
    if case["logins_null"]:
        with pytest.raises(module.Refusal) as error:
            module.next_uid(passwd, group)
        assert error.value.code == "team_uid_changed"
    else:
        assert module.next_uid(passwd, group) == case["next_uid"]


def _set(target, **values):
    return lambda c: getattr(c, target).update(values)


PLAN_REFUSALS = {
    "group-left": ("team_leftovers", lambda c: c.groups.update(claudlobby={"gid": 900, "mem": []})),
    "home-left": ("team_home_exists", lambda c: c.nodes.update({TEAM_HOME: directory_node(0o755, 0)})),
    "home-link": ("team_home_exists", lambda c: c.nodes.update({TEAM_HOME: node(0o120000, 0o777, 0)})),
    "uid-taken-in-files": ("team_uid_changed", lambda c: c.users.update(
        late={"pw_uid": 1002, "pw_gid": 1001, "pw_dir": "/home/alice"})),
    "uid-taken-outside-files": ("team_uid_changed", lambda c: c.nss_uids.add(1002)),
    "gid-taken-outside-files": ("team_uid_changed", lambda c: c.nss_gids.add(1002)),
    "no-free-uid": ("team_uid_changed", lambda c: c.groups.update(top={"gid": 59999, "mem": []})),
    "files-over-512-lines": ("team_uid_changed", lambda c: setattr(c, "passwd_tail", "\n" * 600)),
    "subuid-names-it": ("team_leftovers", lambda c: c.extra.update(subuid="claudlobby:165536:65536\n")),
    "subgid-names-its-id": ("team_leftovers", lambda c: c.extra.update(subgid="1002:165536:65536\n")),
    "subuid-range-holds-it": ("team_leftovers", lambda c: c.extra.update(subuid="fixture:1000:5000\n")),
    "mail-spool-left": ("team_leftovers", lambda c: c.nodes.update({"/var/mail/claudlobby": node(0o100000, 0o660, 0)})),
    "process-uid": ("team_uid_unavailable", lambda c: c.process(5555, uid=1002, gid=1001)),
    "process-gid": ("team_uid_unavailable", lambda c: c.process(5555, uid=1001, gid=1002)),
    "user-manager-active": ("team_uid_unavailable", lambda c: c.units.update({"user@1002.service": {"ActiveState": "active"}})),
    "user-manager-ending": ("team_uid_unavailable", lambda c: c.units.update({"user@1002.service": {"ActiveState": "deactivating"}})),
    "user-manager-unread": ("team_uid_unavailable", lambda c: c.units.update({"user@1002.service": {"ActiveState": ""}})),
    "runtime-dir": ("team_uid_unavailable", lambda c: c.nodes.update({"/run/user/1002": directory_node()})),
    "sss": ("team_directory_service", _set("extra", nsswitch="passwd: files sss\ngroup: files systemd\n")),
    "ldap-group": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files ldap\n")),
    "compat": ("team_directory_service", _set("extra", nsswitch="passwd: compat\ngroup: compat\n")),
    "action": ("team_directory_service", _set("extra", nsswitch="passwd: files [NOTFOUND=return]\ngroup: files\n")),
    "passwd-twice": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\npasswd: winbind\n")),
    "no-group-line": ("team_directory_service", _set("extra", nsswitch="passwd: files\n")),
    "no-nsswitch": ("team_directory_service", lambda c: c.extra.pop("nsswitch")),
    # Read as glibc reads it: these once passed as files only.
    "no-colon": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\npasswd sss\n")),
    "later-line-wins": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\n  group:ldap\n")),
    "bare-name": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\ngroup\n")),
    "no-sources": ("team_directory_service", _set("extra", nsswitch="passwd:\npasswd: files\ngroup: files\n")),
    "other-name": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\npasswd_compat: nis\n")),
    "overridden-action": ("team_directory_service", _set("extra", nsswitch=(
        "passwd: files\ngroup: files [!UNAVAIL=return]\ngroup: files\n"))),
    "gshadow-left": ("team_leftovers", _set("gshadow", claudlobby="claudlobby:!::")),
    "sudo-rule-left": ("team_leftovers", _set("sudoers_d", team="claudlobby ALL=(ALL) NOPASSWD:ALL\n")),
    "sudo-include-elsewhere": ("team_leftovers", _set("extra", sudoers=UBUNTU_SUDOERS + "@include /etc/sudoers.local\n")),
    # To sudo, # before digits is a uid, not a comment.
    "sudo-uid-then-name": ("team_leftovers", _set("sudoers_d", team="#1001,claudlobby ALL=(ALL) NOPASSWD: ALL\n")),
    # sudo joins a quoted word across a continued line: the user is claudlobby.
    "sudo-quoted-continued": ("team_leftovers", _set("sudoers_d", team='"claud\\\n  lobby" ALL=(ALL) NOPASSWD: ALL\n')),
    # glibc 2.39 has no inline comment: this line tries a module "#", then sss.
    "inline-hash-source": ("team_directory_service", _set("extra", nsswitch="passwd: files # sss\ngroup: files\n")),
    # sudo carries a continuation from one file into the next.
    "sudo-continued-across-files": ("team_leftovers", _set("sudoers_d", a='"claud\\\n', b='lobby" ALL=(ALL) NOPASSWD: ALL\n')),
    "sudo-quoted-continued-crlf": ("team_leftovers", _set("sudoers_d", team='"claud\\ \t\r\n\tlobby" ALL=(ALL) ALL\r\n')),
    "gshadow-oversize": ("team_leftovers", _set("gshadow", big="big:!::" + "x" * 262144)),
    "initgroups-ldap": ("team_directory_service", _set("extra", nsswitch="passwd: files\ngroup: files\ninitgroups: ldap\n")),
    "443-served": ("occupied_443", lambda c: setattr(c.daemon, "serve", {"TCP": {"443": {"HTTPS": True}}})),
    "443-routed": ("occupied_443", lambda c: setattr(c.daemon, "serve", {"Web": {
        "other.example.ts.net:443": {"Handlers": {"/": {"Proxy": "unix:/home/alice/owner.sock"}}}}})),
}


@pytest.mark.parametrize("name", sorted(PLAN_REFUSALS))
def test_each_team_plan_condition_refuses_on_its_own(computer, name):
    code, change = PLAN_REFUSALS[name]
    change(computer)
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.inspect()
    assert error.value.code == code
    assert not computer.module.receipt_path(RID).exists() and computer.effects == []


def test_an_ended_session_of_a_removed_account_does_not_hold_its_uid(computer):
    # systemd keeps a user manager that ended badly listed as failed, even after
    # its account is deleted. Nothing of it runs, so the uid is free.
    computer.units["user@1002.service"] = {"ActiveState": "failed"}
    computer.write()
    assert computer.inspect()["proposal"]["login"]["state"] == "create"


@pytest.mark.parametrize("name", sorted(name for name, (code, _) in PLAN_REFUSALS.items()
                                        if code == "team_uid_unavailable" and not name.startswith("user-manager")))
def test_a_failed_session_does_not_excuse_what_is_still_there(computer, name):
    PLAN_REFUSALS[name][1](computer)
    computer.units["user@1002.service"] = {"ActiveState": "failed"}
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.inspect()
    assert error.value.code == "team_uid_unavailable" and computer.effects == []


@pytest.mark.parametrize("shadow", ["claudlobby:!:20000:0::7:::", "claudlobby:*:20000:0:-1:7:-1:-1:",
                                    "claudlobby:!*:20000:0::7:::", "claudlobby:!::0::7:::", "claudlobby:!:010:0::7:::"])
def test_a_conforming_account_is_adopted_without_useradd(computer, shadow):
    computer.add_team(1500)
    computer.shadow["claudlobby"] = shadow
    computer.nodes["/var/mail/claudlobby"] = node(0o100000, 0o660, 1500)
    computer.write()
    assert computer.module.team_state() == "conforming"
    record = computer.inspect(uid=1500)
    assert record["proposal"]["login"] == {"account": "claudlobby", "uid": 1500, "gid": 1500, "home": TEAM_HOME,
                                           "shell": "/bin/bash", "state": "present"}
    assert record["selection"]["gid"] == 1500 and record["selection"]["home"] == TEAM_HOME
    assert computer.apply(record)["submission"] == "exec_acknowledged"
    final = computer.work()
    assert final["state"] == "completed" and set(final) <= RECORD_KEYS
    assert [argv[0] for argv in computer.done()] == ["/usr/bin/apt-get", "/usr/bin/loginctl"]


@pytest.mark.parametrize("gshadow", [None, "claudlobby:::", "claudlobby:*::"])
def test_a_group_with_no_gshadow_line_or_a_locked_one_conforms(computer, gshadow):
    # No line: newgrp falls back to the /etc/group field, x here, which no
    # password matches; an empty field admits no one who is not a member.
    computer.add_team(1500)
    if gshadow is None:
        computer.gshadow.pop("claudlobby")
    else:
        computer.gshadow["claudlobby"] = gshadow
    computer.write()
    assert computer.module.team_state() == "conforming"
    assert computer.inspect(uid=1500)["proposal"]["login"]["state"] == "present"


SUDO_ADMITTED = {
    "commented-out": "# rules for the team live elsewhere\n#alice ALL=(ALL) ALL\n",
    "another-word": "claudlobby_old ALL=(ALL) ALL\n",
    "include-here": "#includedir /etc/sudoers.d\n@includedir   /etc/sudoers.d  \n#includes no other file\n",
}


@pytest.mark.parametrize("present", [False, True])
def test_sudo_rules_that_sudo_never_reads_for_the_team_are_admitted(computer, present):
    for name, text in SUDO_ADMITTED.items():
        computer.sudoers_d[name.replace("-", "")] = text
    # sudo skips these names in sudoers.d, so a rule in them grants nothing.
    for name in ("team~", "team.disabled", "90-team.dpkg-old"):
        computer.sudoers_d[name] = "claudlobby ALL=(ALL) NOPASSWD:ALL\n@include /tmp/elsewhere\n"
    computer.sudoers_d.update({f"rule{n:02d}": "# none\n" for n in range(59)})  # 64 read, the bound
    if present:
        computer.add_team(1500)
    computer.write()
    assert computer.module.team_state() == ("conforming" if present else "absent")
    login = computer.inspect(uid=1500 if present else 1002)["proposal"]["login"]
    assert login["state"] == ("present" if present else "create")


def _team(uid=1500, **fields):
    def change(c):
        c.add_team(uid)
        c.users["claudlobby"].update(fields)
    return change


def _then(first, second):
    return lambda c: (first(c), second(c))


POLICY_REFUSALS = {
    "uid-below-1000": ("team_account_uid", 999, _team(999)),
    "uid-above-59999": ("team_account_uid", 60001, _team(60001)),
    "uid-shared": ("team_account_uid", 1500, _then(_team(), _set(
        "users", alias={"pw_uid": 1500, "pw_gid": 1001, "pw_dir": "/home/example"}))),
    "gid-differs": ("team_account_group", 1500, _team(pw_gid=1001)),
    "group-member": ("team_account_group", 1500, _then(_team(), lambda c: c.groups["claudlobby"]["mem"].append("fixture"))),
    "other-group": ("team_account_group", 1500, _then(_team(), lambda c: c.groups["sudo"]["mem"].append("claudlobby"))),
    "shared-primary-group": ("team_account_group", 1500, _then(_team(), _set(
        "users", mate={"pw_uid": 1600, "pw_gid": 1500, "pw_dir": "/home/olduser"}))),
    "group-renamed": ("team_account_group", 1500, _then(_team(), lambda c: c.groups.update(
        renamed=c.groups.pop("claudlobby")))),
    "shell": ("team_account_shell", 1500, _team(pw_shell="/bin/sh")),
    "home-elsewhere": ("team_account_home", 1500, _team(pw_dir="/home/example")),
    "home-group-open": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.update({TEAM_HOME: directory_node(0o750, 1500)}))),
    "home-foreign": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.update({TEAM_HOME: directory_node(0o700, 1001)}))),
    "home-link": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.update({TEAM_HOME: node(0o120000, 0o777, 1500)}))),
    "home-missing": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.pop(TEAM_HOME))),
    "mail-not-empty": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.update(
        {"/var/mail/claudlobby": node(0o100000, 0o660, 1500, size=12)}))),
    "mail-foreign": ("team_account_home", 1500, _then(_team(), lambda c: c.nodes.update(
        {"/var/mail/claudlobby": node(0o100000, 0o660, 1001)}))),
    "password-hash": ("team_account_password", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:$6$s$h:20000:0::7:::"))),
    "locked-hash": ("team_account_password", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!$6$s$h:20000:0::7:::"))),
    "no-password": ("team_account_password", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby::20000:0::7:::"))),
    "passwd-field": ("team_account_password", 1500, _team(pw_passwd="")),
    "no-shadow-line": ("team_account_password", 1500, _then(_team(), lambda c: c.shadow.pop("claudlobby"))),
    "maximum-age": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:20000:0:99999:7:::"))),
    "inactivity": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:20000:0::7:30::"))),
    "expires": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:20000:0::7::20500:"))),
    "must-change": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:0:0::7:::"))),
    "subuid": ("team_account_ids", 1500, _then(_team(), _set("extra", subuid="claudlobby:165536:65536\n"))),
    "subgid-range": ("team_account_ids", 1500, _then(_team(), _set("extra", subgid="fixture:1000:1000\n"))),
    "directory-service": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files sss\ngroup: files\n"))),
    "directory-service-no-colon": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\ngroup sss\n"))),
    "must-change-00": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:00:0::7:::"))),
    "must-change-signed": ("team_account_expiry", 1500, _then(_team(), _set("shadow", claudlobby="claudlobby:!:-0:0::7:::"))),
    "gshadow-administrator": ("team_account_group", 1500, _then(_team(), _set("gshadow", claudlobby="claudlobby:!:fixture:"))),
    "gshadow-member": ("team_account_group", 1500, _then(_team(), _set("gshadow", claudlobby="claudlobby:!::fixture"))),
    "gshadow-hash": ("team_account_group", 1500, _then(_team(), _set("gshadow", claudlobby="claudlobby:$6$s$h::"))),
    "gshadow-locked-hash": ("team_account_group", 1500, _then(_team(), _set("gshadow", claudlobby="claudlobby:!$6$s$h::"))),
    "gshadow-short": ("team_account_group", 1500, _then(_team(), _set("gshadow", claudlobby="claudlobby:!:"))),
    "gshadow-twice": ("team_account_group", 1500, _then(_team(), _set("gshadow", again="claudlobby:!::"))),
    "group-file-hash": ("team_account_group", 1500, _then(_team(), lambda c: (
        c.gshadow.pop("claudlobby"), c.groups["claudlobby"].update(passwd="$6$s$h")))),
    "sudo-rule": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="claudlobby ALL=(ALL) NOPASSWD:ALL\n"))),
    "sudo-group-rule": ("team_account_sudo", 1500, _then(_team(), _set(
        "extra", sudoers=UBUNTU_SUDOERS.replace("%admin", "%claudlobby")))),
    "sudo-include-elsewhere": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", local="#include /etc/sudoers.local\n"))),
    "sudo-includedir-elsewhere": ("team_account_sudo", 1500, _then(_team(), _set(
        "extra", sudoers=UBUNTU_SUDOERS.replace("@includedir /etc/sudoers.d", "@includedir /etc/sudoers.d/../local")))),
    "sudo-too-many-files": ("team_account_sudo", 1500, _then(_team(), lambda c: c.sudoers_d.update(
        {f"rule{n:02d}": "# none\n" for n in range(63)}))),
    "sudo-file-oversize": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", big="#" * 65536 + "\n"))),
    # sudo reads no comment here, but a line that names the team refuses whatever follows a #.
    "sudo-rule-commented": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="# claudlobby ALL=(ALL) ALL\n"))),
    "sudo-uid-then-name": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="#1001,claudlobby ALL=(ALL) ALL\n"))),
    "sudo-quoted-continued": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", team='"claud\\\n\tlobby" ALL=(ALL) NOPASSWD: ALL\n'))),
    "inline-hash-source": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files # sss\n"))),
    "sudo-continued-across-files": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", a='"claud\\\n', b='lobby" ALL=(ALL) NOPASSWD: ALL\n'))),
    # sudo ends a line at a NUL, so \ then NUL continues it.
    "sudo-nul-continuation": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", team='"claud\\\0\n\tlobby" ALL=(ALL) ALL\n'))),
    # Include forms sudo reads that a plain "@include <path>" pattern misses.
    "sudo-include-quoted": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team='@include"/etc/sudoers.local"\n'))),
    "sudo-include-hash": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="@include#local\n"))),
    "sudo-include-continued": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", team="@include\\\n/etc/sudoers.local\n"))),
    "sudo-include-after-bangs": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", team="!!@include /etc/sudoers.local\n"))),
    "sudo-quoted-continued-crlf": ("team_account_sudo", 1500, _then(_team(), _set(
        "sudoers_d", team='"claud\\\r\nlobby" ALL=(ALL) NOPASSWD: ALL\r\n'))),
    "sudo-alias-after-uid": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team=(
        "User_Alias BOTS = #1001, claudlobby\nBOTS ALL=(ALL) NOPASSWD: ALL\n")))),
    "sudo-escaped": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="claud\\lobby ALL=(ALL) ALL\n"))),
    "sudo-hex-escaped": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="\\x63laudlobby ALL=(ALL) ALL\n"))),
    "sudo-other-case": ("team_account_sudo", 1500, _then(_team(), _set("sudoers_d", team="ClaudLobby ALL=(ALL) ALL\n"))),
    "shadow-ldap": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\nshadow: ldap files\n"))),
    "gshadow-sss": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\ngshadow: files sss\n"))),
    "initgroups-ldap": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\ninitgroups: ldap\n"))),
    "sudoers-sss": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\nsudoers: files sss\n"))),
    # sudo reads its own nsswitch line in any case; glibc reads names exactly,
    # so FILES is a module of that name and Passwd: is no passwd line at all.
    "files-upper-case": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: FILES\ngroup: files\n"))),
    "passwd-name-upper-case": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="Passwd: files\ngroup: files\n"))),
    "sudoers-sss-mixed-case": ("team_directory_service", 1500, _then(_team(), _set(
        "extra", nsswitch="passwd: files\ngroup: files\nSudoers: files sss\n"))),
}


@pytest.mark.parametrize("name", sorted(POLICY_REFUSALS))
def test_each_team_account_mismatch_has_its_own_code(computer, name):
    code, uid, change = POLICY_REFUSALS[name]
    change(computer)
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.inspect(uid=uid)
    assert error.value.code == code
    assert computer.effects == [] and computer.module.team_state() == "unexpected"


DRIFT = {
    "process": lambda c: c.process(5555, uid=1002),
    "group-made": lambda c: c.groups.update(claudlobby={"gid": 900, "mem": []}),
    "uid-taken": lambda c: c.users.update(late={"pw_uid": 1002, "pw_gid": 1001, "pw_dir": "/home/alice"}),
    "port-taken": lambda c: setattr(c.daemon, "serve", {"TCP": {"443": {"HTTPS": True}}}),
    "account-made": lambda c: c.add_team(1002),
    "directory-service": lambda c: c.extra.update(nsswitch="passwd: files sss\ngroup: files\n"),
}


@pytest.mark.parametrize("name", sorted(DRIFT))
def test_drift_between_inspect_and_apply_is_proposal_changed_before_dispatch(computer, name):
    record = computer.inspect()
    DRIFT[name](computer)
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.apply(record)
    assert error.value.code == "proposal_changed"
    assert computer.module.load(RID)["state"] == "planned" and computer.effects == []


def test_a_present_account_that_changes_before_apply_is_proposal_changed(computer):
    computer.add_team(1500)
    record = computer.inspect(uid=1500)
    computer.shadow["claudlobby"] = "claudlobby:$6$s$h:20000:0::7:::"
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.apply(record)
    assert error.value.code == "proposal_changed" and computer.effects == []


def test_an_account_someone_else_makes_with_another_uid_refuses_apply_without_dispatch(computer):
    # Not a team refusal, so it keeps its own code; whatever that code is,
    # nothing is dispatched and useradd never runs.
    record = computer.inspect()
    computer.add_team(1500)
    with pytest.raises(computer.module.Refusal) as error:
        computer.apply(record)
    assert error.value.code == "account_changed"
    kept = computer.module.load(RID)
    assert kept["state"] == "planned" and "dispatch" not in kept and computer.effects == []


def test_other_accounts_keep_their_own_apply_refusals(computer):
    record = computer.inspect(kind="ingress", uid=1001, account="fixture")
    computer.daemon.serve = {"TCP": {"443": {"TCPForward": "localhost:22"}}}
    with pytest.raises(computer.module.Refusal) as error:
        computer.apply(record)
    assert error.value.code == "occupied_443"


def test_the_exact_useradd_runs_once_before_apt_and_lingering(computer):
    final = computer.run()
    done = computer.done()
    assert done[0] == USERADD
    assert [argv[0] for argv in done] == ["/usr/sbin/useradd", "/usr/bin/apt-get", "/usr/bin/loginctl"]
    assert done[1][-1] == "jq=1.7.1-3build1" and done[2] == ["/usr/bin/loginctl", "enable-linger", "claudlobby"]
    assert final["state"] == "completed" and final["native_returncode"] == 0 and set(final) <= RECORD_KEYS
    # The record says what was approved; status reads the account as made.
    again = computer.apply(final)
    assert again["observation"]["team_account"] == "conforming" and again["observation"]["state"] == "completed"
    assert computer.done() == done


@pytest.mark.parametrize("failure,code,returncode", [("exit", "useradd_failed", 9), ("policy", "team_account_shell", 0)])
def test_a_useradd_or_policy_failure_is_failed_partial_without_apt_or_lingering(computer, failure, code, returncode):
    if failure == "exit":
        computer.useradd_rc = 9
    else:
        computer.made_shell = "/bin/sh"  # an operator default useradd honoured
    final = computer.run()
    assert (final["state"], final["code"], final["native_returncode"]) == ("failed_partial", code, returncode)
    assert computer.done() == [USERADD] and set(final) <= RECORD_KEYS


@pytest.mark.parametrize("name,code", [("process", "team_uid_unavailable"), ("account-made", "proposal_changed"),
                                       ("port-taken", "occupied_443")])
def test_the_worker_rechecks_the_account_before_useradd(computer, name, code):
    record = computer.inspect()
    assert computer.apply(record)["submission"] == "exec_acknowledged"
    DRIFT[name](computer)
    computer.write()
    final = computer.work()
    assert (final["state"], final["code"]) == ("failed_partial", code) and computer.done() == []


def test_a_retry_adopts_the_account_now_present(computer):
    computer.apt_rc = 100
    first = computer.run()
    assert (first["state"], first["code"]) == ("failed_partial", "package_effect_failed")
    computer.apt_rc = 0
    record = computer.inspect(request_id=LATER)
    assert record["proposal"]["login"]["state"] == "present"
    assert computer.apply(record)["submission"] == "exec_acknowledged"
    assert computer.work(LATER)["state"] == "completed"
    assert [argv[0] for argv in computer.done()].count("/usr/sbin/useradd") == 1


def test_package_lists_refresh_before_the_team_account_exists(computer):
    record = computer.inspect(kind="index-refresh")
    assert computer.apply(record)["submission"] == "exec_acknowledged"
    assert computer.work()["state"] == "completed"
    assert computer.done() == [computer.module.apt_base() + ["update"]]


def test_the_team_route_needs_a_conforming_account(computer):
    computer.add_team(1500)
    proposal = computer.inspect(kind="ingress", uid=1500)["proposal"]
    assert "login" not in proposal and proposal["after"]["Web"][DNS + ":443"]["Handlers"]["/"]["Proxy"] == (
        "unix:/run/claudlobby-owner-1500.sock")
    computer.users["claudlobby"]["pw_shell"] = "/bin/sh"
    computer.write()
    with pytest.raises(computer.module.Refusal) as error:
        computer.inspect(kind="ingress", uid=1500, request_id=LATER)
    assert error.value.code == "team_account_shell"


def test_a_new_record_removes_only_expired_planned_receipts(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    monkeypatch.setattr(module, "unit_state", lambda name: {"LoadState": "loaded", "ActiveState": "inactive", "MainPID": "0"})
    ids = {name: f"{n}{n}{n}{n}{n}{n}{n}{n}-{n}{n}{n}{n}-4{n}{n}{n}-8{n}{n}{n}-{n * 12}" for n, name in
           zip("23456", ("expired", "fresh", "completed", "failed", "conflict"))}
    for name, request_id in ids.items():
        record = module.execute("inspect", {**value, "request_id": request_id}, source, None)
        if name != "fresh":
            record["expires_at"] = 1
        if name in ("completed", "failed", "conflict"):
            record.update(state={"failed": "failed_partial"}.get(name, name), dispatch={"boot_id": module.boot_id()})
        module.save(record)
    module.execute("inspect", value, source, None)
    kept = {path.name for path in module.STORE.glob("*.json")}
    assert kept == {ids[name] + ".json" for name in ("fresh", "completed", "failed", "conflict")} | {value["request_id"] + ".json"}
    assert (module.STORE / "transition.lock").exists() and module.artifact_path(value["artifact_sha256"]).exists()


def test_a_cleared_id_answers_absent_and_an_old_approval_cannot_dispatch_a_new_plan(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no effect from an old approval"))
    old = module.execute("inspect", value, source, None)
    old["expires_at"] = 1
    module.save(old)
    module.execute("inspect", {**value, "request_id": LATER}, source, None)  # clears the expired one
    status = {key: item for key, item in value.items() if key != "kind"}
    for verb, request in (("apply", approval(value, old)), ("status", status)):
        with pytest.raises(module.Refusal) as error:
            module.execute(verb, request, source, None)
        assert error.value.code == "original_receipt_absent"
    # The id may be inspected again; the old digest binds only the same bytes.
    plan["binding"]["dns"] = "moved.example.ts.net"
    fresh = module.execute("inspect", value, source, None)
    assert fresh["state"] == "planned" and fresh["digest"] != old["digest"]
    with pytest.raises(module.Refusal) as error:
        module.execute("apply", approval(value, old), source, None)
    assert error.value.code == "proposal_conflict"
    assert module.load(value["request_id"])["state"] == "planned"


def test_receipt_hygiene_never_follows_a_link(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    expired = module.execute("inspect", {**value, "request_id": "77777777-7777-4777-8777-777777777777"}, source, None)
    expired["expires_at"] = 1
    module.save(expired)
    outside = tmp_path / "outside.json"
    (module.STORE / "77777777-7777-4777-8777-777777777777.json").rename(outside)
    link = module.STORE / "77777777-7777-4777-8777-777777777777.json"
    link.symlink_to(outside)
    monkeypatch.setattr(module, "no_pending", lambda api=None: None)  # reach the hygiene pass itself
    with pytest.raises((module.Refusal, OSError)):
        module.execute("inspect", value, source, None)
    assert link.is_symlink() and outside.exists() and not module.receipt_path(value["request_id"]).exists()


def test_the_leaf_and_its_root_command_stay_within_their_bounds():
    import base64
    leaf = SCRIPT.read_bytes()
    entry = (ROOT / "claudlobby/preinstall/linux-system-entry-v1.sh").read_text()
    assert len(leaf) <= 77824
    # The website's carrier sends one command, a single argument to the
    # login shell: sh -c '<entry>' linux-system <verb> <base64 leaf>.
    for verb in ("inspect", "apply", "status"):
        command = ("sh -c '" + entry.replace("'", "'\\''") + "' linux-system " + verb + " "
                   + base64.b64encode(leaf).decode("ascii"))
        assert len(command.encode()) < 131072


def test_release_artifact_contains_the_exact_reviewed_python_sources():
    import ast
    import base64
    import bz2

    from claudlobby.preinstall.pack_linux_system import SOURCES, render_leaf

    leaf = SCRIPT.read_bytes()
    assert leaf == render_leaf()
    loader = leaf.decode("ascii").split("import bz2\n", 1)[1].split("for name, code", 1)[0]
    (assignment,) = ast.parse(loader).body
    payloads = ast.literal_eval(assignment.value)
    assert tuple(name for name, _ in payloads) == SOURCES
    for name, encoded in payloads:
        assert bz2.decompress(base64.b64decode(encoded, validate=True)) == (SOURCE.parent / name).read_bytes()


def test_sealed_leaf_executes_in_isolation_from_the_source_tree(tmp_path):
    artifact = tmp_path / "bundle.sh"
    artifact.write_bytes(SCRIPT.read_bytes())
    result = subprocess.run(["/bin/sh", str(artifact), "inspect"], input=b"{}\n",
                            env=constructed_env(), capture_output=True, timeout=5)
    assert result.returncode == 4
    assert json.loads(result.stdout)["code"] in {"root_required", "invalid_request"}


def test_trial_connector_uses_normal_approval_worker_and_never_replays(tmp_path, monkeypatch):
    module = payload()
    inspect_plan = module.inspect_plan
    source, value, _ = root_fixture(module, tmp_path, monkeypatch, "workspace-connector-start")
    monkeypatch.setattr(module, "inspect_plan", inspect_plan)
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(module, "UNIT_DIR", units)
    monkeypatch.setattr(module, "CONNECTOR_STATE", tmp_path / "native-state")
    monkeypatch.setattr(module, "_publish_unit", lambda source, target: Path(source).rename(target))
    invocation = "1" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    effects = []
    active = set()

    def native(argv, effect=False):
        if argv[0] == "/usr/bin/systemd-run":
            assert module.load(value["request_id"])["state"] == "dispatched"
            assert argv[-2:] == ["_worker", value["request_id"]]
            effects.append(("dispatch",))
            return ""
        assert argv[0] == module.SYSTEMCTL
        if argv[1] == "show":
            assert not effect
            unit = argv[2]
            if unit == module.unit_name(value["request_id"]):
                return f"InvocationID={invocation}\nMainPID={os.getpid()}\n"
            path = units / unit
            fragment = str(path) if path.exists() else ""
            state = "active" if unit in active else "inactive"
            return (f"FragmentPath={fragment}\nDropInPaths=\nActiveState={state}\n"
                    f"LoadState={'loaded' if fragment else 'not-found'}\n")
        assert effect
        effects.append(tuple(argv[1:]))
        if argv[1] == "enable":
            active.add(argv[-1])
        return 0

    monkeypatch.setattr(module, "native", native)
    record = module.execute("inspect", value, source, None)
    assert record["state"] == "planned" and effects == []
    assert record["proposal"]["units"] == {module.CONNECTOR + ".service": False, module.ENTRY + ".service": False}
    answer = approval(value, record)
    with pytest.raises(module.Refusal, match="request_identity_conflict"):
        module.execute("apply", {**answer, "selection": {**answer["selection"], "gid": 1002}}, source, None)
    assert effects == []
    assert module.execute("apply", answer, source, None)["state"] == "dispatched"
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    status = module.execute("status", {k: v for k, v in value.items() if k != "kind"}, source, None)
    assert status["record"]["state"] == "completed"
    assert status["observation"]["trial_units"] == {module.CONNECTOR + ".service": True,
                                                  module.ENTRY + ".service": False}
    assert module.execute("apply", answer, source, None)["record"]["state"] == "completed"
    assert effects == [("dispatch",), ("daemon-reload",), ("enable", "--now", module.CONNECTOR + ".service")]


def test_trial_entry_config_rejects_wrong_origin_and_links(tmp_path, monkeypatch):
    import hashlib

    module = payload()
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    home = tmp_path / "home"
    path = home / module.CONFIG_RELATIVE
    path.parent.mkdir(parents=True)
    selected = {**selection(), "home": str(home), "uid": os.geteuid()}
    dns = "fixture.example.ts.net"
    value = {key: "fixture" for key in ("issuer", "subject", "workspace_id", "reference_id", "revision",
                                       "operational_origin", "host_uid", "binding_generation")}
    value.update(private_origin=f"https://{dns}", entry_origin=f"https://{dns}:8443",
                 operational_origin="https://plane.fixture.example", connector_socket=f"/run/{module.CONNECTOR}/tailscaled.sock")
    raw = module.canonical(value)
    path.write_bytes(raw)
    path.chmod(0o600)
    assert module.trial_config(selected, dns) == (hashlib.sha256(raw).hexdigest(), value["operational_origin"], False)
    attachment = {k: v for k, v in value.items() if k not in {
        "reference_id", "revision", "private_origin", "host_uid", "binding_generation"}}
    attachment.update(attachment_id="fixture", attachment_generation="fixture", previous_attachment_generation="fixture")
    carrier_raw = module.canonical(attachment)
    path.write_bytes(carrier_raw)
    assert module.trial_config(selected, dns) == (hashlib.sha256(carrier_raw).hexdigest(), value["operational_origin"], True)
    path.write_bytes(module.canonical({**attachment, "reference_id": "unexpected"}))
    with pytest.raises(module.Refusal, match="trial_config_refused"):
        module.trial_config(selected, dns)
    path.write_bytes(raw)
    with pytest.raises(module.Refusal, match="trial_config_refused"):
        module.trial_config(selected, "other.example.ts.net")
    external = tmp_path / "external"
    path.rename(external)
    path.symlink_to(external)
    with pytest.raises(OSError):
        module.trial_config(selected, dns)


def test_trial_remove_refuses_active_ingress_without_writing():
    module = payload()
    def api(method, endpoint):
        assert (method, endpoint) == ("GET", "serve-config")
        return 200, "etag", {"TCP": {"443": {"HTTPS": True}, "8443": {"HTTPS": True}}}
    with pytest.raises(module.Refusal, match="trial_publication_active"):
        module.require_trial_unpublished(api)


@pytest.mark.parametrize("attachment", [False, True])
def test_entry_worker_requires_same_responding_process_before_completion(monkeypatch, attachment):
    import struct
    from types import SimpleNamespace

    module = payload()
    chosen = selection()
    approved = {"config_sha256": "a" * 64, "binding": {"dns": "fixture.example.ts.net"}}
    origin = "https://plane.fixture.example"
    observed = {"ActiveState": "active", "MainPID": "42", "InvocationID": "a" * 32}
    monkeypatch.setattr(module, "trial_config", lambda *args: (approved["config_sha256"], origin, attachment))
    monkeypatch.setattr(module, "unit_state", lambda name, timeout: dict(observed))
    response = SimpleNamespace(status=403 if attachment else 204,
        getheader=lambda key: {"Access-Control-Allow-Origin": origin, "Cache-Control": "private, no-store"}.get(key),
        read=lambda limit: b'{"state":"denied"}')
    received = []
    peer = [42, chosen["uid"], chosen["gid"]]
    sock = SimpleNamespace(settimeout=lambda _: None, connect=lambda path: received.append(path),
                           getsockopt=lambda *args: struct.pack("3i", *peer))
    fake = SimpleNamespace(request=lambda *args, **kwargs: received.append((args, kwargs)),
                           getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(module, "socket", SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, SOL_SOCKET=1, SO_PEERCRED=1,
                                                         socket=lambda *args: sock))
    monkeypatch.setattr(module, "http", SimpleNamespace(client=SimpleNamespace(
        HTTPConnection=lambda *args, **kwargs: fake, HTTPException=Exception)))
    assert module.trial_entry_responds(chosen, approved) is True
    if attachment:
        assert received[1][0] == ("POST", "/api/workspace-entry/enrollment")
    else:
        assert received[1][0] == ("OPTIONS", "/api/owner/connected/challenge")
        assert received[1][1]["headers"]["Origin"] == origin
    peer[0] = 77
    assert module.trial_entry_responds(chosen, approved) is False
    peer[0] = 42
    response.status = 204 if attachment else 403
    assert module.trial_entry_responds(chosen, approved) is False
    monkeypatch.setattr(module, "trial_entry_responds", lambda *_: False)
    clock = iter((0, 5))
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(module.Refusal, match="trial_entry_not_ready"):
        module.wait_trial_entry(chosen, approved)


@pytest.mark.parametrize(("kind", "responds", "expected_calls"), [
    ("workspace-entry-start", True, ["entry", "wait"]),
    ("workspace-entry-start", False, ["entry", "wait"]),
    ("workspace-entry-publish", True, ["workspace-entry-publish"]),
    ("workspace-entry-unpublish", True, ["workspace-entry-unpublish"]),
])
def test_private_worker_probes_only_entry_start(tmp_path, monkeypatch, kind, responds, expected_calls):
    module = payload()
    source, value, plan = root_fixture(module, tmp_path, monkeypatch, kind)
    record = module.execute("inspect", value, source, None)
    record.update(state="dispatched", dispatch={"boot_id": module.boot_id()})
    module.save(record)
    request_id = value["request_id"]
    invocation = "1" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    monkeypatch.setattr(module, "unit_state", lambda _: {"InvocationID": invocation, "MainPID": str(os.getpid())})
    monkeypatch.setattr(module, "inspect_trial", lambda *args: plan)
    calls = []

    def apply(selection, phase, **_):
        assert module.load(request_id)["state"] == "running"
        calls.append(phase)

    def wait(selection, proposal):
        assert module.load(request_id)["state"] == "running" and proposal == plan
        calls.append("wait")
        if not responds:
            raise module.Refusal("trial_entry_not_ready")

    def publish(current, api):
        assert module.load(request_id)["state"] == "running"
        calls.append(current["proposal"]["kind"])

    monkeypatch.setattr(module, "apply_units", apply)
    monkeypatch.setattr(module, "wait_trial_entry", wait)
    monkeypatch.setattr(module, "publication_worker", publish)
    module.private_worker(request_id, module.artifact_path(value["artifact_sha256"]), None)
    result = module.load(request_id)
    assert calls == expected_calls
    if responds:
        assert result["state"] == "completed" and result["native_returncode"] == 0
    else:
        assert result["state"] == "failed_partial" and result["code"] == "trial_entry_not_ready"


@pytest.mark.parametrize("kind", ["workspace-connector-start", "workspace-entry-start", "workspace-trial-remove"])
def test_worker_rechecks_team_policy_before_trial_start(tmp_path, monkeypatch, kind):
    module = payload()
    source, value, plan = root_fixture(module, tmp_path, monkeypatch, kind)
    selected = {**selection(), "account": module.TEAM, "home": module.TEAM_HOME}
    value["selection"]["account"] = module.TEAM
    plan["binding"]["selection"] = selected
    monkeypatch.setattr(module, "derive_selection", lambda *_: selected)
    monkeypatch.setattr(module, "native", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(module, "unit_state", lambda _: {"InvocationID": "1" * 32, "MainPID": str(os.getpid())})
    monkeypatch.setenv("INVOCATION_ID", "1" * 32)
    monkeypatch.setattr(module, "private_record", lambda rid, _: module.load(rid))
    inspected = module.execute("inspect", value, source, None)
    assert module.execute("apply", approval(value, inspected), source, None)["state"] == "dispatched"
    events = []
    def changed_policy():
        events.append("policy")
        raise module.Refusal("team_account_group")
    monkeypatch.setattr(module, "team_policy", changed_policy)
    monkeypatch.setattr(module, "inspect_trial", lambda *_: plan)
    monkeypatch.setattr(module, "apply_units", lambda *_args, **_kwargs: events.append("units"))
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    receipt = module.load(value["request_id"])
    if kind == "workspace-trial-remove":
        assert receipt["state"] == "completed" and events == ["units"]
    else:
        assert receipt["state"] == "failed_partial" and receipt["code"] == "team_account_group"
        assert events == ["policy"]


# The owner relay: two root-owned system units per account uid. Serve targets
# the root-owned relay socket; the relay reaches the account listener as that account.

def relay_texts(module, uid=1001, account="fixture", home="/home/user"):
    return {name: text.encode() for name, text in module.relay_units(uid, account, home).items()}


def test_relay_units_are_one_exact_text():
    module = payload()
    units = module.relay_units(1001, "fixture", "/home/user")
    assert module.RELAY_PROXY == "/usr/lib/systemd/systemd-socket-proxyd"
    assert list(units) == ["claudlobby-owner-relay-1001.socket", "claudlobby-owner-relay-1001.service"]
    assert units["claudlobby-owner-relay-1001.socket"] == (
        "[Socket]\nListenStream=/run/claudlobby-owner-1001.sock\nSocketUser=root\nSocketGroup=root\n"
        "SocketMode=0600\nDirectoryMode=0755\nAccept=no\nRemoveOnStop=yes\n\n[Install]\nWantedBy=sockets.target\n")
    service = units["claudlobby-owner-relay-1001.service"]
    assert service == (
        "[Unit]\nRequires=claudlobby-owner-relay-1001.socket\nAfter=claudlobby-owner-relay-1001.socket\n\n"
        "[Service]\nUser=fixture\nExecStart=/usr/lib/systemd/systemd-socket-proxyd "
        "/home/user/.local/share/claudlobby-browser/data/state/owner/owner.sock\nNoNewPrivileges=yes\n"
        "RestrictAddressFamilies=AF_UNIX\nPrivateNetwork=yes\nCapabilityBoundingSet=\n")
    assert "Group=" not in service.replace("SocketGroup=", "") and "ProtectHome" not in service


@pytest.mark.parametrize("account, home", [("fixture", "/home/user name"), ("fixture", "/home/%h"), ("fixture", "/home/user$x"),
    ("fixture", "/home/user\n[Service]"), ("fix%ture", "/home/user"), ("fix ture", "/home/user"),
    ("fixture", "relative/home"), ("fixture", ""), ("", "/home/user"), ("fixture", '/home/"q"')])
def test_relay_units_refuse_paths_that_systemd_would_expand_or_split(account, home):
    module = payload()
    with pytest.raises(module.Refusal) as error:
        module.relay_units(1001, account, home)
    assert error.value.code == "relay_path_unsupported"


@pytest.fixture
def relay_root(tmp_path, monkeypatch):
    """The real relay checks over a directory the test account owns."""
    module = payload()
    etc = tmp_path / "etc"; etc.mkdir(mode=0o755)
    monkeypatch.setattr(module, "RELAY_DIR", etc)
    monkeypatch.setattr(module, "OWNER", os.geteuid())
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    proxy = tmp_path / "proxyd"; proxy.write_bytes(b"#!/bin/sh\n"); proxy.chmod(0o755)
    monkeypatch.setattr(module, "RELAY_PROXY", str(proxy))
    module.etc = etc
    return module


def put(module, **changes):
    for name, raw in {**relay_texts(module), **changes}.items():
        if raw is None:
            continue
        path = module.etc / name; path.write_bytes(raw); path.chmod(0o644)


def test_relay_state_install_present_and_custom(relay_root):
    module = relay_root
    plan = module.relay_plan(selection())
    assert plan["state"] == "install" and set(plan["units"]) == set(relay_texts(module))
    import hashlib
    assert plan["units"] == {name: hashlib.sha256(raw).hexdigest() for name, raw in relay_texts(module).items()}
    put(module)
    assert module.relay_plan(selection())["state"] == "present"


@pytest.mark.parametrize("case", ["other_bytes", "mode", "symlink", "hardlink", "one_ours_one_foreign"])
def test_relay_state_refuses_anything_else_as_custom(relay_root, case):
    module = relay_root
    texts = relay_texts(module)
    first, second = list(texts)
    if case == "one_ours_one_foreign":
        put(module, **{second: b"[Service]\nExecStart=/bin/true\n"})
    elif case == "other_bytes":
        put(module, **{second: texts[second] + b"X-Extra=1\n"})
    else:
        put(module)
        path = module.etc / second
        if case == "mode":
            path.chmod(0o664)
        elif case == "symlink":
            other = module.etc / "elsewhere"; path.rename(other); path.symlink_to(other)
        else:
            os.link(path, module.etc / "second-name")
    with pytest.raises(module.Refusal) as error:
        module.relay_plan(selection())
    assert error.value.code == "relay_custom"


def test_relay_proxy_must_be_a_root_owned_executable(relay_root, tmp_path, monkeypatch):
    module = relay_root
    module.relay_proxy()
    (tmp_path / "proxyd").chmod(0o644)
    with pytest.raises(module.Refusal) as error:
        module.relay_plan(selection())
    assert error.value.code == "relay_proxy_missing"
    monkeypatch.setattr(module, "RELAY_PROXY", str(tmp_path / "absent"))
    with pytest.raises(module.Refusal) as error:
        module.relay_plan(selection())
    assert error.value.code == "relay_proxy_missing"


def sock_node(mode=0o600, uid=0, gid=0, kind=None):
    import stat
    from types import SimpleNamespace
    return SimpleNamespace(st_mode=(kind or stat.S_IFSOCK) | mode, st_uid=uid, st_gid=gid, st_nlink=1)


RELAY_FAULTS = {
    # What systemctl show would report for a unit the manager loaded otherwise.
    "reload_pending": (".service", "NeedDaemonReload", "yes"),
    "wrong_user": (".service", "User", "root"),
    "dynamic_user": (".service", "DynamicUser", "yes"),
    "service_group": (".service", "Group", "adm"),
    "network": (".service", "PrivateNetwork", "no"),
    "families": (".service", "RestrictAddressFamilies", "AF_UNIX AF_INET"),
    "capabilities": (".service", "CapabilityBoundingSet", "cap_net_admin"),
    "privileges": (".service", "NoNewPrivileges", "no"),
    "target": (".service", "ExecStart", "{ path=/usr/lib/systemd/systemd-socket-proxyd ; argv[]=/usr/lib/systemd/"
               "systemd-socket-proxyd /run/elsewhere.sock ; ignore_errors=no ; start_time=[n/a] }"),
    "extra_argument": (".service", "ExecStart", "{ path=/usr/lib/systemd/systemd-socket-proxyd ; argv[]=/usr/lib/systemd/"
               "systemd-socket-proxyd /home/user/.local/share/claudlobby-browser/data/state/owner/owner.sock "
               "--exit-idle-time=1 ; ignore_errors=no ; start_time=[n/a] }"),
    "listen": (".socket", "Listen", "/run/elsewhere.sock (Stream)"),
    "socket_mode": (".socket", "SocketMode", "0666"),
    "socket_user": (".socket", "SocketUser", "fixture"),
    "socket_group": (".socket", "SocketGroup", "fixture"),
    "directory_mode": (".socket", "DirectoryMode", "0777"),
    "accept": (".socket", "Accept", "yes"),
    "kept_on_stop": (".socket", "RemoveOnStop", "no"),
    "socket_reload_pending": (".socket", "NeedDaemonReload", "yes"),
}


def relay_units_fake(module, active, faults=(), loaded=None, manager=None):
    """systemctl show for the two relay units: conforming unless a fault names otherwise.

    ``loaded`` (a set) lists the units the manager has read; a unit outside it
    reports what systemd shows before a reload: not found. ``manager`` (a dict)
    holds "outdated": systemd 255 reports NeedDaemonReload=yes for every unit
    after an enable that changed a link, until the next daemon-reload, and
    "unit_file_state": the state the manager read at its last load."""
    def show(name, properties=()):
        expected = module.relay_expected(1001, "fixture", "/home/user")[name]
        assert set(properties) == set(expected)
        unit = {"LoadState": "loaded", "FragmentPath": str(module.RELAY_DIR / name), "DropInPaths": "",
                "UnitFileState": (manager or {}).get("unit_file_state", "enabled"),
                "ActiveState": active.get(name, "inactive"),
                "NeedDaemonReload": "yes" if (manager or {}).get("outdated") else "no",
                **expected}
        if "ExecStart" in unit:  # systemctl show's form of one command
            unit["ExecStart"] += " ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
        if loaded is not None and name not in loaded:
            unit.update(LoadState="not-found", FragmentPath="", UnitFileState="")
        for fault in faults:
            if fault in RELAY_FAULTS and name.endswith(RELAY_FAULTS[fault][0]):
                unit[RELAY_FAULTS[fault][1]] = RELAY_FAULTS[fault][2]
        if name.endswith(".socket") and "disabled" in faults:
            unit["UnitFileState"] = "disabled"
        if name.endswith(".socket") and "socket_fragment" in faults:
            unit["FragmentPath"] = "/usr/lib/systemd/system/" + name
        if name.endswith(".service") and "drop_in" in faults:
            unit["DropInPaths"] = "/etc/systemd/system/" + name + ".d/override.conf"
        if name.endswith(".service") and "fragment" in faults:
            unit["FragmentPath"] = "/usr/lib/systemd/system/" + name
        return unit
    return show


def fake_manager(module, monkeypatch, active, faults=(), loaded=None, manager=None):
    """The manager's systemctl show answers for the relay."""
    monkeypatch.setattr(module, "relay_unit", relay_units_fake(module, active, faults, loaded, manager))


def test_the_worker_writes_reloads_enables_and_proves_the_relay(relay_root, monkeypatch):
    module = relay_root
    nodes, active = {}, {}
    owner = os.geteuid()
    monkeypatch.setattr(module, "lstat", lambda path: nodes.get(str(path)))
    fake_manager(module, monkeypatch, active)
    ran = []

    def native(argv, effect=False):
        assert effect
        # The files are on disk before the manager is told to read them.
        ran.append((argv, sorted(p.name for p in module.etc.iterdir())))
        if argv[1] == "start":
            nodes["/run/claudlobby-owner-1001.sock"] = sock_node(uid=owner, gid=0)
            active["claudlobby-owner-relay-1001.socket"] = "active"
        return 0
    monkeypatch.setattr(module, "native", native)
    module.relay_activate(selection(), "install")
    names = sorted(relay_texts(module))
    assert [argv for argv, _ in ran] == [["/usr/bin/systemctl", "daemon-reload"],
        ["/usr/bin/systemctl", "enable", "--no-reload", "claudlobby-owner-relay-1001.socket"],
        ["/usr/bin/systemctl", "daemon-reload"],
        ["/usr/bin/systemctl", "start", "claudlobby-owner-relay-1001.socket"]]
    assert all(files == names for _, files in ran)
    for name, raw in relay_texts(module).items():
        info = os.lstat(module.etc / name)
        assert (module.etc / name).read_bytes() == raw and info.st_mode & 0o7777 == 0o644 and info.st_nlink == 1
    assert sorted(p.name for p in module.etc.iterdir()) == names  # no temporary left behind
    # Present and running: nothing written, nothing run.
    ran.clear()
    module.relay_activate(selection(), "present")
    assert ran == []


@pytest.mark.parametrize("fault", ["mode", "owner", "group", "not_a_socket", "inactive", "no_socket",
                                   "disabled", "drop_in", "fragment", "socket_fragment", *RELAY_FAULTS])
def test_the_worker_refuses_a_relay_it_cannot_prove(relay_root, monkeypatch, fault):
    import stat
    module = relay_root
    owner = os.geteuid()
    bad = {"mode": sock_node(0o666, owner), "owner": sock_node(0o600, owner + 1), "group": sock_node(0o600, owner, 5),
           "not_a_socket": sock_node(0o600, owner, kind=stat.S_IFREG)}
    nodes, active = {}, {}
    monkeypatch.setattr(module, "lstat", lambda path: nodes.get(str(path)))
    fake_manager(module, monkeypatch, active, (fault,))

    def native(argv, effect=False):
        if argv[1] == "start":
            if fault != "no_socket":
                nodes["/run/claudlobby-owner-1001.sock"] = bad.get(fault, sock_node(uid=owner))
            if fault != "inactive":
                active["claudlobby-owner-relay-1001.socket"] = "active"
        return 0
    monkeypatch.setattr(module, "native", native)
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "install")
    # Loaded otherwise: refused before the socket is enabled. Not running as proved: refused after.
    loaded_otherwise = fault in ("drop_in", "fragment", "socket_fragment") or fault in RELAY_FAULTS
    assert error.value.code == ("relay_custom" if loaded_otherwise else "relay_postcondition_unproved")


def test_the_worker_refuses_a_target_that_appeared_meanwhile(relay_root, monkeypatch):
    module = relay_root
    first = list(relay_texts(module))[0]  # the file being written when the other one appears
    real = module.tempfile.mkstemp

    def appears(*args, **kwargs):
        (module.etc / first).write_bytes(b"other\n")
        return real(*args, **kwargs)
    monkeypatch.setattr(module.tempfile, "mkstemp", appears)
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no effect after a refused write"))
    with pytest.raises(module.Refusal) as error:
        module.relay_install(1001, "fixture", "/home/user")
    assert error.value.code in ("relay_custom",)
    assert (module.etc / first).read_bytes() == b"other\n"


def test_a_failed_reload_or_enable_is_a_refusal_and_the_proposal_is_rechecked(relay_root, monkeypatch):
    module = relay_root
    monkeypatch.setattr(module, "native", lambda argv, effect=False: 1)
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "install")
    assert error.value.code == "relay_failed"
    put(module)  # now present, but the approved state was install
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "install")
    assert error.value.code == "relay_custom"


def test_ingress_targets_the_relay_replaces_the_old_route_and_refuses_a_foreign_one():
    module = payload()
    dns, home = "fixture.example.ts.net", "/home/user"
    relay = {"Handlers": {"/": {"Proxy": "unix:/run/claudlobby-owner-1001.sock"}}}
    old = {"Handlers": {"/": {"Proxy": "unix:/home/user/.local/share/claudlobby-browser/data/state/owner/owner.sock"}}}
    exact = {"TCP": {"443": {"HTTPS": True}}, "Web": {dns + ":443": relay}}
    assert module.ingress_after(None, dns, home, 1001) == exact
    assert module.ingress_after(exact, dns, home, 1001) == exact
    assert module.ingress_after({"TCP": exact["TCP"], "Web": {dns + ":443": old}}, dns, home, 1001) == exact
    for foreign in ({"Handlers": {"/": {"Proxy": "unix:/home/example/.local/share/claudlobby-browser/data/state/owner/owner.sock"}}},
                    {"Handlers": {"/": {"Proxy": "unix:/run/claudlobby-owner-1002.sock"}}},
                    {"Handlers": {"/": {"Text": "other"}}}):
        with pytest.raises(module.Refusal) as error:
            module.ingress_after({"Web": {dns + ":443": foreign}}, dns, home, 1001)
        assert error.value.code == "occupied_443"
    # The old route of another host is not this one's either.
    with pytest.raises(module.Refusal):
        module.ingress_after({"Web": {dns + ":443": old}}, dns, "/home/alice", 1001)


@pytest.mark.parametrize("fault", ["absent", "custom", "partial", "inactive", "wrong_mode", "wrong_owner", "disabled",
                                   "drop_in", "reload_pending", "wrong_user", "target"])
def test_ingress_inspect_refuses_without_a_conforming_relay(relay_root, monkeypatch, fault):
    module = relay_root
    owner = os.geteuid()
    if fault == "partial":
        put(module, **{list(relay_texts(module))[1]: None})
    elif fault != "absent":
        put(module, **({list(relay_texts(module))[0]: b"[Socket]\n"} if fault == "custom" else {}))
    node = {"wrong_mode": sock_node(0o666, owner), "wrong_owner": sock_node(0o600, owner + 1)}.get(fault, sock_node(0o600, owner))
    monkeypatch.setattr(module, "lstat", lambda path: node if str(path).startswith("/run/") else os.lstat(path))
    state = "inactive" if fault == "inactive" else "active"
    fake_manager(module, monkeypatch, {"claudlobby-owner-relay-1001.socket": state}, (fault,))
    with pytest.raises(module.Refusal) as error:
        module.relay_ready(1001, "fixture", "/home/user")
    assert error.value.code in (("relay_custom",) if fault == "custom" else ("relay_unavailable",))
    if fault == "absent":
        assert error.value.code == "relay_unavailable"


def test_a_conforming_relay_is_ready(relay_root, monkeypatch):
    module = relay_root
    put(module)
    owner = os.geteuid()
    real = os.lstat
    monkeypatch.setattr(module, "lstat", lambda path: sock_node(0o600, owner) if str(path).startswith("/run/") else real(path))
    fake_manager(module, monkeypatch, {"claudlobby-owner-relay-1001.socket": "active"})
    module.relay_ready(1001, "fixture", "/home/user")


def test_ingress_inspect_asks_for_the_relay_before_proposing(monkeypatch):
    module = payload(); native_root(module, monkeypatch)
    def unavailable(uid, account, home):
        raise module.Refusal("relay_unavailable")
    monkeypatch.setattr(module, "relay_ready", unavailable)
    derived = module.derive_selection(minimal_selection(), Daemon(STAMP))
    with pytest.raises(module.Refusal) as error:
        module.inspect_plan("ingress", derived, Daemon(STAMP))
    assert error.value.code == "relay_unavailable"


def test_the_system_proposal_carries_the_relay_block_and_its_disclosure(monkeypatch):
    module = payload(); native_root(module, monkeypatch)
    derived = module.derive_selection(minimal_selection(), Daemon(STAMP))
    proposal = module.inspect_plan("system", derived, Daemon(STAMP))
    assert proposal["relay"]["state"] == "install" and len(proposal["relay"]["units"]) == 2
    assert proposal["disclosure"].endswith(" ".join((module.RELAY_DISCLOSURE, module.PAGE_BROWSER_DISCLOSURE, module.SETTLED_DISCLOSURE)))
    assert "systemctl daemon-reload" in module.RELAY_DISCLOSURE
    monkeypatch.setattr(module, "relay_state", lambda uid, account, home: "present")
    assert module.inspect_plan("system", derived, Daemon(STAMP))["relay"]["state"] == "present"
    def custom(uid, account, home):
        raise module.Refusal("relay_custom")
    monkeypatch.setattr(module, "relay_state", custom)
    with pytest.raises(module.Refusal) as error:
        module.inspect_plan("system", derived, Daemon(STAMP))
    assert error.value.code == "relay_custom"


def test_the_worker_runs_the_relay_after_linger_and_a_plan_that_changed_refuses(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    plan["relay"] = {"units": {}, "state": "install"}
    record = module.execute("inspect", value, source, None)
    record["state"] = "dispatched"; record["dispatch"] = {"boot_id": module.boot_id()}; module.save(record)
    invocation = "1" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    monkeypatch.setattr(module, "unit_state", lambda name: {"InvocationID": invocation, "MainPID": str(os.getpid())})
    monkeypatch.setattr(module, "package_plan", lambda: plan["packages"])
    manager = copy.deepcopy(plan["manager"])
    monkeypatch.setattr(module, "manager_plan", lambda selected: copy.deepcopy(manager))
    order = []
    monkeypatch.setattr(module, "relay_activate", lambda selected, planned: order.append(("relay", planned)))
    def native(argv, effect=False):
        order.append(argv[1]); manager["linger"] = True; return 0
    monkeypatch.setattr(module, "native", native)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    assert module.load(value["request_id"])["state"] == "completed"
    assert order == ["enable-linger", ("relay", "install")]


def test_the_installers_serve_predicate_copy_is_the_leafs_own():
    import ast
    leaf = SOURCE.read_text()  # the release artifact test verifies these exact sealed bytes
    host = (ROOT / "claudlobby/preinstall/host-install-v1.sh").read_text()
    copied = host.split("# BEGIN LINUX SYSTEM SERVE PREDICATE\n", 1)[1].split("# END LINUX SYSTEM SERVE PREDICATE", 1)[0]
    original = {node.name: ast.get_source_segment(leaf, node) for node in ast.parse(leaf).body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    for node in ast.parse(copied).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            assert ast.get_source_segment(copied, node) == original[node.name], node.name
    assert "def ingress_after(old, dns, home, uid):" in copied



def test_the_worker_refuses_a_relay_that_changed_since_approval(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch)
    plan["relay"] = {"units": {}, "state": "install"}
    record = module.execute("inspect", value, source, None)
    record["state"] = "dispatched"; record["dispatch"] = {"boot_id": module.boot_id()}; module.save(record)
    plan["relay"] = {"units": {}, "state": "present"}  # what the worker now finds differs from the approval
    invocation = "1" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setattr(module, "private_record", lambda rid, path: module.load(rid))
    monkeypatch.setattr(module, "unit_state", lambda name: {"InvocationID": invocation, "MainPID": str(os.getpid())})
    monkeypatch.setattr(module, "package_plan", lambda: plan["packages"])
    manager = copy.deepcopy(plan["manager"])
    monkeypatch.setattr(module, "manager_plan", lambda selected: copy.deepcopy(manager))
    order = []
    monkeypatch.setattr(module, "relay_activate", lambda selected, planned: order.append(("relay", planned)))
    monkeypatch.setattr(module, "native", lambda argv, effect=False: order.append(argv[1]) or 0)
    module.private_worker(value["request_id"], module.artifact_path(value["artifact_sha256"]), None)
    final = module.load(value["request_id"])
    assert final["state"] == "failed_partial" and final["code"] == "proposal_changed"
    assert order == []


def relay_manager(module, monkeypatch, loaded):
    """A manager that has not loaded the new files until daemon-reload. systemd 255 may load a new file
    on demand instead; the leaf reloads either way, so this is the stricter case."""
    nodes, active, ran = {}, {}, []
    manager = {"outdated": False, "linked": False, "unit_file_state": "disabled"}
    owner = os.geteuid()
    monkeypatch.setattr(module, "lstat", lambda path: nodes.get(str(path)) if str(path).startswith("/run/") else os.lstat(path))
    fake_manager(module, monkeypatch, active, loaded=loaded, manager=manager)

    def native(argv, effect=False):
        assert effect
        ran.append(argv[1])
        if argv[1] == "daemon-reload":
            loaded.update(p.name for p in module.etc.iterdir() if not p.name.startswith("."))
            manager.update(outdated=False, unit_file_state="enabled" if manager["linked"] else "disabled")
        if argv[1] == "enable":
            assert "claudlobby-owner-relay-1001.socket" in loaded, "enabled before the manager read the files"
            assert "--now" not in argv and "--no-reload" in argv, "enable may only link, never reload or start"
            manager.update(outdated=True, linked=True)  # the state read stays "disabled" until a reload
        if argv[1] == "start":
            assert not manager["outdated"], "started before the manager reloaded after enable"
            nodes["/run/claudlobby-owner-1001.sock"] = sock_node(uid=owner, gid=0)
            active["claudlobby-owner-relay-1001.socket"] = "active"
        return 0
    monkeypatch.setattr(module, "native", native)
    return ran


def test_an_install_stopped_after_one_file_recovers_and_writes_only_the_missing_one(relay_root, monkeypatch):
    module = relay_root
    texts = relay_texts(module)
    socket_name, service_name = list(texts)
    real_link = module.os.link

    def stops_after_the_first(source, target):
        if Path(target).name == service_name:
            raise KeyboardInterrupt  # killed between the two files, before any reload
        real_link(source, target)
    monkeypatch.setattr(module.os, "link", stops_after_the_first)
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no reload after an interrupted write"))
    with pytest.raises(KeyboardInterrupt):
        module.relay_activate(selection(), "install")
    assert sorted(p.name for p in module.etc.iterdir()) == [socket_name]
    socket_inode = os.lstat(module.etc / socket_name).st_ino
    # The next System tools proposal reads it as an owned partial install.
    assert module.relay_plan(selection())["state"] == "partial"
    monkeypatch.setattr(module.os, "link", real_link)
    ran = relay_manager(module, monkeypatch, loaded=set())
    module.relay_activate(selection(), "partial")
    assert ran == ["daemon-reload", "enable", "daemon-reload", "start"]
    assert os.lstat(module.etc / socket_name).st_ino == socket_inode  # kept, not rewritten
    assert {p.name: p.read_bytes() for p in module.etc.iterdir()} == texts
    assert module.relay_plan(selection())["state"] == "present"


def test_files_written_but_never_reloaded_are_reloaded_before_the_socket_is_enabled(relay_root, monkeypatch):
    module = relay_root
    put(module)  # both files exactly ours; the manager has not read them
    assert module.relay_plan(selection())["state"] == "present"
    with pytest.raises(module.Refusal) as error:
        relay_manager(module, monkeypatch, loaded=set())
        module.relay_ready(1001, "fixture", "/home/user")
    assert error.value.code == "relay_unavailable"
    ran = relay_manager(module, monkeypatch, loaded=set())
    module.relay_activate(selection(), "present")
    assert ran == ["daemon-reload", "enable", "daemon-reload", "start"]
    module.relay_ready(1001, "fixture", "/home/user")


def test_a_foreign_file_beside_an_owned_one_is_never_completed(relay_root, monkeypatch):
    module = relay_root
    socket_name, service_name = list(relay_texts(module))
    put(module, **{service_name: b"[Service]\nUser=root\nExecStart=/bin/sh\n"})
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no effect on a foreign relay"))
    with pytest.raises(module.Refusal) as error:
        module.relay_plan(selection())
    assert error.value.code == "relay_custom"
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "partial")
    assert error.value.code == "relay_custom"
    assert (module.etc / service_name).read_bytes() == b"[Service]\nUser=root\nExecStart=/bin/sh\n"


def test_the_relay_is_checked_as_the_manager_loaded_it_not_only_as_files():
    module = payload()
    # Literal systemctl show values, so the fake built from relay_expected is not its own proof.
    assert module.relay_expected(1001, "fixture", "/home/user") == {
        "claudlobby-owner-relay-1001.socket": {
            "Listen": "/run/claudlobby-owner-1001.sock (Stream)", "SocketUser": "root", "SocketGroup": "root",
            "SocketMode": "0600", "DirectoryMode": "0755", "Accept": "no", "RemoveOnStop": "yes"},
        "claudlobby-owner-relay-1001.service": {
            "User": "fixture", "Group": "", "DynamicUser": "no", "NoNewPrivileges": "yes",
            "RestrictAddressFamilies": "AF_UNIX", "PrivateNetwork": "yes", "CapabilityBoundingSet": "",
            "ExecStart": "{ path=/usr/lib/systemd/systemd-socket-proxyd ; argv[]=/usr/lib/systemd/"
                         "systemd-socket-proxyd /home/user/.local/share/claudlobby-browser/data/state/owner/owner.sock ;"}}


@pytest.mark.parametrize("fault", ["drop_in", "fragment", "socket_fragment", "reload_pending", "wrong_user", "target"])
def test_a_relay_the_manager_loaded_otherwise_is_never_enabled(relay_root, monkeypatch, fault):
    module = relay_root
    ran = []
    fake_manager(module, monkeypatch, {}, (fault,))
    monkeypatch.setattr(module, "native", lambda argv, effect=False: ran.append(argv[1]) or 0)
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "install")
    assert error.value.code == "relay_custom" and ran == ["daemon-reload"]


SERVE_OLD = {"TCP": {"443": {"HTTPS": True}}, "Web": {"fixture.example.ts.net:443": {"Handlers": {"/": {
    "Proxy": "unix:/home/user/.local/share/claudlobby-browser/data/state/owner/owner.sock"}}}}}


def serve_api(config):
    """tailscaled's serve-config: one config, replaced by each accepted POST."""
    calls = []

    def api(method, endpoint, body=None, etag=None):
        calls.append(method)
        if method == "POST":
            config["value"] = copy.deepcopy(body)
            return 200, None, None
        return 200, "etag-" + str(len(calls)), copy.deepcopy(config["value"])
    api.calls = calls
    return api


def test_an_uncertain_route_receipt_reconciles_once_and_survives_the_move_to_the_relay(tmp_path, monkeypatch):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    relay = module.ingress_after(SERVE_OLD, "fixture.example.ts.net", "/home/user", 1001)
    # An older request posted the account-socket route; its reply was lost.
    plan.update(before=None, etag="first", after=copy.deepcopy(SERVE_OLD))
    old = module.execute("inspect", value, source, None)
    old.update(state="unknown", post_attempted=True); module.save(old)
    original = copy.deepcopy(old)
    config = {"value": copy.deepcopy(SERVE_OLD)}
    api = serve_api(config)
    # The move: a new request whose proposal replaces that route with the relay.
    plan.update(before=copy.deepcopy(SERVE_OLD), etag="second", after=relay)
    move = {**value, "request_id": "88888888-8888-4888-8888-888888888888"}
    record = module.execute("inspect", move, source, api)
    reconciled = module.load(value["request_id"])
    assert reconciled["reconciled"]["causality"] == "not_proved_by_status"
    assert reconciled["reconciled"]["postcondition_digest"] == module.digest(SERVE_OLD)
    assert {k: v for k, v in reconciled.items() if k != "reconciled"} == original  # state and request unchanged
    status = module.execute("status", {k: v for k, v in value.items() if k != "kind"}, source, api)
    assert status["observation"]["reconciled"] == reconciled["reconciled"]
    assert module.execute("apply", approval(move, record), source, api)["state"] == "completed"
    assert config["value"] == relay
    # A later inspection, after the route moved, is not refused by the old receipt.
    plan.update(before=relay, after=relay, no_op=True)
    later = {**value, "request_id": "99999999-9999-4999-8999-999999999999"}
    assert module.execute("inspect", later, source, api)["state"] == "planned"
    # The old request is never replayed.
    posts = api.calls.count("POST")
    result = module.execute("apply", approval(value, old), source, api)
    assert result["record"]["state"] == "unknown" and result["observation"]["never_replay"] is True
    assert api.calls.count("POST") == posts == 1 and config["value"] == relay


@pytest.mark.parametrize("case", ["not_observed", "other_node", "daemon_restart", "binding_unread", "route_unread"])
def test_an_unresolved_route_receipt_still_refuses_and_is_left_as_it_was(tmp_path, monkeypatch, case):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    bound = {"selection": selection(), "dns": "fixture.example.ts.net", "daemon": {"pid": 10}}
    plan.update(binding=bound, before=None, etag="first", after=copy.deepcopy(SERVE_OLD))
    old = module.execute("inspect", value, source, None)
    old["state"] = "unknown"; module.save(old)
    raw = module.receipt_path(value["request_id"]).read_bytes()
    now = {"other_node": {**bound, "dns": "other.example.ts.net"},
           "daemon_restart": {**bound, "daemon": {"pid": 11}}}.get(case, bound)

    def unread(*args, **kwargs):
        raise OSError("tailscaled did not answer")
    monkeypatch.setattr(module, "binding", unread if case == "binding_unread" else lambda selected, api: copy.deepcopy(now))
    config = {"value": None if case == "not_observed" else copy.deepcopy(SERVE_OLD)}
    new = {**value, "request_id": "88888888-8888-4888-8888-888888888888"}
    if case == "route_unread":
        with pytest.raises(module.Refusal) as error:
            module.execute("inspect", new, source, unread)
        assert error.value.code == "prior_operation_uncertain"
        assert module.receipt_path(value["request_id"]).read_bytes() == raw
        return
    if case == "daemon_restart":
        # A restarted daemon on the same account, node and profile is the same context.
        assert module.execute("inspect", new, source, serve_api(config))["state"] == "planned"
        assert "reconciled" in module.load(value["request_id"])
        return
    with pytest.raises(module.Refusal) as error:
        module.execute("inspect", new, source, serve_api(config))
    assert error.value.code == "prior_operation_uncertain"
    assert module.receipt_path(value["request_id"]).read_bytes() == raw
    assert not module.receipt_path(new["request_id"]).exists()


@pytest.mark.parametrize("stopped_at", [0, 1])
def test_an_install_stopped_between_link_and_unlink_is_finished(relay_root, monkeypatch, stopped_at):
    module = relay_root
    texts = relay_texts(module)
    names = list(texts)
    real_unlink = module.os.unlink
    temporaries = []

    def stops_before_unlinking(path):
        if module.RELAY_TEMPORARY.fullmatch(Path(path).name):
            temporaries.append(path)
            if len(temporaries) - 1 == stopped_at:
                raise KeyboardInterrupt  # killed after link(), before the temporary name was removed
        real_unlink(path)
    monkeypatch.setattr(module.os, "unlink", stops_before_unlinking)
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no reload after an interrupted write"))
    with pytest.raises(KeyboardInterrupt):
        module.relay_activate(selection(), "install")
    monkeypatch.setattr(module.os, "unlink", real_unlink)
    assert [name for name in names if (module.etc / name).exists()] == names[:stopped_at + 1]
    assert os.lstat(module.etc / names[stopped_at]).st_nlink == 2
    assert len([p for p in module.etc.iterdir() if module.RELAY_TEMPORARY.fullmatch(p.name)]) == 1
    # The next System tools proposal reads it as an owned partial install, not relay_custom.
    assert module.relay_plan(selection())["state"] == "partial"
    ran = relay_manager(module, monkeypatch, loaded=set())
    module.relay_activate(selection(), "partial")
    assert ran == ["daemon-reload", "enable", "daemon-reload", "start"]
    assert sorted(p.name for p in module.etc.iterdir()) == sorted(names)  # the temporary name is gone
    assert all(os.lstat(module.etc / name).st_nlink == 1 for name in names)
    assert {name: (module.etc / name).read_bytes() for name in names} == texts
    assert module.relay_plan(selection())["state"] == "present"


@pytest.mark.parametrize("case", ["two_temporary_names", "other_bytes"])
def test_a_second_name_that_no_stopped_run_explains_is_still_custom(relay_root, monkeypatch, case):
    module = relay_root
    texts = relay_texts(module)
    first, second = list(texts)
    put(module, **({second: texts[second] + b"X-Extra=1\n"} if case == "other_bytes" else {}))
    os.link(module.etc / second, module.etc / ".claudlobby-abcd1234")
    if case == "two_temporary_names":
        os.link(module.etc / second, module.etc / ".claudlobby-efgh5678")
    monkeypatch.setattr(module, "native", lambda *a, **k: pytest.fail("no effect on a relay that is not ours"))
    with pytest.raises(module.Refusal) as error:
        module.relay_plan(selection())
    assert error.value.code == "relay_custom"
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "partial")
    assert error.value.code == "relay_custom"
    assert (module.etc / ".claudlobby-abcd1234").exists()  # nothing removed


def test_a_change_between_the_two_checks_is_never_started(relay_root, monkeypatch):
    module = relay_root
    faults, ran, manager = [], [], {"outdated": False}
    fake_manager(module, monkeypatch, {}, faults, manager=manager)

    def native(argv, effect=False):
        ran.append(argv[1:])
        if argv[1] == "enable":
            faults.append("drop_in")  # a drop-in that appeared after the first check
            manager["outdated"] = True
        if argv[1] == "daemon-reload":
            manager["outdated"] = False
        return 0
    monkeypatch.setattr(module, "native", native)
    with pytest.raises(module.Refusal) as error:
        module.relay_activate(selection(), "install")
    socket = "claudlobby-owner-relay-1001.socket"
    assert error.value.code == "relay_custom"
    assert ran == [["daemon-reload"], ["enable", "--no-reload", socket], ["daemon-reload"],
                   ["disable", "--no-reload", socket]]


@pytest.mark.parametrize("stops,code", [("enable", "relay_failed"), ("reload", "relay_failed"),
                                        ("read", "native_inspection_failed"), ("disable", "relay_left_enabled"),
                                        ("timeout", None), ("disable raises", "relay_left_enabled")])
def test_a_socket_not_proved_after_enabling_never_stays_enabled(relay_root, monkeypatch, stops, code):
    module = relay_root
    ran = []
    fake_manager(module, monkeypatch, {})
    loaded = module.relay_loaded

    def second_read_fails(*args):
        if "enable" in ran and stops == "timeout":
            raise subprocess.TimeoutExpired("systemctl", 15)
        if "enable" in ran and stops in ("read", "disable", "disable raises"):
            raise module.Refusal("native_inspection_failed")
        return loaded(*args)

    def native(argv, effect=False):
        ran.append(argv[1])
        if stops == argv[1] + " raises":
            raise OSError("systemctl is gone")
        failed = (argv[1] == stops or stops == "reload" and argv[1] == "daemon-reload" and "enable" in ran)
        return 1 if failed else 0
    monkeypatch.setattr(module, "relay_loaded", second_read_fails)
    monkeypatch.setattr(module, "native", native)
    with pytest.raises(module.Refusal if code else subprocess.TimeoutExpired) as error:
        module.relay_activate(selection(), "install")
    # A link that could not be removed says so, by its own name.
    assert getattr(error.value, "code", None) == code and ran[-1] == "disable" and "start" not in ran


def test_without_the_second_reload_every_unit_reads_as_needing_one(relay_root, monkeypatch):
    # What systemd 255 reports between enable --no-reload and the next reload; the
    # leaf's own check refuses it, which is why activation reloads after enabling.
    module = relay_root
    fake_manager(module, monkeypatch, {}, manager={"outdated": True})
    assert module.relay_loaded(1001, "fixture", "/home/user") is None


def test_a_temporary_name_gone_since_the_listing_is_skipped(relay_root, monkeypatch):
    module = relay_root
    texts = relay_texts(module)
    put(module)
    second = list(texts)[1]
    os.link(module.etc / second, module.etc / ".claudlobby-abcd1234")
    real_iterdir = Path.iterdir

    def with_a_vanished_entry(self):
        entries = list(real_iterdir(self))
        if self == module.RELAY_DIR:
            entries.insert(0, self / ".claudlobby-gone0000")  # listed, then removed before lstat
        return iter(entries)
    monkeypatch.setattr(Path, "iterdir", with_a_vanished_entry)
    assert module.relay_leftover(module.etc / second) == module.etc / ".claudlobby-abcd1234"
    assert module.relay_plan(selection())["state"] == "partial"


OTHER_BOOT = "33333333-3333-4333-8333-333333333333"
NEXT_ID = "88888888-8888-4888-8888-888888888888"


@pytest.mark.parametrize("state,boot,admitted", [("running", None, True), ("dispatched", None, False),
                                                 ("dispatched", OTHER_BOOT, True), ("dispatched", "garbage", False)])
def test_a_run_that_is_gone_blocks_only_while_it_may_still_start(tmp_path, monkeypatch, state, boot, admitted):
    # A worker marks itself running under the store lock, so with its unit gone (systemctl stop)
    # it is over. One only sent may still be queued on this boot.
    module = payload(); source, value, _ = root_fixture(module, tmp_path, monkeypatch)
    old = module.execute("inspect", value, source, None)
    old.update(state=state, dispatch={"boot_id": boot or module.boot_id()}); module.save(old)
    monkeypatch.setattr(module, "unit_state", lambda name: {"LoadState": "not-found", "ActiveState": "inactive", "MainPID": "0"})
    new = {**value, "request_id": NEXT_ID}
    if admitted:
        assert module.execute("inspect", new, source, None)["state"] == "planned"
        return
    with pytest.raises(module.Refusal) as error:
        module.execute("inspect", new, source, None)
    assert error.value.code == "prior_operation_not_inactive"


@pytest.mark.parametrize("dispatch,admitted", [("this boot", False), ("another boot", True), ("no boot id", False), (None, False),
                                               *((bad, False) for bad in ("garbage", "", OTHER_BOOT + " ", 7))])
def test_a_route_request_never_answered_stops_blocking_after_a_restart(tmp_path, monkeypatch, dispatch, admitted):
    module = payload(); source, value, plan = root_fixture(module, tmp_path, monkeypatch, "ingress")
    plan.update(before=None, etag="first", after=copy.deepcopy(SERVE_OLD))
    old = module.execute("inspect", value, source, None)
    old.update(state="unknown", post_attempted=True)
    if dispatch is not None:
        old["dispatch"] = {"submitted_at": 1, "boot_id": {"this boot": module.boot_id(), "another boot": OTHER_BOOT}.get(dispatch, dispatch)}
        if dispatch == "no boot id":
            del old["dispatch"]["boot_id"]
    module.save(old)
    raw = module.receipt_path(value["request_id"]).read_bytes()
    new = {**value, "request_id": NEXT_ID}
    if admitted:
        assert module.execute("inspect", new, source, serve_api({"value": None}))["state"] == "planned"
    else:
        with pytest.raises(module.Refusal) as error:
            module.execute("inspect", new, source, serve_api({"value": None}))
        assert error.value.code == "prior_operation_uncertain"
    assert module.receipt_path(value["request_id"]).read_bytes() == raw  # its route was not seen, so nothing is recorded
    if dispatch == "another boot":
        # Seen later, it is still recorded, which is what lets the readiness check stop calling it uncertain.
        module.no_pending(serve_api({"value": SERVE_OLD}))
        assert "reconciled" in module.load(value["request_id"])


@pytest.mark.parametrize("moment", ["before", "after"])
def test_no_route_request_is_saved_as_sent_without_its_boot(tmp_path, monkeypatch, moment):
    """Die just before or just after each write an approved route request makes."""
    states = set()
    for stop in range(1, 6):
        root = tmp_path / str(stop); root.mkdir(mode=0o700)
        module = payload(); source, value, plan = root_fixture(module, root, monkeypatch, "ingress")
        plan.update(before=None, etag="first", after=copy.deepcopy(SERVE_OLD))
        planned = module.execute("inspect", value, source, None)
        real, writes, died = os.replace, [], False

        def dies(written, target):
            writes.append(target)
            if len(writes) == stop and moment == "before":
                raise KeyboardInterrupt
            real(written, target)
            if len(writes) == stop:
                raise KeyboardInterrupt
        monkeypatch.setattr(module.os, "replace", dies)
        try:
            module.execute("apply", approval(value, planned), source, serve_api({"value": None}))
        except KeyboardInterrupt:
            died = True
        finally:
            monkeypatch.setattr(module.os, "replace", real)
        saved = module.load(value["request_id"]); states.add(saved["state"])
        assert saved["state"] == "planned" or module.valid_uuid(saved["dispatch"]["boot_id"])
        if not died:
            break
    assert not died and saved["state"] == "completed"
    assert ({"planned", "dispatched"} if moment == "before" else {"dispatched"}) <= states


def test_status_says_when_a_running_install_last_did_something(tmp_path, monkeypatch):
    module = payload(); source, value, _ = root_fixture(module, tmp_path, monkeypatch)
    record = module.execute("inspect", value, source, None)
    record.update(state="running", invocation_id="1" * 32,
                  dispatch={"boot_id": module.boot_id(), "submitted_at": 1700000000})
    monkeypatch.setattr(module, "unit_state", lambda name: {"ActiveState": "active", "InvocationID": "1" * 32})
    monkeypatch.setattr(module, "lstat", lambda path: os.lstat(path) if os.path.lexists(path) else None)
    log, partial = tmp_path / "dpkg.log", tmp_path / "partial"
    partial.mkdir(); log.write_text("x"); (partial / "private-name.deb").write_text("x")
    monkeypatch.setattr(module, "APT_ACTIVITY", (str(log), str(partial), str(tmp_path / "missing")))

    def changed(path, at):
        os.utime(path, (at, at))
    changed(log, 1700000100); changed(partial / "private-name.deb", 1700000200); changed(partial, 1700000050)
    seen = module.observe(record, None)
    assert seen["state"] == "running" and seen["last_activity_at"] == 1700000200
    assert "private-name" not in json.dumps(seen)  # a time, never a name
    # Before this run (a finished download carries its server's date) or in the future: not this run's.
    changed(partial / "private-name.deb", 1600000000); changed(log, 4000000000)
    assert module.observe(record, None)["last_activity_at"] == 1700000050
    changed(partial, 1600000000)
    assert "last_activity_at" not in module.observe(record, None)
    # A link in a listed place is never followed.
    (tmp_path / "elsewhere").mkdir(); (tmp_path / "link").symlink_to(tmp_path / "elsewhere")
    os.utime(tmp_path / "link", (1600000000,) * 2, follow_symlinks=False)
    monkeypatch.setattr(module, "APT_ACTIVITY", (str(tmp_path / "link"),))
    (tmp_path / "elsewhere" / "new").write_text("x")
    assert "last_activity_at" not in module.observe(record, None)
    # Only a hint: a record without a send time, or files it cannot read, never cost the answer.
    for broken in ({**record, "dispatch": {"boot_id": module.boot_id()}}, record):
        if broken is record:
            monkeypatch.setattr(module, "package_activity", lambda since: 1 / 0)
        answer = module.observe(broken, None)
        assert answer["state"] == "running" and "last_activity_at" not in answer
    assert "last_activity_at" not in module.observe({**record, "state": "completed"}, None)


# The browser that takes a picture of a page: in one folder, by a unit of its own, after the card.

def test_the_card_names_the_page_browser_and_exactly_the_libraries_its_own_packages_do_not_bring(monkeypatch):
    module = payload(); native_root(module, monkeypatch)
    derived = module.derive_selection(minimal_selection(), Daemon(STAMP))
    proposal = module.inspect_plan("system", derived, Daemon(STAMP))
    assert proposal["page_browser"] == {"version": module.PAGE_BROWSER["version"], "libraries": [
        {"package": "libnspr4", "new": "2:4.35-1.1build1", "architecture": "amd64"},
        {"package": "libnss3", "new": "2:3.98-1build1", "architecture": "amd64"}]}
    # They are not packages of this card: the transaction the person approves stays as it was.
    assert [row["package"] for row in proposal["packages"]["actions"]] == ["jq", "libjq1"]
    assert module.PAGE_BROWSER["amd64"][2] in proposal["disclosure"] and "not updated by itself" in proposal["disclosure"]


def test_the_libraries_are_looked_up_again_when_the_card_drops_a_package(monkeypatch):
    module = payload(); asked = []
    monkeypatch.setattr(module, "package_health", lambda: {name: {"version": "1"} for name in module.SEEDS if name != "gh"})
    def native(argv, effect=False):
        asked.append(argv[argv.index("--") + 1:])
        return PAGE_LIBRARIES
    monkeypatch.setattr(module, "native", native)
    beside = types.SimpleNamespace(result=lambda: pytest.fail("the look with the dropped package"))
    module.DROPPED.append("gh")
    plan = module.page_browser_plan({"actions": [], "architecture": "amd64"}, beside)
    assert asked == [[*module.PAGE_BROWSER_SEEDS]] and [row["package"] for row in plan["libraries"]] == ["libnspr4", "libnss3"]


@pytest.mark.parametrize("failure", ["refused", "too slow", "no memory"])
def test_a_computer_without_its_libraries_gets_the_same_card_and_is_told(monkeypatch, failure):
    module = payload(); native_root(module, monkeypatch)
    derived, native = module.derive_selection(minimal_selection(), Daemon(STAMP)), module.native
    def lacking(argv, effect=False):
        if "libgbm1" in argv:
            raise {"refused": module.Refusal("native_inspection_failed"), "too slow": subprocess.TimeoutExpired(argv, 15),
                   "no memory": OSError(12, "Cannot allocate memory")}[failure]
        return native(argv, effect)
    monkeypatch.setattr(module, "native", lacking)
    proposal = module.inspect_plan("system", derived, Daemon(STAMP))
    assert proposal["page_browser"] is None and proposal["packages"]["seeds"] == ["jq"]
    assert module.PAGE_BROWSER_NONE_DISCLOSURE in proposal["disclosure"] and "sha256" not in proposal["disclosure"]


def test_a_yes_stands_whatever_became_of_the_browsers_libraries(computer):
    """It is fetched as approved or not at all; the look for it isn't even repeated."""
    record = computer.inspect(); native = computer.module.native
    def later(argv, effect=False):
        if "libnss3" in argv:
            pytest.fail("looked up again after the yes")
        return native(argv, effect)
    computer.monkeypatch.setattr(computer.module, "native", later)
    assert computer.apply(record)["submission"] == "exec_acknowledged" and computer.work()["state"] == "completed"
    assert computer.module.load(RID)["proposal"]["page_browser"] == record["proposal"]["page_browser"]


def page_browser_starts(computer):
    return [argv for argv in computer.effects if "_page_browser" in argv]


def test_the_page_browser_starts_only_once_the_card_is_saved_as_completed(computer):
    seen, effect = [], computer.effect
    def watched(argv):
        if "_page_browser" in argv:
            seen.append(computer.module.load(RID)["state"])
        return effect(argv)
    computer.effect = watched
    native_root(computer.module, computer.monkeypatch, accounts=computer.users, units=computer.units, effects=watched)
    assert computer.run()["state"] == "completed" and seen == ["completed"]
    (argv,) = page_browser_starts(computer)
    assert argv[0] == "/usr/bin/systemd-run" and "--unit=claudlobby-page-browser-install.service" in argv
    assert "--property=RuntimeMaxSec=1800" in argv and "--wait" not in argv
    assert argv[-3:] == [str(computer.module.artifact_path(computer.sha)), "_page_browser", RID]


@pytest.mark.parametrize("failure", ["refused", "lost"])
def test_a_page_browser_that_can_not_start_leaves_the_card_completed(computer, failure):
    module, effect = computer.module, computer.effect
    def fails(argv):
        if "_page_browser" in argv:
            raise module.Refusal("native_inspection_failed") if failure == "refused" else subprocess.TimeoutExpired(argv, 15)
        return effect(argv)
    native_root(module, computer.monkeypatch, accounts=computer.users, units=computer.units, effects=fails)
    final = computer.run()
    assert final["state"] == "completed" and "code" not in final
    # The next step is planned at once: nothing about the browser is looked at.
    assert computer.inspect(kind="index-refresh", request_id=LATER)["state"] == "planned"


@pytest.mark.parametrize("why", ["the card failed", "no libraries"])
def test_no_page_browser_is_started_without_a_completed_card_that_names_it(computer, why):
    if why == "the card failed":
        computer.apt_rc = 100
    else:
        computer.monkeypatch.setattr(computer.module, "page_browser_plan", lambda packages, beside: None)
    assert computer.run()["state"] == ("completed" if why == "no libraries" else "failed_partial")
    assert page_browser_starts(computer) == []


def page_browser_fixture(tmp_path, monkeypatch):
    """The browser's own step, with a small archive and packages of plain files."""
    import hashlib
    import zipfile
    module = payload()
    monkeypatch.setattr(module, "OWNER", os.geteuid())
    monkeypatch.setattr(module, "trusted_parents", lambda path: None)
    monkeypatch.setattr(module, "PAGE_BROWSER_HOME", tmp_path / "opt")
    monkeypatch.setattr(module, "PAGE_BROWSER_ENTRY", tmp_path / "entry")
    monkeypatch.setattr(module.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=4 * 1024 ** 3))
    archive, top = tmp_path / "source.zip", "chrome-headless-shell-linux64"
    with zipfile.ZipFile(archive, "w") as files:
        for name, mode in (("chrome-headless-shell", 0o100755), ("locales/en-US.pak", 0o100644)):
            row = zipfile.ZipInfo(f"{top}/{name}"); row.external_attr = mode << 16
            files.writestr(row, name)
    data = archive.read_bytes()
    monkeypatch.setitem(module.PAGE_BROWSER, "amd64", ("linux64", len(data), hashlib.sha256(data).hexdigest()))
    class Opener:
        def open(self, address, timeout):
            assert address == (module.PAGE_BROWSER_SOURCE + module.PAGE_BROWSER["version"] + "/linux64/" + top + ".zip")
            return io.BufferedReader(io.BytesIO(archive.read_bytes()))
    monkeypatch.setattr(module.urllib.request, "build_opener", lambda *handlers: Opener())
    def download(argv, cwd, **kwargs):
        assert argv[-1] == "libnss3=2:3.98-1build1" and "download" in argv and kwargs["env"] == module.ENV
        (Path(cwd) / "libnss3.deb").write_bytes(b"deb")
        return types.SimpleNamespace(returncode=0)
    monkeypatch.setattr(module.subprocess, "run", download)
    def native(argv, effect=False):
        assert effect
        if argv[0] == "/usr/bin/dpkg-deb":
            library = Path(argv[-1]) / "usr/lib/libnss3.so.1"
            library.parent.mkdir(parents=True); library.write_bytes(b"library"); library.chmod(0o4755)
            (library.parent / "libnss3.so").symlink_to("libnss3.so.1")
            (library.parent / "absolute").symlink_to("/etc/passwd")
            (library.parent / "climbs").symlink_to("../../../../outside")
            # Each of these two stays inside by its own words, and together they don't.
            (library.parent / "top").symlink_to("../../shallow")
            (library.parent / "by-way-of").symlink_to("top/../../outside")
        else:
            assert argv == ["/usr/sbin/apparmor_parser", "-r", str(module.PAGE_BROWSER_ENTRY)]
        return 0
    monkeypatch.setattr(module, "native", native)
    plan = {"version": module.PAGE_BROWSER["version"], "libraries": [
        {"package": "libnss3", "new": "2:3.98-1build1", "architecture": "amd64"}]}
    return module, plan, archive, module.PAGE_BROWSER_HOME / module.PAGE_BROWSER["version"]


def test_the_page_browser_gets_its_name_whole_with_plain_modes_and_no_link_out(tmp_path, monkeypatch):
    module, plan, _, final = page_browser_fixture(tmp_path, monkeypatch)
    (module.PAGE_BROWSER_HOME / "100.0.4896.60").mkdir(parents=True)
    # What a run cut off by a restart left goes first, so that it never takes the room this one needs.
    (module.PAGE_BROWSER_HOME / ".new-cut-off").mkdir()
    monkeypatch.setattr(module.shutil, "disk_usage", lambda path: types.SimpleNamespace(
        free=0 if (path / ".new-cut-off").exists() else 4 * 1024 ** 3))
    synced = []
    monkeypatch.setattr(module.os, "sync", lambda: synced.append(not final.exists()))
    before = os.umask(0o077)
    try:
        module.page_browser_install(plan, "amd64")
    finally:
        os.umask(before)
    assert [path.name for path in module.PAGE_BROWSER_HOME.iterdir()] == [final.name]  # the older one is gone
    modes = {str(path.relative_to(final)): path.lstat().st_mode & 0o7777 for path in final.rglob("*") if not path.is_symlink()}
    assert modes == {"chrome-headless-shell": 0o755, "locales": 0o755, "locales/en-US.pak": 0o644, "system": 0o755,
                     "system/usr": 0o755, "system/usr/lib": 0o755, "system/usr/lib/libnss3.so.1": 0o755}
    assert final.stat().st_mode & 0o777 == module.PAGE_BROWSER_HOME.stat().st_mode & 0o777 == 0o755
    assert {path.name for path in final.rglob("*") if path.is_symlink()} == {"libnss3.so", "top"}
    assert synced == [True]  # on the disk before it got its name, so a power cut leaves no half folder under it
    # Again: what is there stays, and nothing is fetched a second time.
    monkeypatch.setattr(module, "page_browser_fetch", lambda *args: pytest.fail("fetched twice"))
    module.page_browser_install(plan, "amd64")


@pytest.mark.parametrize("case,word", [("other bytes", "page_browser_mismatch"), ("too long", "page_browser_download"),
                                       ("cut short", "page_browser_mismatch"), ("no space", "page_browser_space"),
                                       ("no library", "page_browser_libraries"), ("disk full", None)])
def test_a_page_browser_that_can_not_be_fetched_leaves_nothing_behind(tmp_path, monkeypatch, case, word):
    module, plan, archive, final = page_browser_fixture(tmp_path, monkeypatch)
    data = archive.read_bytes()
    if case == "other bytes": archive.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    if case == "too long": archive.write_bytes(data + b"x")
    if case == "cut short": archive.write_bytes(data[:-1])
    if case == "no space": monkeypatch.setattr(module.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=1024 ** 3))
    if case == "no library": monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: types.SimpleNamespace(returncode=100))
    if case == "disk full":
        def full(*args):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(module.shutil, "copyfileobj", full)
    with pytest.raises(OSError if word is None else module.Refusal) as error:
        module.page_browser_install(plan, "amd64")
    assert word is None or error.value.code == word
    assert list(module.PAGE_BROWSER_HOME.iterdir()) == []


@pytest.mark.parametrize("name,mode", [("chrome-headless-shell-linux64/../../x", 0o100644), ("elsewhere/x", 0o100644),
                                       ("chrome-headless-shell-linux64/x", 0o120777), ("chrome-headless-shell-linux64//x", 0o100644)])
def test_the_page_browsers_archive_holds_only_plain_files_of_its_own_folder(tmp_path, monkeypatch, name, mode):
    import zipfile
    module, _, _, _ = page_browser_fixture(tmp_path, monkeypatch)
    with zipfile.ZipFile(tmp_path / "bad.zip", "w") as files:
        row = zipfile.ZipInfo(name); row.external_attr = mode << 16
        files.writestr(row, "x")
    (tmp_path / "files").mkdir()
    with pytest.raises(module.Refusal) as error:
        module.page_browser_unpack(tmp_path / "bad.zip", tmp_path / "files", "chrome-headless-shell-linux64")
    assert error.value.code == "page_browser_archive" and list((tmp_path / "files").iterdir()) == []


def test_the_page_browsers_own_step_tries_three_times_and_only_for_its_completed_card(monkeypatch):
    module, tries, waits = payload(), [], []
    record = {"state": "completed", "proposal": {"kind": "system", "packages": {"architecture": "amd64"}, "page_browser": {"version": "1"}}}
    monkeypatch.setattr(module, "private_record", lambda request_id, source: record)
    monkeypatch.setattr(module.time, "sleep", waits.append)
    ends = {}
    monkeypatch.setattr(module.signal, "signal", ends.__setitem__)
    def install(plan, architecture):
        tries.append((plan, architecture))
        raise module.Refusal("page_browser_download")
    monkeypatch.setattr(module, "page_browser_install", install)
    with pytest.raises(module.Refusal) as error:
        module.private_page_browser(RID, Path("/fixture"))
    assert error.value.code == "page_browser_download" and tries == [({"version": "1"}, "amd64")] * 3 and waits == [20, 20]
    with pytest.raises(SystemExit):  # when its time is over, it still clears up behind itself
        ends[module.signal.SIGTERM](15, None)
    for change in ({"state": "running"}, {"proposal": {**record["proposal"], "page_browser": None}},
                   {"proposal": {**record["proposal"], "kind": "ingress"}}):
        monkeypatch.setattr(module, "private_record", lambda request_id, source, change=change: {**record, **change})
        with pytest.raises(module.Refusal) as error:
            module.private_page_browser(RID, Path("/fixture"))
        assert error.value.code == "page_browser_not_admitted" and len(tries) == 3
