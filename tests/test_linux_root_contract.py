"""What this revision needs from root, and the ledger of earlier System tools leaves that
already leave it (claudlobby/preinstall/linux_system_ledger.py).

host-install-v1.sh answers update-status's `system` as `optional` when root's settled
note names a leaf the ledger lists. These tests keep that honest: the ledger is bound
to the leaf, CONTRACT is computed from the leaf's own code, each entry is recomputed
from its leaf in history, the packer refuses to call a change optional on its own,
every root effect is classified, and every tool core runs is classified, so a new
need of root fails here until someone says what provides it.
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


# H1: the ledger is bound to the leaf.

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


# H2: CONTRACT is computed from the leaf's own code.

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


# F7: each entry is recomputed from its leaf in history.

def _history():
    """{sha256: bytes} of every committed linux-system-v1.sh; None without history."""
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


def test_every_entry_is_recomputed_from_its_own_leaf():
    """Each listed leaf is in history; its own code gives this CONTRACT; its reason names
    every effect-path definition that changed on the way to the next newer leaf (the
    packer's rule); and it writes its settled note as this leaf does, so the status
    script reads its notes. An entry that cannot be recomputed must be dropped."""
    value, history = ledger(), _history()
    newer = current()
    settle = pack._shape(pack._namespace(newer)[0]["settle"])
    assert value["SUFFICIENT"], "the seeded entries are gone: say why in the ledger's own PR"
    for leaf, (contract, reason) in value["SUFFICIENT"].items():
        assert leaf in history, f"ledger entry {leaf[:8]} is not a committed leaf: drop it"
        sources = pack.leaf_sources(history[leaf])
        assert pack.contract(sources) == contract == value["CONTRACT"], leaf[:8]
        assert pack.unnamed(reason, pack.changed_effect_path(sources, newer)) == [], leaf[:8]
        assert pack._shape(pack._namespace(sources)[0]["settle"]) == settle, f"{leaf[:8]} writes its settled note another way"
        newer = sources


# The packer classifies each leaf change; it never calls one optional on its own.

def _changed(old, new, name="linux_system_payload.py", sources=None):
    sources = dict(sources or current())
    assert old in sources[name], old
    sources[name] = sources[name].replace(old, new, 1)
    return sources


OPTIONAL_SEED = ('SEEDS = ("git", "python3-venv", "ca-certificates", "tmux", "jq", "gh")\n',
                 'SEEDS = ("git", "python3-venv", "ca-certificates", "tmux", "jq", "gh", "bubblewrap")\n')
OPTIONAL_LIST = ('OPTIONAL = ("gh",)\n', 'OPTIONAL = ("gh", "bubblewrap")\n')


def _optional_only():
    return _changed(*OPTIONAL_LIST, sources=_changed(*OPTIONAL_SEED))


def test_an_unchanged_leaf_leaves_the_ledger_as_it_is():
    leaf = LEAF_PATH.read_bytes()
    assert pack.classify(ledger(), leaf, leaf) == (ledger(), "the leaf is unchanged, and so is the ledger")


def test_a_leaf_change_must_be_classified():
    with pytest.raises(pack.PackRefused, match="--optional REASON or --required"):
        pack.classify(ledger(), LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()))


def test_an_optional_change_adds_the_previous_leaf_first():
    before, after = LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only())
    updated, _ = pack.classify(ledger(), before, after, optional="bubblewrap as an OPTIONAL seed")
    old = hashlib.sha256(before).hexdigest()
    assert updated["LEAF"] == hashlib.sha256(after).hexdigest() and updated["CONTRACT"] == ledger()["CONTRACT"]
    assert list(updated["SUFFICIENT"]) == [old, *ledger()["SUFFICIENT"]]
    assert updated["SUFFICIENT"][old] == (ledger()["CONTRACT"], "bubblewrap as an OPTIONAL seed")


def test_required_empties_the_ledger():
    updated, _ = pack.classify(ledger(), LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()), required=True)
    assert updated["SUFFICIENT"] == {} and updated["CONTRACT"] == ledger()["CONTRACT"]


def test_code_on_the_effect_path_must_be_named_to_be_optional():
    """Required by default: a change the worker can reach is optional only when the
    reason names each definition that changed."""
    after = pack.render_leaf(_changed('require(len(rows) <= 64 and', 'require(len(rows) <= 65 and'))
    with pytest.raises(pack.PackRefused, match="effect path changed: package_plan"):
        pack.classify(ledger(), LEAF_PATH.read_bytes(), after, optional="a larger plan")
    updated, _ = pack.classify(ledger(), LEAF_PATH.read_bytes(), after, optional="a larger plan: package_plan")
    assert len(updated["SUFFICIENT"]) == len(ledger()["SUFFICIENT"]) + 1


def test_a_full_ledger_drops_its_oldest_entry():
    value = ledger()
    full = {**value, "SUFFICIENT": {format(n, "064x"): (value["CONTRACT"], "x") for n in range(pack.LEDGER_ENTRIES)}}
    updated, message = pack.classify(full, LEAF_PATH.read_bytes(), pack.render_leaf(_optional_only()), optional="y")
    assert len(updated["SUFFICIENT"]) == pack.LEDGER_ENTRIES and format(pack.LEDGER_ENTRIES - 1, "064x") not in updated["SUFFICIENT"]
    assert "oldest dropped" in message


def test_a_ledger_for_another_leaf_is_refused():
    with pytest.raises(pack.PackRefused, match="restore both"):
        pack.classify({**ledger(), "LEAF": "0" * 64}, LEAF_PATH.read_bytes(), LEAF_PATH.read_bytes())


# Each change of these is required: CONTRACT changes, so the ledger empties by itself
# and --optional is refused. The case name says what it catches.
REQUIRED = {
    "a_new_required_seed": OPTIONAL_SEED,
    "a_package_version_floor": ("OPTIONAL = (\"gh\",)\n", "OPTIONAL = (\"gh\",)\nFLOORS = {\"tmux\": \"3.4\"}\n"),
    "a_new_root_effect": ('                require(native(["/usr/bin/loginctl", "enable-linger"',
                          '                native(["/usr/sbin/sysctl", "--system"], effect=True)\n'
                          '                require(native(["/usr/bin/loginctl", "enable-linger"'),
    "a_new_root_file": ("def relay_activate(selection, planned):\n",
                        "def limits():\n    write_file(Path(\"/etc/sysctl.d/90-claudlobby.conf\"), b\"\", 0o644)\n\n\n"
                        "def relay_activate(selection, planned):\n"),
    "a_tighter_account_check": ('    require(account.pw_shell == "/bin/bash", "team_account_shell")\n',
                                '    require(account.pw_shell == "/bin/bash" and not account.pw_gecos, "team_account_shell")\n'),
    "another_useradd_option": ('"--key", "HOME_MODE=0700"', '"--key", "HOME_MODE=0750"'),
    "the_relay_socket_mode": ('"SocketMode=0600\\n', '"SocketMode=0660\\n'),
    "a_looser_relay_check": ("and info.st_gid == 0\n", "\n"),
    "the_relay_target": ('RELAY_TAIL = "/.local/share/claudlobby-browser/data/state/owner/owner.sock"',
                         'RELAY_TAIL = "/.local/share/claudlobby-browser/data/state/plane/owner.sock"'),
    "the_lingering_effect": ('"/usr/bin/loginctl", "enable-linger"', '"/usr/bin/loginctl", "enable-linger", "--now"'),
}


@pytest.mark.parametrize("case", sorted(REQUIRED))
def test_a_change_to_what_core_relies_on_empties_the_ledger(case):
    after = pack.render_leaf(_changed(*REQUIRED[case]))
    updated, message = pack.classify(ledger(), LEAF_PATH.read_bytes(), after)
    assert updated["SUFFICIENT"] == {} and message.startswith("required root change")
    with pytest.raises(pack.PackRefused, match="required root change"):
        pack.classify(ledger(), LEAF_PATH.read_bytes(), after, optional="any reason")


def test_a_tool_core_now_needs_empties_the_ledger_with_no_leaf_change(monkeypatch):
    """F1: gh moving from optional to required changes CONTRACT on its own."""
    monkeypatch.setattr(pack, "NEEDS", {"card": {**pack.NEEDS["card"], "gh": "gh"}, "card-optional": {}})
    leaf = LEAF_PATH.read_bytes()
    updated, message = pack.classify(ledger(), leaf, leaf)
    assert updated["SUFFICIENT"] == {} and message.startswith("required root change")


# H3: every root door and proposal section is classified.

LASTING = {"account", "packages", "linger", "relay", "trial"}
DOORS = {
    ("private_worker", "/usr/sbin/useradd"): "account",
    ("private_worker", "/usr/bin/apt-get"): "packages",  # install, and index-refresh's update
    ("private_worker", "/usr/bin/loginctl"): "linger",
    ("relay_activate", "/usr/bin/systemctl"): "relay",
    ("trial_control", "/usr/bin/systemctl"): "trial",
    ("execute", "/usr/bin/systemd-run"): "worker",  # the transient worker unit, gone when it ends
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
            "login": "account", "disclosure": None}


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
    assert keys == set(SECTIONS)


# H4: every tool core runs is classified, so a new need of root fails here.

# Calls whose first argument is a command, found through their imports.
EXEC_SUFFIXES = ("v", "ve", "vp", "vpe", "l", "le", "lp", "lpe")
COMMAND_CALLS = {("subprocess", name) for name in ("run", "Popen", "call", "check_call", "check_output")} | {
    ("asyncio", "create_subprocess_exec"), ("shutil", "which"), ("pty", "spawn"), ("os", "posix_spawn"),
    ("os", "posix_spawnp")} | {("os", "exec" + suffix) for suffix in EXEC_SUFFIXES}
SHELL_CALLS = {("subprocess", "getoutput"), ("subprocess", "getstatusoutput"), ("os", "system"), ("os", "popen"),
               ("asyncio", "create_subprocess_shell")}
SPAWN_CALLS = {("os", "spawn" + suffix) for suffix in EXEC_SUFFIXES}
# Other callables that take a command first: counted when given an argv literal.
LIKELY = {"run", "Popen", "check_output", "check_call", "call", "which", "_sh", "_run", "create_subprocess_exec"}
# Tools that run the command after their options (and, for some, one argument).
WRAPPERS = {"timeout": 1, "flock": 1, "with_timeout": 1, "setsid": 0, "nice": 0, "env": 0, "stdbuf": 0,
            "nohup": 0, "command": 0, "exec": 0, "xargs": 0}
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


def python_tools():
    """({tool: {file}}, {file: calls whose command cannot be read}) over claudlobby/**/*.py,
    the root card's own sources aside."""
    tools, unresolved = collections.defaultdict(set), collections.Counter()
    for path in sorted((ROOT / "claudlobby").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("claudlobby/preinstall/"):
            continue
        tree = ast.parse(path.read_text())
        aliases, imported = {}, {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update((alias.asname or alias.name, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported.update((alias.asname or alias.name, (node.module, alias.name)) for alias in node.names)
        module = _assignments(ast.Module(body=[node for node in tree.body if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))], type_ignores=[]))
        enclosing = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local = _assignments(node)
                for item in ast.walk(node):
                    enclosing.setdefault(id(item), local)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if isinstance(function, ast.Attribute):
                owner = aliases.get(function.value.id, function.value.id) if isinstance(function.value, ast.Name) else ""
                key, name = (owner, function.attr), function.attr
            elif isinstance(function, ast.Name):
                key, name = imported.get(function.id, ("", function.id)), function.id
            else:
                continue
            known = key in COMMAND_CALLS or key in SHELL_CALLS or key in SPAWN_CALLS
            index = 1 if key in SPAWN_CALLS else 0
            argument = node.args[index] if len(node.args) > index else next(
                (keyword.value for keyword in node.keywords if keyword.arg in ("args", "cmd", "argv", "command")), None)
            if not known and not (name in LIKELY and (name == "which" or isinstance(argument, (ast.List, ast.Tuple)))):
                continue  # another kind of run or call: only an argv literal says it runs a command
            shell = key in SHELL_CALLS or any(keyword.arg == "shell" and isinstance(keyword.value, ast.Constant)
                                              and keyword.value.value for keyword in node.keywords)
            argvs = _argvs(argument, [enclosing.get(id(node), {}), module])
            found = [_command(argv[0].split() if shell and argv[0] else argv) for argv in argvs or []]
            for tool in found:
                if tool is not None and tool != sys.executable and TOOL.fullmatch(tool):
                    tools[tool].add(rel)
            if known and (argvs is None or any(tool is None or not TOOL.fullmatch(tool) for tool in found)):
                unresolved[rel] += 1
    return tools, unresolved


def _skeleton(text):
    """Shell text with quoted text and comments blanked (a quoted word reads @), heredoc
    bodies and arithmetic dropped, command substitutions kept as code, and
    ${NAME:-word} read as its word."""
    out, index, size, stack, heredocs = [], 0, len(text), ["code"], []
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
                out.append("@")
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
            default = re.fullmatch(r"[A-Za-z_]\w*:?-([A-Za-z][\w./-]*)", text[index + 2:end - 1])
            out.append(default.group(1) if default else "@")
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
    """The literal command words of shell text, through wrappers and `command -v`."""
    for line in _skeleton(text).split("\n"):
        line = re.sub(r"=\([^()]*\)", "=@", line)  # an array value
        line = re.sub(r"(^|;;|\bin\b)\s*\(?[^\s()|;]+(\s*\|\s*[^\s()|;]+)*\s*\)", r"\1 ; ", line)  # case patterns
        for segment in SHELL_SEPARATORS.split(line):
            words = segment.split()
            while words and re.fullmatch(r"[A-Za-z_]\w*(\[[^]]*\])?\+?=.*|\d*[<>]+&?\S*", words[0]):
                words.pop(0)
            tool = _command(words) if words else None
            if tool and TOOL.fullmatch(tool):
                yield tool


def shell_tools():
    """{tool: {file}} over the runtime shell scripts. A command held in a variable is
    not read: nearly all are this repository's own scripts."""
    scripts = shell_scripts()
    functions = {name for text in scripts.values()
                 for name in re.findall(r"(?m)^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)", text)}
    tools = collections.defaultdict(set)
    for path, text in scripts.items():
        for tool in _shell_commands(text):
            if tool not in SHELL_KEYWORDS | SHELL_BUILTINS | functions and not tool.endswith((".sh", ".py")):
                tools[tool].add(path.relative_to(ROOT).as_posix())
    return tools


# Each tool core runs, by what provides it on Linux. "card" and "card-optional" come
# from pack_linux_system.NEEDS, which CONTRACT carries. "base" tools are on the computer
# before System tools (tests/fixtures/ubuntu-24.04-server-tools.json); "darwin" ones run
# only on a Mac; "user" ones core or the provider installs in user space; "refuses":
# the feature stops with a message without it; "hardware": only on hardware that ships
# it, and the probe skips it elsewhere.
TOOLS = {
    **{name: "base" for name in (
        "/bin/bash", "/bin/ps", "awk", "base64", "basename", "bash", "busctl", "cat", "chmod", "cksum", "cmp", "comm",
        "cp", "curl", "cut", "date", "df", "dirname", "du", "find", "grep", "head", "hostname", "id", "journalctl",
        "ln", "locale", "ls", "md5sum", "mkdir", "mktemp", "mv", "od", "openssl", "pgrep", "ps", "python3",
        "readlink", "rm", "rmdir", "sed", "seq", "sha256sum", "sleep", "sort", "stat", "sysctl", "systemctl",
        "systemd-run", "tail", "tailscale", "tee", "touch", "tr", "uname", "uniq", "uptime", "wc")},
    **{name: "darwin" for name in ("/bin/launchctl", "/usr/bin/plutil", "/usr/sbin/lsof", "gtimeout", "launchctl",
                                   "md5", "open", "pagesize", "shasum", "sw_vers", "vm_stat")},
    **{name: "user" for name in ("claude", "claudron", "npm", "npx", "uv")},
    "bwrap": "refuses", "xdg-open": "refuses",
    "vcgencmd": "hardware",
}
# Each caller of a card-optional tool, and the test that runs it without the tool.
WITHOUT = {"gh": {
    "claudlobby/_runtime_scripts/code-audit-sweep.sh": "tests/test_code_audit_sweep.py::test_without_gh_the_sweep_stops_and_says_why",
    "claudlobby/_runtime_scripts/issue-intake.py": "tests/test_linux_root_contract.py::test_issue_intake_without_gh_reads_as_a_failed_gh",
    "claudlobby/_runtime_scripts/public-write-guard.py": "tests/test_linux_root_contract.py::test_the_public_write_guard_without_gh_reads_visibility_unknown",
    "claudlobby/composer.py": "tests/test_linux_root_contract.py::test_composition_without_gh_leaves_out_its_credential_helper",
    "claudlobby/delivery.py": "tests/test_linux_root_contract.py::test_the_delivery_check_without_gh_says_it_could_not_list",
    "claudlobby/review_queries.py": "tests/test_linux_root_contract.py::test_pr_outcomes_without_gh_read_unknown",
}}
# Each required seed that no tool names, and where core uses it.
CONSUMERS = {"python3-venv": ("claudlobby/git_update.py", '"-m", "venv"'),
             "ca-certificates": ("claudlobby/bootstrap.py", '"https://github.com/')}
# Calls whose command the scan cannot read, by file: grandfathered at these counts.
# A new one fails; say what it runs by making its command readable (a literal or a
# module constant), or raise the count here with the tool it runs classified above.
UNRESOLVED = {
    "claudlobby/_runtime_scripts/bot-subreaper.py": 1, "claudlobby/_runtime_scripts/compact-guard.py": 2,
    "claudlobby/_runtime_scripts/github-app-mcp-wrapper.py": 2, "claudlobby/_runtime_scripts/heavy-slot-managed.py": 4,
    "claudlobby/_runtime_scripts/heavy-slot.py": 3, "claudlobby/bootstrap.py": 1, "claudlobby/claudron_compat.py": 1,
    "claudlobby/commands/core.py": 1, "claudlobby/commands/host_github_app.py": 1, "claudlobby/commands/host_owner.py": 1,
    "claudlobby/commands/host_owner_setup.py": 2, "claudlobby/commands/lessons_migrate.py": 1,
    "claudlobby/commands/plane.py": 2, "claudlobby/commands/runtime_read.py": 1, "claudlobby/commands/setup.py": 1,
    "claudlobby/composer.py": 2, "claudlobby/conformance.py": 1, "claudlobby/credential_check.py": 1,
    "claudlobby/delivery.py": 1, "claudlobby/doctor.py": 1, "claudlobby/fleet_pulse.py": 1,
    "claudlobby/fleet_reload.py": 1, "claudlobby/git_update.py": 3, "claudlobby/host_update_operations.py": 1,
    "claudlobby/infra/spec.py": 2, "claudlobby/installation.py": 7, "claudlobby/mcp_packages.py": 1,
    "claudlobby/message_transport.py": 1, "claudlobby/plane/owner_connector_observation.py": 1,
    "claudlobby/plane/owner_ingress.py": 1, "claudlobby/plane/provider_signin.py": 1, "claudlobby/plane/sampler.py": 1,
    "claudlobby/repo_pull_operations.py": 1, "claudlobby/setup_observations.py": 1,
    "claudlobby/supervision_inventory.py": 1,
}
NEW_TOOL = ("If Claudlobby needs this on Linux and only root can install it, add its package to SEEDS. "
            "That changes the contract: a required root change.")


@pytest.fixture(scope="module")
def runtime_tools():
    tools, unresolved = python_tools()
    for tool, files in shell_tools().items():
        tools[tool] |= files
    return tools, unresolved


def test_every_tool_core_runs_is_classified(runtime_tools):
    tools, _ = runtime_tools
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
    tools, _ = runtime_tools
    assert set(WITHOUT) == set(pack.NEEDS["card-optional"])
    for tool, callers in WITHOUT.items():
        assert set(callers) == tools[tool], f"each {tool} caller needs a test that runs it without {tool}"
        for node in callers.values():
            path, name = node.split("::")
            assert re.search(rf"(?m)^\s*def {name}\(", (ROOT / path).read_text()), node


def test_calls_whose_command_cannot_be_read_only_shrink(runtime_tools):
    _, unresolved = runtime_tools
    grown = {path: (UNRESOLVED.get(path, 0), count) for path, count in unresolved.items()
             if count > UNRESOLVED.get(path, 0)}
    assert not grown, f"calls whose command the scan cannot read grew: {grown}. {NEW_TOOL}"
    assert all(count > 0 for count in UNRESOLVED.values())


def test_the_scan_reads_constants_wrappers_and_shell_defaults():
    """What the scan sees through: a module constant, a local list, list + list, a
    wrapper, a for loop over argvs, command -v, ${NAME:-tool} and a heredoc it skips."""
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
    text = ('CURL="$(command -v curl 2>/dev/null)"\n${TMUX_BIN:-tmux} ls\npython3 - <<\'EOF\'\nimport os\nEOF\n'
            'x=$(printf "%s" "$y" | with_timeout 5 jq -r .a)\n')
    assert set(_shell_commands(text)) == {"curl", "tmux", "python3", "printf", "jq"}


# The callers of gh, each run without it.

@pytest.fixture
def no_gh(tmp_path, monkeypatch):
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    return empty


def test_the_delivery_check_without_gh_says_it_could_not_list(no_gh):
    from claudlobby import delivery
    assert delivery._open_prs("example/repo") == ([], "could not list open PRs for example/repo")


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


# H5 and F5: what root writes that names core.

def test_the_relay_target_is_where_core_binds_its_owner_socket():
    """The relay's target (the leaf's RELAY_TAIL) is the owner socket core's setup binds:
    the browser installation's data root, then state/owner/owner.sock."""
    _, values = pack._namespace(current())
    tail = ast.literal_eval(values["RELAY_TAIL"])
    from claudlobby.commands.owner_setup_consent import BROWSER_FAMILY
    setup = (ROOT / "claudlobby/commands/host_owner_setup.py").read_text()
    assert tail == "/" + BROWSER_FAMILY + "/data/state/owner/owner.sock"
    assert f'Path.home() / "{tail[1:]}"' in setup
    sockets = re.findall(r'args\.socket = paths\.root / "([^"]+)"', setup)
    assert sockets and set(sockets) == {"state/owner/owner.sock"}
    for path in (ROOT / "claudlobby").rglob("*"):
        if path.is_file() and path.suffix in (".py", ".sh"):
            for found in re.findall(r"claudlobby-browser/data/state/\w+/owner\.sock", path.read_text()):
                assert "/" + BROWSER_FAMILY + "/" + found.split("claudlobby-browser/", 1)[1] == tail, path


def test_core_accepts_the_command_the_trial_entry_unit_runs(monkeypatch):
    """Root writes the read entry's unit with an ExecStart that runs installed core:
    core's own CLI must accept it, at the installation's own CLI path."""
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
    assert main(argv[1:]) == 0
    (args,) = seen
    assert (args.owner_action, str(args.config), str(args.socket)) == (
        "serve-workspace-read-entry", "/home/claudlobby/" + BROWSER_FAMILY + "/data/state/owner/workspace-read-entry.json",
        "/run/claudlobby-workspace-read-entry/entry.sock")
