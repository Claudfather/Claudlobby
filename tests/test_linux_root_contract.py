"""What this revision needs from root, and the ledger of earlier System tools leaves that
already leave it (claudlobby/preinstall/linux_system_ledger.py).

host-install-v1.sh answers update-status's `system` as `optional` when root's settled
note names a leaf the ledger lists. These tests keep that honest: the ledger is bound
to the leaf, CONTRACT is computed from the leaf's own code and carries the code the
root worker reaches, each entry is recomputed from its leaf in history, the packer
refuses --optional when CONTRACT changed, every root door is
classified, and every tool core runs is classified, so a new need of root fails here
until someone says what provides it.
"""
import ast
import collections
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

from claudlobby.preinstall import pack_linux_system as pack
from tests.conftest import load_lib_module

ROOT = Path(__file__).resolve().parents[1]
PREINSTALL = ROOT / "claudlobby/preinstall"
LEAF_PATH = PREINSTALL / "linux-system-v1.sh"
SCRIPTS = ROOT / "claudlobby/_runtime_scripts"
BASE = json.loads((ROOT / "tests/fixtures/ubuntu-24.04-server-tools.json").read_text())


def ledger():
    return pack.read_ledger((PREINSTALL / "linux_system_ledger.py").read_text())


@functools.cache
def current():
    return pack.leaf_sources(LEAF_PATH.read_bytes())


# The ledger is bound to the leaf.

def test_the_ledger_names_the_leaf_the_entry_pins():
    leaf = hashlib.sha256(LEAF_PATH.read_bytes()).hexdigest()
    entry = (PREINSTALL / "linux-system-entry-v1.sh").read_text()
    assert ledger()["LEAF"] == leaf
    assert f'LEAF_SHA256 = "{leaf}"' in entry.splitlines()


def test_the_status_script_carries_the_ledger_byte_for_byte():
    """No hand copy: the status script's block is the ledger file exactly, the file is
    in the packer's own form, and the packer would change neither."""
    text = (PREINSTALL / "host-install-v1.sh").read_text()
    source = (PREINSTALL / "linux_system_ledger.py").read_text()
    block = text.split("# BEGIN LINUX SYSTEM LEDGER\n", 1)[1].split("# END LINUX SYSTEM LEDGER\n", 1)[0]
    assert block == source
    assert pack.render_host_install(text) == text
    value = ledger()
    assert pack.render_ledger(value["LEAF"], value["CONTRACT"], value["SUFFICIENT"]) == source


def test_the_ledger_stays_within_its_bounds():
    value = ledger()
    assert len(value["SUFFICIENT"]) <= pack.LEDGER_ENTRIES
    for leaf, (contract, reason) in value["SUFFICIENT"].items():
        assert re.fullmatch(r"[0-9a-f]{64}", leaf) and leaf != value["LEAF"]
        assert pack.REASON.fullmatch(reason), reason


# CONTRACT is computed from the leaf's own code.

def test_contract_is_the_leafs_own_and_every_entry_carries_it():
    value = ledger()
    assert value["CONTRACT"] == pack.contract(current())
    assert {contract for contract, _ in value["SUFFICIENT"].values()} <= {value["CONTRACT"]}


def test_contract_reads_the_same_on_every_python_this_runs_on():
    """The fingerprint never depends on how a Python release spells its syntax tree:
    the CI lanes and the packer must agree. Positions, docstrings and the fields that
    vary are left out; anything that changes what the code does is kept."""
    payload = current()["linux_system_payload.py"]
    moved = "\n\n" + payload.replace('    # A present team account is used only as useradd below makes it.\n', "")
    documented = payload.replace('def relay_socket(uid):\n', 'def relay_socket(uid):\n    """Where the relay listens."""\n')
    for same in (moved, documented):
        assert pack.contract({**current(), "linux_system_payload.py": same}) == ledger()["CONTRACT"]


# Each entry is recomputed from its leaf in history.

def _history():
    """{sha256: bytes} of every committed linux-system-v1.sh; skips without history, but
    not in CI."""
    leaf = LEAF_PATH.relative_to(ROOT).as_posix()
    log = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%H", "--", leaf], capture_output=True, text=True)
    commits = log.stdout.split() if log.returncode == 0 else []
    if not commits:
        if os.environ.get("CI"):
            pytest.fail("CI must recompute every ledger entry from history: check out with full history")
        pytest.skip("git history unavailable (not a repository, or an exported tree)")
    batch = subprocess.run(["git", "-C", str(ROOT), "cat-file", "--batch"], capture_output=True, check=True,
                           input="".join(f"{commit}:{leaf}\n" for commit in commits).encode()).stdout
    found, at = {}, 0
    while at < len(batch):  # "<id> blob <size>" and the bytes, or "<name> missing"
        end = batch.index(b"\n", at)
        header, at = batch[at:end].split(), end + 1
        if header[-1] != b"missing":
            size = int(header[2])
            blob, at = batch[at:at + size], at + size + 1
            found.setdefault(hashlib.sha256(blob).hexdigest(), blob)
    return found


def _unreproduced(value, history):
    """The entries that cannot be recomputed: not a committed leaf, or its own code
    gives another CONTRACT. Each must be dropped."""
    return [leaf[:8] for leaf, (contract, _) in value["SUFFICIENT"].items()
            if leaf not in history or not pack.contract(pack.leaf_sources(history[leaf])) == contract == value["CONTRACT"]]


def test_every_entry_is_recomputed_from_its_own_leaf():
    value = ledger()
    assert _unreproduced(value, _history() if value["SUFFICIENT"] else {}) == []


def test_an_entry_that_cannot_be_recomputed_is_named():
    leaf, card_only, worker = (pack.render_leaf(sources) for sources in (
        current(), _optional_only(), _changed('if not manager["linger"] or any(', 'if not manager["linger"] and any(')))
    history = {hashlib.sha256(each).hexdigest(): each for each in (leaf, card_only, worker)}
    for each, expected in ((card_only, []), (worker, [hashlib.sha256(worker).hexdigest()[:8]]), (b"x", ["2d711642"])):
        entry = hashlib.sha256(each).hexdigest()
        assert _unreproduced(_listing({entry: (ledger()["CONTRACT"], "x")}), history) == expected


def test_the_seeds_first_proposed_do_not_recompute():
    """c41b326a and c53907a6, the two leaves before this one, each changed code the root
    worker runs on the way here (the Tailscale minimum, then the package plan), so
    neither may be listed."""
    history = _history()
    for prefix in ("c41b326a", "c53907a6"):
        (leaf,) = [sha for sha in history if sha.startswith(prefix)]
        assert pack.contract(pack.leaf_sources(history[leaf])) != ledger()["CONTRACT"]


# The packer classifies each leaf change; a change to what the card does is required.

def _source(suffix):
    (name,) = [name for name in current() if name.endswith(suffix)]
    return name


def _changed(old, new, name="linux_system_payload.py", sources=None):
    sources = dict(sources or current())
    name = _source(name)
    assert old in sources[name], old
    sources[name] = sources[name].replace(old, new, 1)
    return sources


def _edits(*edits):
    sources = current()
    for edit in edits:
        sources = _changed(*edit, sources=sources)
    return sources


def _listing(sufficient=None):
    """This ledger with an earlier entry, so emptying it shows."""
    value = ledger()
    return {**value, "SUFFICIENT": sufficient or {"f" * 64: (value["CONTRACT"], "an earlier leaf")}}


OPTIONAL_SEED = ('SEEDS = ("git", "python3-venv", "ca-certificates", "tmux", "jq", "gh")\n',
                 'SEEDS = ("git", "python3-venv", "ca-certificates", "tmux", "jq", "gh", "bubblewrap")\n')
OPTIONAL_LIST = ('OPTIONAL = ("gh",)\n', 'OPTIONAL = ("gh", "bubblewrap")\n')


def _optional_only():
    """A change to what the card proposes, not to what it does: an optional seed."""
    return _edits(OPTIONAL_SEED, OPTIONAL_LIST)


def test_an_unchanged_leaf_leaves_the_ledger_as_it_is():
    leaf = LEAF_PATH.read_bytes()
    assert pack.classify(_listing(), leaf, leaf) == (_listing(), "the leaf is unchanged, and so is the ledger")


def test_a_leaf_change_must_be_classified():
    with pytest.raises(pack.PackRefused, match="--optional REASON or --required"):
        pack.classify(_listing(), LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()))


def test_an_optional_change_adds_the_previous_leaf_first():
    before, after = LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only())
    updated, _ = pack.classify(_listing(), before, after, optional="bubblewrap as an OPTIONAL seed")
    old = hashlib.sha256(before).hexdigest()
    assert updated["LEAF"] == hashlib.sha256(after).hexdigest() and updated["CONTRACT"] == ledger()["CONTRACT"]
    assert list(updated["SUFFICIENT"]) == [old, *_listing()["SUFFICIENT"]]
    assert updated["SUFFICIENT"][old] == (ledger()["CONTRACT"], "bubblewrap as an OPTIONAL seed")


def test_required_empties_the_ledger():
    updated, _ = pack.classify(_listing(), LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()), required=True)
    assert updated["SUFFICIENT"] == {} and updated["CONTRACT"] == ledger()["CONTRACT"]


def test_a_full_ledger_drops_its_oldest_entry():
    full = _listing({format(n, "064x"): (ledger()["CONTRACT"], "x") for n in range(pack.LEDGER_ENTRIES)})
    updated, message = pack.classify(full, LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()), optional="y")
    assert len(updated["SUFFICIENT"]) == pack.LEDGER_ENTRIES and format(pack.LEDGER_ENTRIES - 1, "064x") not in updated["SUFFICIENT"]
    assert "oldest dropped" in message


def test_a_ledger_for_another_leaf_is_refused():
    with pytest.raises(pack.PackRefused, match="restore both"):
        pack.classify({**ledger(), "LEAF": "0" * 64}, LEAF_PATH.read_bytes(), LEAF_PATH.read_bytes())


WORKER_STEP = ('            relay_activate(record["selection"], record["proposal"]["relay"]["state"])\n',
               '            relay_activate(record["selection"], record["proposal"]["relay"]["state"])\n            tune()\n')


def _new_step(body):
    """A new definition `tune` with `body`, run by the worker after the relay."""
    return (("def private_worker(request_id, source, api):\n",
             "def tune():\n" + body + "\n\ndef private_worker(request_id, source, api):\n"), WORKER_STEP)


# Each change of these is required: CONTRACT changes, so the ledger empties by itself
# and --optional is refused. The case name says what it catches.
REQUIRED = {
    "a_new_required_seed": (OPTIONAL_SEED,),
    "a_package_version_floor": (("OPTIONAL = (\"gh\",)\n", "OPTIONAL = (\"gh\",)\nFLOORS = {\"tmux\": \"3.4\"}\n"),),
    "an_upgrade_rule_in_the_package_plan": (
        ("    seeds = [name for name in SEEDS if name not in installed]\n",
         '    seeds = [name for name in SEEDS if name not in installed or name == "tmux" and installed[name]["version"] < "3.4"]\n'),),
    "a_larger_package_plan": (("require(len(rows) <= 64 and", "require(len(rows) <= 65 and"),),
    "a_weaker_linger_guard": (('if not manager["linger"] or any(', 'if not manager["linger"] and any('),),
    "a_new_root_effect": (('                require(native(["/usr/bin/loginctl", "enable-linger"',
                           '                native(["/usr/sbin/sysctl", "--system"], effect=True)\n'
                           '                require(native(["/usr/bin/loginctl", "enable-linger"'),),
    "a_new_root_file_through_open": _new_step("    with open('/etc/sysctl.d/90-claudlobby.conf', 'w') as stream:\n"
                                              "        stream.write('fs.inotify.max_user_instances=1024\\n')\n"),
    "a_new_root_file_through_os_open": _new_step("    flags = os.O_WRONLY | os.O_CREAT\n"
                                                 "    os.write(os.open('/etc/sysctl.d/90-claudlobby.conf', flags, 0o644), b'x')\n"),
    "a_new_root_file_no_step_runs": (("def relay_activate(selection, planned):\n",
                                      "def limits():\n    write_file(Path(\"/etc/sysctl.d/90-claudlobby.conf\"), b\"\", 0o644)\n\n\n"
                                      "def relay_activate(selection, planned):\n"),),
    "a_tighter_account_check": (('    require(account.pw_shell == "/bin/bash", "team_account_shell")\n',
                                 '    require(account.pw_shell == "/bin/bash" and not account.pw_gecos, "team_account_shell")\n'),),
    "another_useradd_option": (('"--key", "HOME_MODE=0700"', '"--key", "HOME_MODE=0750"'),),
    "the_relay_socket_mode": (('"SocketMode=0600\\n', '"SocketMode=0660\\n'),),
    "a_looser_relay_check": (("and info.st_gid == 0\n", "\n"),),
    "the_relay_target": (('RELAY_TAIL = "/.local/share/claudlobby-browser/data/state/owner/owner.sock"',
                          'RELAY_TAIL = "/.local/share/claudlobby-browser/data/state/plane/owner.sock"'),),
    "the_lingering_effect": (('"/usr/bin/loginctl", "enable-linger"', '"/usr/bin/loginctl", "enable-linger", "--now"'),),
    "a_higher_tailscale_minimum": (("MINIMUM = (1, 104, 7)", "MINIMUM = (1, 120, 0)", "native_versions.py"),),
    "the_entry_preflight": (("_BODY_LIMIT = 262144", "_BODY_LIMIT = 524288", "workspace_entry_preflight.py"),),
    "where_the_page_browser_comes_from": (("chrome-for-testing-public/", "elsewhere/"),),
    "where_the_page_browser_goes": (('Path("/opt/claudlobby-page-browser")', 'Path("/opt/elsewhere")'),),
    "what_its_apparmor_entry_allows": (("  userns,", "  userns,\\n  capability,"),),
    "how_long_the_page_browser_may_take": (("PAGE_BROWSER_SECONDS = 600", "PAGE_BROWSER_SECONDS = 6000"),),
    "how_much_of_the_page_browser_is_taken": (("seen <= size and ", ""),),
    "the_local_api_the_worker_is_handed": (('require(uid == 0 and pid > 1, "not_native_root_daemon")',
                                            'require(pid > 1, "not_native_root_daemon")'),),
}


@pytest.mark.parametrize("case", sorted(REQUIRED))
def test_a_change_to_what_core_relies_on_empties_the_ledger(case):
    after = pack.render_leaf(_edits(*REQUIRED[case]))
    updated, message = pack.classify(_listing(), LEAF_PATH.read_bytes(), after)
    assert updated["SUFFICIENT"] == {} and message.startswith("required root change")
    with pytest.raises(pack.PackRefused, match="required root change"):
        pack.classify(_listing(), LEAF_PATH.read_bytes(), after, optional="any reason")


def test_a_tool_core_now_needs_empties_the_ledger_with_no_leaf_change(monkeypatch):
    """gh moving from optional to required changes CONTRACT on its own."""
    monkeypatch.setattr(pack, "NEEDS", {"card": {**pack.NEEDS["card"], "gh": "gh"}, "card-optional": {}})
    leaf = LEAF_PATH.read_bytes()
    updated, message = pack.classify(_listing(), leaf, leaf)
    assert updated["SUFFICIENT"] == {} and message.startswith("required root change")


def test_only_the_seed_lists_and_wording_are_left_out():
    """What CONTRACT does not carry: the payload's command line and request reader,
    the seed lists and wording. A change there is what --optional, with a reviewed
    reason, is for."""
    definitions, values = pack._namespace(current())
    code, constants = pack._reach(definitions, values, (*pack.CONTRACT_ROOTS, *pack.changers(definitions)))
    assert sorted(set(definitions) - set(code)) == ["main", "read_request"]
    assert sorted(set(values) - set(constants)) == []
    assert sorted(name for name in constants if pack.CARVED_OUT.fullmatch(name)) == [
        "DISCLOSURE", "DROPPED", "GH_DROPPED_LINE", "GH_LINE", "GH_PRESENT_LINE", "OPTIONAL", "PAGE_BROWSER",
        "PAGE_BROWSER_DISCLOSURE", "PAGE_BROWSER_NONE_DISCLOSURE", "PAGE_BROWSER_SEEDS", "RELAY_DISCLOSURE",
        "SEEDS", "SETTLED_DISCLOSURE", "TEAM_DISCLOSURE"]


@pytest.mark.parametrize("old,new", [('"version": "159.0.8154.112"', '"version": "160.0.8200.10"'), ('"698e182d', '"00000000'),
                                     ('"libgbm1", ', "")])
def test_which_page_browser_it_is_may_change_without_asking_every_computer(old, new):
    """Without the newest one a card shows an older browser's picture, or says that it has none."""
    assert pack.contract(_changed(old, new)) == ledger()["CONTRACT"]


CHANGES = {
    # Calls that can change a file, or make a native effect.
    "write_file(path, b'', 0o644)": True, "native(argv, effect=True)": True,
    "open(path, 'w')": True, "open(path, 'a+')": True, "open(path, mode)": True, "open(path, mode='xb')": True,
    "os.open(path, flags)": True, "os.open(path, os.O_WRONLY | os.O_CREAT)": True,
    "os.open(path, os.O_RDONLY | os.O_TRUNC)": True, "os.fdopen(fd, 'w')": True, "os.write(fd, data)": True,
    "os.replace(a, b)": True, "shutil.copy(a, b)": True, "shutil.move(a, b)": True, "shutil.rmtree(path)": True,
    "path.open('a')": True, "path.open(mode)": True, "path.write_text(text)": True, "path.replace(other)": True,
    "libc.renameat2(-100, a, -100, b, 1)": True, "tempfile.mkstemp(dir=path)": True,
    # Calls that only read.
    "native(argv)": False, "open(path)": False, "open(path, 'rb')": False, "os.fdopen(fd)": False,
    "os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)": False, "path.open('rb')": False,
    "text.replace(a, b)": False, "shutil.which(name)": False, "os.stat(path)": False,
}


@pytest.mark.parametrize("call", sorted(CHANGES))
def test_what_counts_as_changing_a_file(call):
    assert pack._changes(ast.parse(call).body[0].value) is CHANGES[call]


def _payload(sources):
    """The leaf's program, loaded as the leaf loads it, with its command line idle."""
    import types
    module = types.ModuleType("linux_system_fixture")
    for name, text in sources.items():
        compiled = compile(text, name, "exec")
        if name.endswith(pack.MODULES):
            sealed = types.ModuleType("sealed_" + name.rsplit("/", 1)[-1].removesuffix(".py"))
            sealed.native_versions = getattr(module, "native_versions", None)
            exec(compiled, sealed.__dict__)
            setattr(module, "native_versions" if name.endswith("native_versions.py") else "publication_preflight", sealed)
        else:
            exec(compiled, module.__dict__)
    return module


def _unplanned_floors(sources, monkeypatch):
    """The floored packages package_plan leaves alone when each seed is installed, and
    each floored one below its floor."""
    module = _payload(sources)
    floors, argv = getattr(module, "FLOORS", {}), []
    monkeypatch.setattr(module, "apt_configuration", lambda: {})
    monkeypatch.setattr(module, "package_health", lambda: {name: {"version": "0", "architecture": "amd64"}
                                                           for name in module.SEEDS})
    monkeypatch.setattr(module, "native", lambda command, effect=False: argv.append(command) or (
        "amd64" if command[-1] == "--print-architecture" else ""))
    monkeypatch.setattr(module, "parse_simulation", lambda text, arch: [
        {"package": name, "old": "0", "new": "9"} for name in argv[-1][argv[-1].index("--") + 1:]])
    return sorted(set(floors) - set(module.package_plan()["seeds"]))


def test_a_package_installed_below_its_floor_is_planned(monkeypatch):
    """A floor in CONTRACT means the card upgrades a package below it, so a computer
    whose card completed has it. Today's leaf states none; one that states a floor
    must plan the upgrade."""
    assert _unplanned_floors(current(), monkeypatch) == []
    floored = _edits(REQUIRED["a_package_version_floor"][0])
    assert _unplanned_floors(floored, monkeypatch) == ["tmux"], "the check would miss an unplanned floor"


# Every root door and proposal section is classified.

LASTING = {"account", "packages", "linger", "relay", "trial", "page_browser"}
DOORS = {
    ("private_worker", "/usr/sbin/useradd"): "account",
    ("private_worker", "/usr/bin/apt-get"): "packages",  # install, and index-refresh's update
    ("private_worker", "/usr/bin/loginctl"): "linger",
    ("relay_activate", "/usr/bin/systemctl"): "relay",
    ("trial_control", "/usr/bin/systemctl"): "trial",
    ("execute", "/usr/bin/systemd-run"): "worker",  # the transient worker unit, gone when it ends
    ("page_browser_start", "/usr/bin/systemd-run"): "worker",  # the same, for the page browser alone
    ("page_browser_libraries", "/usr/bin/dpkg-deb"): "page_browser",
    ("page_browser_install", "/usr/sbin/apparmor_parser"): "page_browser",
    ("page_browser_look", "/usr/bin/apt-get"): "inspection",  # --simulate
    ("apt_configuration", "/usr/bin/apt-config"): "inspection",
    ("apt_configuration", "/usr/bin/apt-get"): "inspection",
    ("manager_plan", "/usr/bin/systemctl"): "inspection",
    ("package_health", "/usr/bin/dpkg"): "inspection",
    ("package_health", "/usr/bin/dpkg-query"): "inspection",
    ("package_plan", "/usr/bin/apt-cache"): "inspection",
    ("package_plan", "/usr/bin/apt-get"): "inspection",  # --simulate
    ("package_plan", "/usr/bin/apt-mark"): "inspection",
    ("package_plan", "/usr/bin/dpkg"): "inspection",
    ("unit_show", "/usr/bin/systemctl"): "inspection",
}
# The System tools proposal's sections: the part each leaves, or None for none.
SECTIONS = {"kind": None, "binding": None, "packages": "packages", "manager": "linger", "relay": "relay",
            "login": "account", "page_browser": "page_browser", "disclosure": None}


def _door(node, local, definitions, values):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return _door(node.elts[0], local, definitions, values) if node.elts else None
    if isinstance(node, ast.BinOp):
        return _door(node.left, local, definitions, values)
    if isinstance(node, ast.Name):
        found = local.get(node.id) or ([values[node.id]] if node.id in values else [])
        return _door(found[0], {}, definitions, values) if found else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in definitions:
        returns = [item.value for item in ast.walk(definitions[node.func.id]) if isinstance(item, ast.Return)]
        return _door(returns[0], {}, definitions, values) if returns else None
    return None


def test_every_root_door_is_classified():
    definitions, values = pack._namespace(current())
    found = {}
    for name, node in definitions.items():
        local = _assignments(node)
        for item in ast.walk(node):
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Name) and item.func.id == "native":
                door = (name, _door(item.args[0], local, definitions, values))
                found[door] = found.get(door, False) or any(keyword.arg == "effect" for keyword in item.keywords)
    assert set(found) == set(DOORS), ("classify each new root door by the part it leaves: "
                                      f"{sorted(set(found) - set(DOORS))}; gone: {sorted(set(DOORS) - set(found))}")
    for door, effect in found.items():
        assert (DOORS[door] in LASTING) is effect, door


def test_every_system_proposal_section_is_classified():
    definitions, _ = pack._namespace(current())
    keys = set()
    for item in ast.walk(definitions["inspect_plan"]):
        if (isinstance(item, ast.Assign) and isinstance(item.value, ast.Dict)
                and any(isinstance(target, ast.Name) and target.id == "plan" for target in item.targets)):
            keys |= {key.value for key in item.value.keys}
        elif (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.func.attr == "update"
                and isinstance(item.func.value, ast.Name) and item.func.value.id == "plan"):
            keys |= {keyword.arg for keyword in item.keywords}
        elif isinstance(item, ast.Assign):
            keys |= {target.slice.value for target in item.targets if isinstance(target, ast.Subscript)
                     and isinstance(target.value, ast.Name) and target.value.id == "plan"}
    assert keys == set(SECTIONS)


# Every tool core runs is classified, so a new need of root fails here.

# Calls whose first argument is a command, found through their imports.
EXEC_SUFFIXES = ("v", "ve", "vp", "vpe", "l", "le", "lp", "lpe")
COMMAND_CALLS = {("subprocess", name) for name in ("run", "Popen", "call", "check_call", "check_output")} | {
    # Each adapter's injected Read takes the complete native command as argv.
    ("claudlobby.standalone.supervisor_systemd", "read"), ("claudlobby.standalone.supervisor_launchd", "read"),
    ("asyncio", "create_subprocess_exec"), ("shutil", "which"), ("pty", "spawn"), ("os", "posix_spawn"),
    ("os", "posix_spawnp")} | {("os", "exec" + suffix) for suffix in EXEC_SUFFIXES}
SHELL_CALLS = {("subprocess", "getoutput"), ("subprocess", "getstatusoutput"), ("os", "system"), ("os", "popen"),
               ("asyncio", "create_subprocess_shell")}
SPAWN_CALLS = {("os", "spawn" + suffix) for suffix in EXEC_SUFFIXES}
# Other callables that take a command first: counted when given an argv literal.
LIKELY = {"run", "Popen", "check_output", "check_call", "call", "which", "_sh", "_run", "create_subprocess_exec"}
# Tools that run the command after their options (and, for some, one or more arguments).
# supervisor.sh's _svc_noted_start takes a bot directory and a cause before the start call;
# lib-common.sh's read_changing_folder takes the folder before the command that reads it.
WRAPPERS = {"timeout": 1, "flock": 1, "with_timeout": 1, "_svc_noted_start": 2, "read_changing_folder": 1,
            "setsid": 0, "nice": 0, "env": 0, "stdbuf": 0, "nohup": 0, "command": 0, "exec": 0, "xargs": 0}
TOOL = re.compile(r"/?[A-Za-z_][\w.+/-]*")


def _assignments(node):
    found = collections.defaultdict(list)
    for item in ast.walk(node):
        if isinstance(item, (ast.Assign, ast.AnnAssign)) and item.value is not None:
            for target in item.targets if isinstance(item, ast.Assign) else [item.target]:
                if isinstance(target, ast.Name):
                    found[target.id].append(item.value)
        elif (isinstance(item, ast.For) and isinstance(item.target, ast.Name)
                and isinstance(item.iter, (ast.Tuple, ast.List))):
            found[item.target.id].extend(item.iter.elts)
    return found


def _argvs(node, scopes, depth=0):
    """Each argv an expression can be, as far as literals go; None when one cannot be read."""
    if depth > 8 or node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [[node.value]]
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Starred):
            return _argvs(first.value, scopes, depth + 1)
        options = _argvs(first, scopes, depth + 1)
        rest = [item.value if isinstance(item, ast.Constant) and isinstance(item.value, str) else None
                for item in node.elts[1:]]
        return None if options is None else [option[:1] + rest for option in options]
    if isinstance(node, ast.Name):
        for scope in scopes:
            if node.id in scope:
                found = [_argvs(value, scopes, depth + 1) for value in scope[node.id]]
                return None if None in found else [argv for each in found for argv in each]
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _argvs(node.left, scopes, depth + 1)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1
            and node.func.id in ("str", "list", "tuple", "Path")):
        return _argvs(node.args[0], scopes, depth + 1)
    if (isinstance(node, ast.Attribute) and node.attr == "executable" and isinstance(node.value, ast.Name)
            and node.value.id == "sys"):
        return [[sys.executable]]  # core's own interpreter
    return None


def _command(words):
    """The tool a command line runs, through its wrappers; None when it cannot be read."""
    index = 0
    while index < len(words) and words[index] is not None:
        base = words[index].rsplit("/", 1)[-1]
        if base not in WRAPPERS:
            return words[index]
        index += 1
        if base == "command" and words[index:index + 1] == ["-v"]:
            index += 1
        while index < len(words) and words[index] is not None and (words[index].startswith("-") or "=" in words[index]):
            index += 2 if (base, words[index]) in (("nice", "-n"), ("env", "-u")) else 1
        index += WRAPPERS[base]
    return None


def _argv_head(node):
    """The name an argv expression starts with: x, [x, ...], [*x, ...], x + [...], list(x)."""
    while True:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            node = node.elts[0].value if isinstance(node.elts[0], ast.Starred) else node.elts[0]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            node = node.left
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1:
            node = node.args[0]
        else:
            return None


def _python_files():
    """{(dotted module, path): tree} over claudlobby/**/*.py, the root card's own sources aside."""
    files = {}
    for path in sorted((ROOT / "claudlobby").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if not rel.startswith("claudlobby/preinstall/"):
            files[(rel.removesuffix(".py").removesuffix("/__init__").replace("/", "."), rel)] = ast.parse(path.read_text())
    return files


def _resolver(tree, rel):
    """A function from a call to its (module, name) key, through this file's imports,
    relative ones too (``from . import tool_resolve``)."""
    aliases, imported = {}, {}
    package = rel.removesuffix(".py").replace("/", ".").rsplit(".", 1)[0].split(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update((alias.asname or alias.name, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = ".".join(package[:len(package) - node.level + 1] + ([node.module] if node.module else []))
            for alias in node.names:
                if node.module:
                    imported[alias.asname or alias.name] = (base, alias.name)
                else:
                    aliases[alias.asname or alias.name] = f"{base}.{alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.update((alias.asname or alias.name, (node.module, alias.name)) for alias in node.names)

    def resolve(call, here):
        function = call.func
        if isinstance(function, ast.Name):
            return imported.get(function.id, (here, function.id))
        if isinstance(function, ast.Attribute):
            owner = function.value.id if isinstance(function.value, ast.Name) else ""
            return (here if owner in ("self", "cls") else aliases.get(owner, owner)), function.attr
        return None
    return resolve


def _known(key):
    return key in COMMAND_CALLS or key in SHELL_CALLS or key in SPAWN_CALLS


def _parameters(function):
    return [argument.arg for argument in function.args.posonlyargs + function.args.args
            if argument.arg not in ("self", "cls")]


def _wrappers(files):
    """{(module, function): argument position}: functions that run a command one of
    their own arguments holds, through any number of such functions."""
    candidates = []  # (key, parameters, [(called key, its first two arguments' heads)])
    for (here, rel), tree in files.items():
        resolve = _resolver(tree, rel)
        for function in ast.walk(tree):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and _parameters(function):
                calls = [(resolve(call, here), [_argv_head(argument) for argument in call.args[:2]])
                         for call in ast.walk(function) if isinstance(call, ast.Call)]
                candidates.append(((here, function.name), _parameters(function), calls))
    wrappers, grown = {}, True
    while grown:
        grown = False
        for key, parameters, calls in candidates:
            for called, heads in calls if key not in wrappers else ():
                position = 1 if called in SPAWN_CALLS else 0 if _known(called) else wrappers.get(called)
                if position is not None and position < len(heads) and heads[position] in parameters:
                    wrappers[key], grown = parameters.index(heads[position]), True
                    break
    return wrappers


def python_tools():
    """({tool: {file}}, {file: calls whose command cannot be read}) over claudlobby/**/*.py,
    the root card's own sources aside. A call is a command call when it is the standard
    library's, or a wrapper's (a function that runs a command its argument holds); a
    wrapper's own call with that argument is read at its callers instead."""
    files = _python_files()
    wrappers = _wrappers(files)
    tools, unresolved = collections.defaultdict(set), collections.Counter()
    for (here, rel), tree in files.items():
        resolve = _resolver(tree, rel)
        module = _assignments(ast.Module(body=[node for node in tree.body if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[]))
        enclosing, owners = {}, {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local = _assignments(node)
                for item in ast.walk(node):
                    enclosing.setdefault(id(item), local)
                    owners.setdefault(id(item), node)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            key = resolve(node, here)
            if key is None:
                continue
            if key not in wrappers and (here, key[1]) in wrappers and isinstance(node.func, ast.Attribute):
                key = (here, key[1])  # this file's own method, through another name for its object
            known, name = _known(key), key[1]
            position = 1 if key in SPAWN_CALLS else wrappers.get(key, 0)
            argument = node.args[position] if len(node.args) > position else next(
                (keyword.value for keyword in node.keywords if keyword.arg in ("args", "cmd", "argv", "command")), None)
            owner = owners.get(id(node))
            if (owner is not None and (here, owner.name) in wrappers and argument is not None
                    and _argv_head(argument) in _parameters(owner)):
                continue  # the wrapper's own run of its argument: read at its callers
            counted = known or key in wrappers
            if not counted and not (name in LIKELY and (name == "which" or isinstance(argument, (ast.List, ast.Tuple)))):
                continue  # another kind of run or call: only an argv literal says it runs a command
            shell = key in SHELL_CALLS or any(keyword.arg == "shell" and isinstance(keyword.value, ast.Constant)
                                              and keyword.value.value for keyword in node.keywords)
            argvs = _argvs(argument, [enclosing.get(id(node), {}), module])
            found = [_command(argv[0].split() if shell and argv[0] else argv) for argv in argvs or []]
            for tool in found:
                if tool is not None and tool != sys.executable and TOOL.fullmatch(tool):
                    tools[tool].add(rel)
            if counted and (argvs is None or any(tool is None or not TOOL.fullmatch(tool) for tool in found)):
                unresolved[rel] += 1
    return tools, unresolved


def _expansion(inner):
    """What ${...} or a double-quoted word reads as: ${NAME:-word}'s word, $NAME for one
    variable alone, and @ for anything else."""
    default = re.fullmatch(r"\$\{[A-Za-z_]\w*:?-([A-Za-z][\w./-]*)\}", inner)
    variable = re.fullmatch(r"\$(?:\{([A-Za-z_]\w*|[@*0-9])(?:\[[@*]\])?\}|([A-Za-z_]\w*|[@*0-9]))", inner)
    return default.group(1) if default else "$" + (variable.group(1) or variable.group(2)) if variable else "@"


def _skeleton(text):
    """Shell text with quoted text and comments blanked (a quoted word reads as
    `_expansion` reads it), heredoc bodies and arithmetic dropped, and command
    substitutions kept as code."""
    out, index, size, stack, heredocs, quotes = [], 0, len(text), ["code"], [], []
    while index < size:
        char, top = text[index], stack[-1]
        if char == "\n":
            out.append("\n")
            index += 1
            if top != "squote" and top != "dquote" and heredocs:
                for tag, tabs in heredocs:
                    while index < size:
                        end = text.find("\n", index)
                        end = size if end < 0 else end
                        line, index = text[index:end], end + 1
                        if (line.lstrip("\t") if tabs else line) == tag:
                            break
                heredocs = []
            continue
        if top == "squote":
            if char == "'":
                stack.pop()
                out.append("@")
            index += 1
            continue
        if top == "dquote":
            if char == "\\":
                index += 2
            elif char == '"':
                stack.pop()
                out.append(_expansion(text[quotes.pop() + 1:index]))
                index += 1
            elif text.startswith("$(", index) and not text.startswith("$((", index):
                stack.append("subst")
                out.append(" ; ")
                index += 2
            elif char == "`":
                stack.append("btick")
                out.append(" ; ")
                index += 1
            else:
                index += 1
            continue
        if char == "\\":
            out.append(" ")
            index += 2
        elif char == "#" and (index == 0 or text[index - 1] in " \t\n;|&("):
            end = text.find("\n", index)
            index = size if end < 0 else end
        elif char == "'" or text.startswith("$'", index):
            stack.append("squote")
            index += 1 if char == "'" else 2
        elif char == '"':
            stack.append("dquote")
            quotes.append(index)
            index += 1
        elif text.startswith("$((", index) or text.startswith("((", index):
            depth, end = 0, index + (1 if char == "$" else 0)
            while end < size:
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                if depth == 0:
                    break
                end += 1
            out.append("@")
            index = end + 1
        elif text.startswith("$(", index):
            stack.append("subst")
            out.append(" ; ")
            index += 2
        elif char == "`":
            if top == "btick":
                stack.pop()
            else:
                stack.append("btick")
            out.append(" ; ")
            index += 1
        elif char == "(" and top == "subst":
            stack.append("subst")
            out.append(" ( ")
            index += 1
        elif char == ")" and top == "subst":
            stack.pop()
            out.append(" ; ")
            index += 1
        elif text.startswith("${", index):
            end, depth = index + 2, 1
            while end < size and depth:
                if text[end] == "\\":
                    end += 2
                    continue
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            out.append(_expansion(text[index:end]))
            index = end
        else:
            heredoc = re.match(r"<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2", text[index:index + 80])
            if heredoc and not text.startswith("<<<", index):
                heredocs.append((heredoc.group(3), heredoc.group(1) == "-"))
                out.append(" ")
                index += heredoc.end()
            else:
                out.append(char)
                index += 1
    return "".join(out)


SHELL_KEYWORDS = set("if then else elif fi case esac for select while until do done in function time coproc".split())
SHELL_BUILTINS = set("alias bg bind break builtin caller cd command compgen complete compopt continue declare dirs "
                     "disown echo enable eval exec exit export false fc fg getopts hash help history jobs kill let "
                     "local logout mapfile popd printf pushd pwd read readarray readonly return set shift shopt "
                     "source suspend test times trap true type typeset ulimit umask unalias unset wait".split())
SHELL_SEPARATORS = re.compile(r"\|\||&&|;;|[|;&(){}!]|\b(?:then|do|else|if|elif|while|until|time)\b")


def shell_scripts():
    """{path: text} of the runtime shell scripts: *.sh, and extensionless files with a shell's #! line."""
    scripts = {}
    for path in sorted(SCRIPTS.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix in ("", ".sh"):
            text = path.read_bytes().decode("utf-8", "replace")
            if path.suffix or text.startswith("#!") and "sh" in text.split("\n", 1)[0]:
                scripts[path] = text
    return scripts


def _shell_commands(text):
    """The command word of each simple command in shell text, through wrappers and
    `command -v`: a literal, `$NAME` for one held in a variable, or @ for another
    quoted word."""
    for line in _skeleton(text).split("\n"):
        line = re.sub(r"=\([^()]*\)", "=@", line)  # an array value
        line = re.sub(r"(^|;;|\bin\b)\s*\(?[^\s()|;]+(\s*\|\s*[^\s()|;]+)*\s*\)", r"\1 ; ", line)  # case patterns
        for segment in SHELL_SEPARATORS.split(line):
            words = segment.split()
            while words and re.fullmatch(r"[A-Za-z_]\w*(\[[^]]*\])?\+?=.*|\d*[<>]+&?\S*", words[0]):
                words.pop(0)
            tool = _command(words) if words else None
            if tool:
                yield tool


SHELL_ASSIGNMENT = re.compile(r"(?m)^[ \t]*(?:(?:export|local|readonly|declare|typeset)(?:[ \t]+-\w+)*[ \t]+)?"
                              r"([A-Za-z_]\w*)=(.*)$")


def _shell_values(text):
    """{NAME: [tool, ...]} for each variable assigned in shell text: the tool each
    assignment names (a word, or ${OTHER:-word}), "" for `command -v`, whose tools the
    scan reads where it is, and None for anything else."""
    values = collections.defaultdict(list)
    for name, value in SHELL_ASSIGNMENT.findall(text):
        value = value.split(" #", 1)[0].strip()
        word = re.fullmatch(r'"?(?:\$\{[A-Za-z_]\w*:?-)?(/?[A-Za-z][\w./+-]*)\}?"?', value)
        values[name].append("" if re.match(r'"?\$\(\s*command -v ', value) else word.group(1) if word else None)
    return values


def shell_tools():
    """({tool: {file}}, {file: [NAME, ...]}) over the runtime shell scripts: the tools
    they run, and the variables a command is held in that the scan cannot read (one
    assigned anything but a tool, or not here at all: the caller's, or $@ in a wrapper)."""
    scripts = shell_scripts()
    functions = {name for text in scripts.values()
                 for name in re.findall(r"(?m)^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)", text)}
    tools, variables = collections.defaultdict(set), collections.defaultdict(set)
    for path, text in scripts.items():
        rel, values = path.relative_to(ROOT).as_posix(), _shell_values(text)
        for head in _shell_commands(text):
            variable = re.fullmatch(r"\$([A-Za-z_]\w*|[@*0-9])", head)
            if variable:
                held = values.get(variable.group(1), [None])
                if None in held:
                    variables[rel].add(head)
                    continue
                found = [tool for tool in held if tool]
            else:
                found = [head]
            for tool in found:
                if (TOOL.fullmatch(tool) and tool not in SHELL_KEYWORDS | SHELL_BUILTINS | functions
                        and not tool.endswith((".sh", ".py"))):
                    tools[tool].add(rel)
    return tools, {rel: sorted(names) for rel, names in variables.items()}


# Each tool core runs, by what provides it on Linux. "card" and "card-optional" come
# from pack_linux_system.NEEDS, which CONTRACT carries. "base" tools are on the computer
# before System tools (tests/fixtures/ubuntu-24.04-server-tools.json); "darwin" ones run
# only on a Mac; "user" ones core or the provider installs in user space; "refuses":
# the feature stops with a message without it; "hardware": only on hardware that ships
# it, and the probe skips it elsewhere; "operator": only on an operator's own
# workstation, to reach another installation (--host), never by the set-up computer;
# "desktop": a Linux desktop brings it, for a person who sits at its screen, and the
# command says what to do by hand without it.
TOOLS = {
    **{name: "base" for name in (
        "/bin/bash", "/bin/ps", "awk", "basename", "bash", "busctl", "cat", "chmod", "cksum", "comm",
        "cp", "curl", "cut", "date", "df", "dirname", "du", "find", "grep", "head", "hostname", "id", "journalctl",
        "ln", "locale", "md5sum", "mkdir", "mktemp", "mv", "od", "openssl", "pgrep", "ps", "python3",
        "readlink", "rm", "rmdir", "sed", "sha256sum", "sleep", "sort", "stat", "sysctl", "systemctl",
        "systemd-run", "tail", "tee", "timedatectl", "touch", "tr", "uname", "uptime", "wc", "/usr/bin/systemctl")},
    **{name: "darwin" for name in ("/bin/launchctl", "/usr/bin/last", "/usr/bin/open", "/usr/sbin/sysctl", "/usr/bin/plutil", "/usr/bin/xcode-select", "/usr/sbin/lsof", "gtimeout", "launchctl",
                                   "md5", "pagesize", "shasum", "sw_vers", "vm_stat")},
    **{name: "user" for name in ("claudron", "codex", "npm", "uv")},
    "bwrap": "refuses",
    "vcgencmd": "hardware",
    "ssh": "operator",
    "xdg-open": "desktop",
}
# Each caller of a card-optional tool, and the test that runs it without the tool.
WITHOUT = {"gh": {
    "claudlobby/_runtime_scripts/code-audit-sweep.sh": "tests/test_code_audit_sweep.py::test_without_gh_the_sweep_stops_and_says_why",
    "claudlobby/_runtime_scripts/issue-intake.py": "tests/test_linux_root_contract.py::test_issue_intake_without_gh_reads_as_a_failed_gh",
    "claudlobby/_runtime_scripts/public-write-guard.py": "tests/test_linux_root_contract.py::test_the_public_write_guard_without_gh_reads_visibility_unknown",
    "claudlobby/composer.py": "tests/test_linux_root_contract.py::test_composition_without_gh_leaves_out_its_credential_helper",
    "claudlobby/delivery.py": "tests/test_linux_root_contract.py::test_the_delivery_check_without_gh_says_it_could_not_list",
    "claudlobby/github_window.py": "tests/test_github_window.py::test_what_stands_in_the_way_is_said_before_github",
    "claudlobby/key_checks.py": "tests/test_key_checks.py::test_without_gh_no_sign_in_is_checked_and_the_keys_still_are",
    "claudlobby/review_queries.py": "tests/test_linux_root_contract.py::test_pr_outcomes_without_gh_read_unknown",
}}
# Each "operator" tool and the files that run it: the client side of an operator's
# --host command. Without it that command says SSH is unavailable.
OPERATOR = {"ssh": {"claudlobby/remote_operator.py"}}
# Each required seed that no tool names, and where core uses it.
CONSUMERS = {"python3-venv": ("claudlobby/git_update.py", '"-m", "venv"'),
             "ca-certificates": ("claudlobby/bootstrap.py", '"https://github.com/')}
# Command calls whose command the scan cannot read, by file: the standard library's
# and the wrappers' (a function that runs a command one of its arguments holds).
# Exact, so a change either way updates it: a new one says what it runs by making
# its command readable (a literal or a module constant), or is counted here with
# the tool it runs classified above.
UNRESOLVED = {
    "claudlobby/_runtime_scripts/bot-subreaper.py": 1, "claudlobby/_runtime_scripts/compact-guard.py": 2,
    # the server's own command, from the composed entry: npx, uvx, node, its global
    # binary or a uv copy's Python, or (with --wrapper) the wrapper script
    "claudlobby/_runtime_scripts/connector-launch.py": 1,
    # the mint CLI, and the server command the launcher hands it (#3399, 1e),
    # node on its copy or npx: at the one-shot exec and at each of spawn_child's
    # three callers, which pass it down
    "claudlobby/_runtime_scripts/github-app-mcp-wrapper.py": 5,
    # the page browser itself, in its locked-in service
    "claudlobby/_runtime_scripts/page-browser.py": 1,
    "claudlobby/_runtime_scripts/heavy-slot-managed.py": 4, "claudlobby/_runtime_scripts/heavy-slot.py": 3,
    "claudlobby/bootstrap.py": 1,
    "claudlobby/canary.py": 2,  # the canary installation's own Claudlobby launcher, not a tool root installs
    "claudlobby/commands/host_github_app.py": 2,
    "claudlobby/commands/host_owner.py": 1, "claudlobby/commands/host_owner_setup.py": 5,
    "claudlobby/commands/runtime_read.py": 1, "claudlobby/commands/setup.py": 1, "claudlobby/composer.py": 1,
    "claudlobby/conformance.py": 1, "claudlobby/doctor.py": 1,
    "claudlobby/fleet_pulse.py": 1, "claudlobby/fleet_reload.py": 1,
    # plan runs the installed environment's Python for inspection, and _something_to_do for its look; _head runs the
    # Git command that installation.py's checkout check hands it, and _changed_switches the candidate's Python, twice.
    # The retained quiet reader now passes the adapter's systemctl or launchctl command to _run_local.
    # _installed_notice uses the installed environment's Python for a read-only enrollment check.
    "claudlobby/git_update.py": 10,
    # gh, as the bot's wrapper found it, and the installed plane-emit.sh and public-write-guard.sh
    "claudlobby/github_signature.py": 4,
    "claudlobby/host_update_operations.py": 1, "claudlobby/infra/spec.py": 2,
    "claudlobby/standalone/supervisor_launchd.py": 1,  # sysctl for the boot ID, selected by SYSCTL_BIN or which
    # inspection reads through the same Git supplied by the card; the setup waiter starts the early pass of a finish
    # with the launcher's own host Python, on the launcher itself, as it starts its status read
    "claudlobby/standalone/installation.py": 9,
    # openssl, found on a fixed search path, and gh, as check_fleet is handed it
    "claudlobby/key_checks.py": 2,
    "claudlobby/mcp_packages.py": 1,
    # the root steps of `host owner connect`, through sudo and timeout, and its looks: systemctl, install, rm and
    # loginctl, which systemd and coreutils bring, and tailscale, which the command refuses to start without; and a
    # card's look whether sudo would ask this account for a password, where a computer without sudo gives no answer
    "claudlobby/owner_address.py": 3,
    # git, on Linux through util-linux's prlimit, and systemd-run with the page browser's service
    "claudlobby/page_picture.py": 2,
    "claudlobby/plane/owner_ingress.py": 1,
    # Claude's own staged program: the sign-in, and the one question that tries the new one
    "claudlobby/plane/provider_signin.py": 2,
    "claudlobby/plane/sampler.py": 1,
    # the installed environment's own Python, on Claudlobby's launcher: `fleet start`
    "claudlobby/plane/team_running.py": 1,
    # this Python on the scan's own file, and git, found on the absolute entries of PATH
    "claudlobby/project_folder.py": 1, "claudlobby/project_folder_scan.py": 4, "claudlobby/project_result.py": 1,
    "claudlobby/repo_pull_operations.py": 1,
    "claudlobby/setup_observations.py": 1,
    "claudlobby/standalone/pane_send.py": 2,  # selected tmux binary for exact pane calls and session listing
    "claudlobby/vault_key_files.py": 1,  # git, found the same way as the folder scan finds it
    "claudlobby/validator.py": 1,  # a declared tool's name, looked up on this computer and never run
}
# Shell commands held in a variable the scan cannot read (one assigned anything but
# a tool, or set elsewhere: the caller's, or $@ in a wrapper), by script. Exact, as
# above. A quoted word that is not one variable alone is not read at all.
SHELL_VARIABLES = {
    # The sweep runs the Python already bound by the installed launcher to verify
    # the publication. $2 and $name are operands of negated [[ tests.
    "claudlobby/_runtime_scripts/cli-context.sh": ["$2", "$CLAUDLOBBY_NATIVE_PYTHON", "$name"],
    # $JQ, in two guards: jq, or the Python that they already run.
    "claudlobby/_runtime_scripts/credential-echo-guard.sh": ["$JQ"],
    "claudlobby/_runtime_scripts/fleet-pulse.sh": ["$_summary_tmp", "$limit_marker"],
    # $_gh: the gh the bot's wrapper found, run when the signer fails.
    "claudlobby/_runtime_scripts/gh-post.sh": ["$_gh"],
    "claudlobby/_runtime_scripts/git-credential-github-app": ["$dep"],
    "claudlobby/_runtime_scripts/keepalive-all.sh": ["$KEEPALIVE"],
    "claudlobby/_runtime_scripts/keepalive.sh": ["$pidf"],
    "claudlobby/_runtime_scripts/lib-common.sh": [
        "$@", "$CLAUDLOBBY_CLI", "$_NATIVE_ADMISSION_PYTHON", "$_TMUX_BIN", "$bin", "$claude_bin",
        "$fd",  # job_observation redirects printf to this numeric file descriptor.
        "$notify_fn", "$p", "$profile", "$py", "$python"],
    "claudlobby/_runtime_scripts/log-rotate-fleet.sh": ["$ROTATE"],
    "claudlobby/_runtime_scripts/mint-github-token.sh": ["$HELPER"],
    "claudlobby/_runtime_scripts/notify-behind.sh": ["$CLAUDLOBBY_CLI"],
    "claudlobby/_runtime_scripts/plane-daemon.sh": ["$CLAUDLOBBY_CLI"],
    "claudlobby/_runtime_scripts/plane-expire.sh": ["$CLAUDLOBBY_CLI"],
    "claudlobby/_runtime_scripts/plane-prune.sh": ["$CLAUDLOBBY_CLI"],
    "claudlobby/_runtime_scripts/plane-view.sh": ["$CLAUDLOBBY_CLI"],
    "claudlobby/_runtime_scripts/reconcile-fleet.sh": ["$_TMUX_BIN"],
    "claudlobby/_runtime_scripts/reload-fleet.sh": ["$@", "$CLAUDLOBBY_CLI", "$_claude"],
    "claudlobby/_runtime_scripts/runtime-admission.sh": ["$CLAUDLOBBY_CLI", "$_NATIVE_ADMISSION_PYTHON"],
    "claudlobby/_runtime_scripts/setup-github-app.sh": ["$MINT", "$dep"],
    "claudlobby/_runtime_scripts/signal-guard.sh": ["$JQ"],
    # _sb_load_env runs the admitted Python and its fixed reader via $@.
    # $HOME is the first tier argument and $BOT_ENV_FILE the output redirect.
    "claudlobby/_runtime_scripts/start-bot.sh": [
        "$@", "$BOT_ENV_FILE", "$CLAUDE", "$CLAUDLOBBY_CLI", "$HOME", "$_NATIVE_ADMISSION_PYTHON"],
    # $@: _svc_noted_start runs its caller's start call; WRAPPERS reads that call where it is made.
    "claudlobby/_runtime_scripts/supervisor.sh": ["$@", "$before_action", "$cli", "$launchctl_command", "$logger"],
    "claudlobby/_runtime_scripts/update-claude-code.sh": ["$CLAUDLOBBY_CLI", "$_npm"],
    "claudlobby/_runtime_scripts/update-siblings.sh": ["$CLAUDLOBBY_CLI"],
}
NEW_TOOL = ("If Claudlobby needs this on Linux and only root can install it, add its package to SEEDS. "
            "That changes the contract: a required root change.")


@pytest.fixture(scope="module")
def runtime_tools():
    tools, unresolved = python_tools()
    shell, variables = shell_tools()
    for tool, files in shell.items():
        tools[tool] |= files
    return tools, unresolved, variables


@pytest.mark.pin("the tools Claudlobby runs", steps="TOOLS in tests/test_linux_root_contract.py")
def test_every_tool_core_runs_is_classified(runtime_tools):
    tools, _, _ = runtime_tools
    classes = {**TOOLS, **{tool: "card" for tool in pack.NEEDS["card"]},
               **{tool: "card-optional" for tool in pack.NEEDS["card-optional"]}}
    unclassified = {tool: sorted(files)[:3] for tool, files in tools.items() if tool not in classes}
    assert not unclassified, f"unclassified tools {unclassified}. {NEW_TOOL}"
    assert not set(TOOLS) & set(classes) - set(TOOLS), "a tool is in TOOLS and in NEEDS"
    assert set(classes) == set(tools), f"classified but no longer run: {sorted(set(classes) - set(tools))}"


def test_the_card_installs_each_tool_core_needs_from_it():
    definitions, values = pack._namespace(current())
    seeds, optional = ast.literal_eval(values["SEEDS"]), ast.literal_eval(values["OPTIONAL"])
    required = [seed for seed in seeds if seed not in optional]
    assert set(pack.NEEDS["card"].values()) <= set(required)
    assert set(pack.NEEDS["card-optional"].values()) <= set(optional)
    for seed in set(required) - set(pack.NEEDS["card"].values()):
        path, needle = CONSUMERS[seed]  # each required seed has a consumer
        assert needle in (ROOT / path).read_text(), seed
    assert not set(TOOLS) & {*pack.NEEDS["card"], *pack.NEEDS["card-optional"]}


def test_base_tools_are_on_a_default_ubuntu_server():
    provided = {tool for packages in BASE.values() if isinstance(packages, dict)
                for tools in packages.values() for tool in tools}
    assert {name.rsplit("/", 1)[-1] for name, kind in TOOLS.items() if kind == "base"} <= provided


def test_each_caller_of_an_optional_tool_has_a_test_without_it(runtime_tools):
    tools, _, _ = runtime_tools
    assert set(WITHOUT) == set(pack.NEEDS["card-optional"])
    for tool, callers in WITHOUT.items():
        assert set(callers) == tools[tool], f"each {tool} caller needs a test that runs it without {tool}"
        for node in callers.values():
            path, name = node.split("::")
            assert re.search(rf"(?m)^\s*def {name}\(", (ROOT / path).read_text()), node


def test_operator_tools_run_only_from_the_operators_own_commands(runtime_tools):
    """An operator tool the set-up computer's own core started running would need a
    class for that computer instead."""
    tools, _, _ = runtime_tools
    assert {tool for tool, kind in TOOLS.items() if kind == "operator"} == set(OPERATOR)
    for tool, files in OPERATOR.items():
        assert tools[tool] == files, f"{tool} now also runs from {sorted(tools[tool] - files)}: classify it again"


@pytest.mark.pin("the commands the Linux scan cannot read", steps="the comments above UNRESOLVED and SHELL_VARIABLES in tests/test_linux_root_contract.py")
def test_the_commands_the_scan_cannot_read_are_exactly_these(runtime_tools):
    _, unresolved, variables = runtime_tools
    moved = {path: (UNRESOLVED.get(path, 0), unresolved.get(path, 0)) for path in {*UNRESOLVED, *unresolved}
             if UNRESOLVED.get(path, 0) != unresolved.get(path, 0)}
    assert not moved, f"calls whose command the scan cannot read, (listed, found): {moved}. {NEW_TOOL}"
    assert variables == SHELL_VARIABLES, f"shell commands held in a variable the scan cannot read moved. {NEW_TOOL}"


def test_the_scan_reads_constants_wrappers_and_shell_defaults():
    """What the scan sees through: a module constant, a local list, list + list, a
    command wrapper, a for loop over argvs, a function that runs its argument, command
    -v, ${NAME:-tool}, a variable it names, a relative import, and a heredoc it skips."""
    tree = ast.parse('SQLITE = "/usr/bin/sqlite3"\n'
                     'def f(extra):\n    argv = ["curl", "-s"] + extra\n    subprocess.run(argv)\n'
                     '    subprocess.run([SQLITE, "x"])\n    subprocess.run(["timeout", "60", "gh", "api"])\n'
                     '    for argv in (["jq", "."], ["tmux", "ls"]):\n        subprocess.run(argv)\n')
    module = _assignments(ast.Module(body=[tree.body[0]], type_ignores=[]))
    local = _assignments(tree.body[1])
    calls = [node.args[0] for node in ast.walk(tree.body[1]) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute)]
    # A name bound more than once reads as each of its values.
    assert {_command(argv) for call in calls for argv in _argvs(call, [local, module])} == {
        "/usr/bin/sqlite3", "curl", "gh", "jq", "tmux"}
    sources = {("m", "m.py"): ast.parse(
        'def _sh(argv, timeout=5):\n    return subprocess.run(argv, timeout=timeout)\n'
        'def _go(command):\n    return _sh(command)\n'
        'def f(name):\n    _go(["rsync", name])\n')}  # f runs rsync, not its argument
    assert _wrappers(sources) == {("m", "_sh"): 0, ("m", "_go"): 0}
    # A call through a relative import reaches the function in the module it names.
    resolve = _resolver(ast.parse("from . import tool_resolve\nfrom .shells import run\n"), "claudlobby/plane/x.py")
    assert [resolve(ast.parse(call).body[0].value, "claudlobby.plane.x") for call in ("tool_resolve.f()", "run()")] == [
        ("claudlobby.plane.tool_resolve", "f"), ("claudlobby.plane.shells", "run")]
    text = ('CURL="$(command -v curl 2>/dev/null)"\n${TMUX_BIN:-tmux} ls\npython3 - <<\'EOF\'\nimport os\nEOF\n'
            'x=$(printf "%s" "$y" | with_timeout 5 jq -r .a)\n"$CLI" run\n')
    assert set(_shell_commands(text)) - {"@"} == {"curl", "tmux", "python3", "printf", "jq", "$CLI"}


# The callers of gh, each run without it.

@pytest.fixture
def no_gh(tmp_path, monkeypatch):
    from claudlobby import tool_resolve

    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(tool_resolve, "PROGRAM_FOLDERS", str(empty))
    return empty


def test_the_delivery_check_without_gh_says_it_could_not_list(no_gh):
    from claudlobby import delivery
    assert delivery._open_prs("example/repo") == ([], "open PRs could not be listed")


def test_composition_without_gh_leaves_out_its_credential_helper(no_gh):
    from claudlobby import composer
    composer._resolve_gh_executable.cache_clear()
    try:
        assert composer._resolve_gh_executable() is None
    finally:
        composer._resolve_gh_executable.cache_clear()


def test_pr_outcomes_without_gh_read_unknown(no_gh):
    from claudlobby import review_queries
    url = "https://github.com/example/repo/pull/7"
    assert [row["state"] for row in review_queries.fetch_pr_outcomes([url])] == ["unknown"]


def test_issue_intake_without_gh_reads_as_a_failed_gh(no_gh):
    assert load_lib_module("issue-intake").gh("api", "user") == (127, "")


def test_the_public_write_guard_without_gh_reads_visibility_unknown(no_gh):
    assert load_lib_module("public-write-guard")._live_visibility("example", "repo") == "unknown"


# What root writes that names core.

def test_the_relay_target_is_where_core_binds_its_owner_socket():
    """The relay's target (the leaf's RELAY_TAIL) is the owner socket core's setup binds:
    the browser installation's data root, then state/owner/owner.sock."""
    _, values = pack._namespace(current())
    tail = ast.literal_eval(values["RELAY_TAIL"])
    from claudlobby.commands.owner_setup_consent import BROWSER_FAMILY
    setup = (ROOT / "claudlobby/commands/host_owner_setup.py").read_text()
    assert tail == "/" + BROWSER_FAMILY + "/data/state/owner/owner.sock"
    sockets = re.findall(r'args\.socket = paths\.root / "([^"]+)"', setup)
    assert sockets and set(sockets) == {"state/owner/owner.sock"}
    for path in (ROOT / "claudlobby").rglob("*"):
        if path.is_file() and path.suffix in (".py", ".sh"):
            for found in re.findall(r"claudlobby-browser/data/state/\w+/owner\.sock", path.read_text()):
                assert "/" + BROWSER_FAMILY + "/" + found.split("claudlobby-browser/", 1)[1] == tail, path


def test_core_refuses_the_command_the_retired_entry_unit_runs(monkeypatch):
    """The sealed leaf still holds the read entry's unit, so a computer that finished root setup is
    asked for nothing. Core no longer has the command the unit runs: it refuses before any dispatch."""
    from claudlobby.__main__ import main
    from claudlobby.commands import _host_owner_parsers
    from claudlobby.commands.owner_setup_consent import BROWSER_FAMILY
    namespace = {}
    exec(compile(current()["workspace_trial_units.py"], "<the leaf's trial units>", "exec"), namespace)
    units = namespace["unit_plan"]({"uid": 1001, "gid": 1001, "home": "/home/claudlobby"})
    (line,) = [line for line in units[namespace["ENTRY"] + ".service"].decode().splitlines()
               if line.startswith("ExecStart=")]
    argv = shlex.split(line.removeprefix("ExecStart="))
    assert argv[0] == "/home/claudlobby/" + BROWSER_FAMILY + "/install/bin/claudlobby"
    seen = []
    monkeypatch.setattr(_host_owner_parsers, "_dispatch", lambda args: seen.append(args) or 0)
    assert argv[1:4] == ["host", "owner", "serve-workspace-read-entry"]
    with pytest.raises(SystemExit) as refused:
        main(argv[1:])
    assert refused.value.code == 2 and not seen
