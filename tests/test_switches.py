"""The switch registry and the surfaces that render it (chunk N).

The defaults flip is only half a change. The other half — and the half these
tests are mostly about — is that whatever stays off has to be VISIBLE, with the
one line that flips it, at the three places an operator actually looks:
`claudlobby host doctor`, `claudlobby plane doctor`, and the end of a setup run.

So the assertions here are deliberately about the SURFACE, not just the data:
a registry nobody renders is the same opacity in a tidier shape.
"""

from __future__ import annotations

import plistlib
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from claudlobby import switches as sw
from claudlobby.config import load_fleet
from tests.conftest import constructed_env
from tests.package_fixtures import source_package, git_package
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401 — committed configuration for CLI doors
from claudlobby.paths import Paths

REPO = Path(__file__).resolve().parent.parent

_FLEET = """\
    fleet:
      manager: worker
      name: sw-fleet
      service_prefix: com.sw
      bots:
        worker:
          expertise: [software-engineering]
"""


def _root(tmp_path: Path, env: str | None = None) -> Path:
    root = tmp_path / "r"
    root.mkdir(parents=True, exist_ok=True)
    (root / "fleet.yaml").write_text(dedent(_FLEET))
    if env is not None:
        (root / ".env").write_text(env)
    return root


def _resolve(tmp_path: Path, env: str | None = None):
    root = _root(tmp_path, env)
    fleet, _md = load_fleet(root / "fleet.yaml")
    return sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), fleet)


def _state(rows, key):
    return next(r for r in rows if r.switch.key == key)


# ---------------------------------------------------------------------------
# the rule, as shipped
# ---------------------------------------------------------------------------


def test_exactly_the_categories_that_ship_off():
    """Every opt-in must NAME what keeps it off — an unexplained off switch is
    how a default quietly becomes a habit, which is the state this chunk found
    the estate in.

    THE COST REASONS ASK WHAT A DOOR DOES WHEN IT RUNS. This one asks how it
    ARRIVES (#1265, added deliberately and NOT by widening the set quietly), and
    the list is not numbered on purpose — `weekly-worker-restart` already states
    a reason outside the original four. The category: a door with **no
    deployment gate**. `claudlobby/_runtime_scripts/`
    is read on demand, per use, so a root pull is in force on every bot on its
    next call — no restart, no canary window, no step at which one bot could be
    staged ahead of the others. For those the flag is not a hedge about the
    behaviour, it is the ONLY stageable rollout the estate has.

    The distinction is load-bearing and narrow. The four cost categories ask
    *what does this do when it runs*; this one asks *how does it arrive*. A door
    claiming it must answer BOTH: it does nothing from the four list, AND there
    is no other gate between merge and every host.

    A GATE IS SOMETHING A HUMAN CHOOSES, not a mechanism that exists. Automatic
    enrollment is not a gate: host activation enrolls the declared jobs unless
    they are marked dormant, so a default-on job is enrolled on the next
    operator activation. Reading "it has an enrollment
    step" as disqualifying would rule out `boot-capture`, whose enrollment is
    automatic *precisely absent this flag* — the flag is what creates its gate.
    A restart, a per-fleet compose, or an already-opt-in enrollment do qualify.

    This list is an allowlist on purpose: adding to it is meant to cost a
    visible test edit and an argued reason, never a silent registry entry."""
    opt_in = {s.key for s in sw.SWITCHES if s.polarity == sw.OPT_IN}
    assert opt_in == {"update-siblings", "claudna-session-summary", "claudna-harvest", "code-audit-sweep",
                      # blocks: clauDNA's capture prompt refuses every other
                      # compaction, and nobody at a bot's pane runs the
                      # capture it asks for (#941). Not a cost category.
                      "claudna-precompact-reflect",
                      # Explicit private write-capable serving; owner grants
                      # and native endpoint configuration remain separate.
                      "plane-owner",
                      "weekly-worker-restart",
                      # mutates operator source — update-siblings' OWN
                      # category, not a new one: armed, vault-sync commits and
                      # pushes the vault on every host it runs on.
                      "vault-sync",
                      # model spend — same class as code-audit-sweep /
                      # clauDNA summaries, not a new category
                      "manager-checkin",
                      # no deployment gate — see the docstring
                      "boot-capture", "boot-capture-stamp",
                      # no deployment gate, and the door it gates decides
                      # which claude binary EVERY bot on the host launches
                      # (#1768): unflagged, one root pull would move the whole
                      # host at the next 04:00 run with nothing to stage it on.
                      # Nothing from the four list: its prune deletes only
                      # versions it staged itself, never one a process runs.
                      "claude-staged-update",
                      # no deployment gate, and the door it gates TYPES INTO
                      # a bot's pane (#996): keepalive is a runtime script, in
                      # force on every bot at activation, so one armed bot's
                      # bot.conf is the only canary. Nothing from the four
                      # list: its one prompt resumes work the limit stopped.
                      "keepalive-limit-resume",
                      # pages a human with no rate guard beyond the debounce
                      # — outbound-to-people-at-scale's risk, not its volume
                      "worker-unassigned",
                      # standing per-session cost pending the #1102 R3
                      # ratification — an unratified spend, not a new category
                      "boot-brief",
                      # #1058. A NEW category, argued rather than assumed into
                      # an existing one: it does nothing from the four cost
                      # list, and it is not the #1265 arrival category either
                      # (a compose-time rung has the same arrival story as the
                      # whole compositor, so claiming it there would make that
                      # category mean "any compositor change" and stop meaning
                      # anything). What keeps it off is a DEPENDENCY: it makes
                      # a compose reach an external network service, so an npm
                      # outage or a slow resolver would become a slow or failed
                      # GENERATE for every fleet. The offline half of the same
                      # check ships on precisely because it takes that
                      # dependency away.
                      "mcp-package-probe",
                      # #1665, the #1265 arrival category, and NOT by the
                      # "any compositor change" reading mcp-package-probe's
                      # note warns against. Composed CLAUDE.md text reaches a
                      # running bot only at its next restart, which is a gate a
                      # human chooses; a composed DENY binds on the bot's next
                      # tool call with no restart at all (measured, CLAUDE.md's
                      # runtime-model note). Selected activation now provides
                      # the stage where one bot can go first; the manifest's
                      # per-bot key is the operator's canary choice. It
                      # only ever narrows what a bot's own tools may touch.
                      "shared-config-isolation",
                      # #1686, the same arrival category again: a composed hook
                      # reaches every bot the nightly generate composes it for,
                      # with nobody choosing which goes first, and this one
                      # rewrites the bot's heavy commands, so the manifest is
                      # the one place one bot can go first. Nothing from the
                      # four list: it deletes nothing, spends nothing, sends
                      # nothing, touches no operator source, and what it arms
                      # writes only under state/heavy-slot.
                      "heavy-slot",
                      # the same arrival category: a composed hook refuses
                      # GitHub writes on every bot the nightly generate composes
                      # it for, so the manifest is where one bot goes first.
                      # Nothing from the four list: it deletes, spends and
                      # sends nothing, and writes only a visibility cache.
                      "public-write-guard"}
    for s in sw.SWITCHES:
        if s.polarity == sw.OPT_IN:
            assert s.why_opt_in, f"{s.key} ships off with no stated reason"
        else:
            assert not s.why_opt_in


def test_manager_checkin_states_its_money_category():
    """F8 (a), ruled: the EQUIPMENT (leaf managers get the checkin skill by
    default, PR4 task 3) is what moved; the JOB stays `OPT_IN` — injecting
    into a live session every 15 min is a per-beat model spend, the same
    category weekly-worker-restart's neighbours ship under. This is a
    narrower, targeted pin beside the general sweep above: it also checks
    the WORDING task 3 changed, not just the polarity/why_opt_in shape."""
    row = sw.by_key("manager-checkin")
    assert row.polarity == sw.OPT_IN
    assert row.why_opt_in.strip()
    assert "a manager turn for each /checkin sent" in row.why_opt_in
    # `what` now NAMES the leaf-manager condition, not just "an idle manager
    # the compose equipped" — the equipment is no longer something a fleet
    # had to hand-declare to get.
    assert "leaf manager" in row.what.lower()
    assert "in-fleet report" in row.what


def test_every_switch_carries_both_directions():
    """A knob you can only turn one way is not a knob. Every row states the arm
    AND the disarm line, because the reader who needs the table is equally
    likely to be turning something off."""
    for s in sw.SWITCHES:
        assert s.arm and s.disarm and s.what, s.key
        # A switch identifies itself one of four ways: an env var, a job
        # name, a FLEET_JOB's own special-cased state (code-audit-sweep
        # reads sweep.enabled), or — boot-brief's shape — a per-bot
        # ENROLL_FLEET `config` key with neither an env var nor a job to
        # its name.
        assert s.env or s.job or s.scope == sw.FLEET_JOB or s.config, s.key


def test_the_registry_scan_row_offers_no_off_value():
    """#2611: first-fleet initialization refuses PLANE_EMIT_ENABLED=0, because its identity
    bindings join to the scan, so the row names that refusal instead."""
    row = sw.by_key("registry-scan")
    assert not row.disarm.startswith(f"{row.env}=0") and "initialization refuses" in row.disarm


def test_the_target_workflow_doors_are_the_reaction_chain():
    """Scoped narrowly on purpose: status's header names these and nothing
    else. A header that listed every off switch would be scrolled past, which
    is the same failure as printing nothing.

    `pane-send-chunking` joined the set in the chunk-O fold and earns it the
    same way the other three do: with chunking off, a dispatch over 1 KB
    arrives TAIL ONLY, so the envelope and the task id are gone, the worker
    cannot report against an id it never received, and the row never closes.
    The loop stops closing rather than merely slowing down."""
    assert {s.key for s in sw.SWITCHES if s.target_workflow} == {
        "task-recheck", "plane-expire", "plane-recording",
        "pane-send-chunking"}


def test_a_fresh_fleet_has_everything_but_the_opt_ins_on(tmp_path):
    rows = _resolve(tmp_path)
    on = {r.switch.key for r in rows if r.on}
    off = {r.switch.key for r in rows if not r.on}
    assert off == {s.key for s in sw.SWITCHES if s.polarity == sw.OPT_IN}
    assert {"task-recheck", "plane-expire", "plane-prune", "plane-daemon",
            "plane-view", "plane-host-probe", "registry-scan",
            "spindown-receipt", "plane-recording",
            "pane-send-chunking"} <= on


def test_the_shipped_tier_agrees_with_the_registry():
    """The registry and system.yaml are two spellings of one decision, and the
    estate's recurring defect is two spellings drifting (#892/#1143). Pinned
    together so a future `enroll: false` in the yaml with no registry row — or
    the reverse — fails here rather than on a host."""
    from claudlobby.config import load_all_host_jobs

    from claudlobby.config import _load_system_defaults

    host = load_all_host_jobs()
    fleet_jobs = (_load_system_defaults().get("defaults") or {}).get("jobs") or {}
    checked = 0
    for s in sw.SWITCHES:
        if not s.job:
            continue
        # F9: the FLEET tier is checked too. Skipping it left the shipped
        # `defaults.jobs` free to carry an `enroll: false` on task-recheck —
        # the reaction the whole loop is for — with the registry still
        # printing it as on, which is the drift this pin exists to catch.
        if s.scope in (sw.HOST_JOB, sw.HOST_SERVICE):
            cfg, where = host[s.job], "system.yaml host.jobs"
        elif s.scope == sw.FLEET_JOB:
            cfg, where = fleet_jobs[s.job], "system.yaml defaults.jobs"
        else:
            continue
        if s.scope == sw.HOST_SERVICE:
            enrolled = cfg.get("enroll") is True
        else:
            enrolled = cfg.get("enroll", True) is not False
        checked += 1
        assert enrolled is s.default_on, (
            f"{s.job}: {where} says enrolled={enrolled} while the registry"
            f" says default_on={s.default_on}")
    assert checked >= 7, "the sweep stopped covering the rows it used to"


# ---------------------------------------------------------------------------
# resolution
# ---------------------------------------------------------------------------


def test_a_fleet_env_that_turns_the_recheck_off_is_visible(tmp_path):
    """The pin the ruling asks for by name: a fleet with a `.env` turning
    task-recheck off SHOWS it, and names the tier that did."""
    rows = _resolve(tmp_path, "TASK_RECHECK_ENABLED=0\n")
    st = _state(rows, "task-recheck")
    assert st.on is False
    assert st.label == "off"
    assert "root .env" in st.source or ".env" in st.source
    assert sw.target_workflow_off(rows) == [st]
    assert "task-recheck" in sw.summary_line(rows)


def test_an_empty_assignment_is_not_an_off_switch(tmp_path):
    """`export FLAG=` wins at its tier (#1213) and is not a "0". The bash gate
    reads it the same way (`${FLAG:-1}` is empty, which is not 0), so the table
    and the door agree — which is the only thing that makes the table worth
    reading."""
    rows = _resolve(tmp_path, "TASK_RECHECK_ENABLED=\n")
    assert _state(rows, "task-recheck").on is True


def test_the_silencer_reads_inverted(tmp_path):
    rows = _resolve(tmp_path, "PLANE_EMIT_DISABLED=1\n")
    assert _state(rows, "plane-recording").on is False
    assert _state(rows, "plane-recording") in sw.target_workflow_off(rows)


def test_an_opt_in_nobody_armed_reads_as_the_DEFAULT_not_as_config(tmp_path):
    """Attribution answers "who decided this". An opt-in sitting off because
    nobody armed it was never turned off by anything — saying "fleet.yaml" there
    sends a reader to edit a file that has nothing to say."""
    rows = _resolve(tmp_path)
    assert _state(rows, "code-audit-sweep").source == "default"
    assert _state(rows, "weekly-worker-restart").source == "default"


def _resolve_with_jobs(tmp_path, jobs_yaml: str):
    """The same real resolve(), over a fleet that writes `defaults.jobs`."""
    root = _root(tmp_path)
    (root / "fleet.yaml").write_text(
        dedent(_FLEET) + "  defaults:\n    jobs:\n" + jobs_yaml)
    fleet, _md = load_fleet(root / "fleet.yaml")
    return sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), fleet)


@pytest.mark.parametrize("key", ["manager-checkin", "weekly-worker-restart"])
def test_an_opt_in_job_with_no_env_flag_reads_ON_once_its_fleet_enrolls_it(tmp_path, key):
    """A job row that declares no env flag has ONE gate, the enrollment. The
    table used to AND the enrollment with the row's shipped default standing in
    for the absent flag, so an env-less opt-in could never read on: two armed,
    launchd-loaded jobs on a live fleet both printed `off (opt-in)` beside an
    arm hint — the operator surface denying a switch that was on."""
    assert not sw.by_key(key).env, "this pin is about rows with no env flag"
    rows = _resolve_with_jobs(tmp_path, f"      {key}: {{ enroll: true }}\n")
    st = _state(rows, key)
    assert st.on is True and st.label == "on"
    assert st.source == "fleet defaults.jobs"


def test_an_env_less_opt_in_job_nobody_enrolled_still_reads_off(tmp_path):
    st = _state(_resolve(tmp_path), "manager-checkin")
    assert st.on is False and st.label == "off (opt-in)" and st.source == "default"


def test_an_enrolled_job_whose_own_flag_is_off_still_reads_off(tmp_path):
    """The two-gate rule survives for rows that HAVE a flag: enrolled by
    default, silenced by its opt-out flag -> off."""
    rows = _resolve(tmp_path, "TASK_RECHECK_ENABLED=0\n")
    assert _state(rows, "task-recheck").on is False


def test_an_armed_opt_in_names_what_armed_it(tmp_path):
    rows = _resolve(tmp_path, "OBSERVABILITY_UNASSIGNED_CHECK=1\n")
    st = _state(rows, "worker-unassigned")
    assert st.on is True and ".env" in st.source
    text = sw.format_table([st])
    assert "ships off because" in text and "stays off" not in text
    for rendered in (text, sw.summary_line([st])):
        assert "1 opt-in (1 on, 0 off, 0 unknown)" in rendered


_RESUME = "KEEPALIVE_LIMIT_RESUME_ENABLED"


@pytest.mark.parametrize("own, shared, armed", [
    ({}, None, []), ({"a": "1"}, None, ["a"]), ({"a": "1", "b": "0"}, None, ["a"]), ({"a": "1", "b": "1"}, None, ["a", "b"]),
    ({}, "1", []), ({"a": "1"}, "0", ["a"]), ({"a": "0"}, "1", []), ({"a": ""}, "1", [])])
def test_the_resume_switch_names_the_bots_that_have_it(tmp_path, own, shared, armed):
    """#4153: keepalive reads a bot's bot.conf and no .env level, so the row says what the composed files say."""
    from claudlobby.composer import compose_bot_conf

    bots = {name: {"expertise": ["software-engineering"],
                   "env": {"UNRELATED": "not-for-the-table", **({_RESUME: own[name]} if name in own else {})}}
            for name in ("a", "b")}
    (tmp_path / "fleet.yaml").write_text(yaml.safe_dump(
        {"fleet": {"name": "sw-fleet", "service_prefix": "com.sw", "manager": "a", "bots": bots}}))
    if shared is not None:
        (tmp_path / ".env").write_text(f"{_RESUME}={shared}\n")
    fleet, _ = load_fleet(tmp_path / "fleet.yaml")
    paths = Paths(root=tmp_path, fleet_dir=tmp_path, package=source_package())
    st = _state(sw.resolve(paths, fleet), "keepalive-limit-resume")
    composed = [b.bot_id for b in fleet.bots.values()
                if f"export {_RESUME}=1" in compose_bot_conf(b, fleet, paths).replace("'", "").splitlines()]
    assert list(st.bots) == list(st.as_dict()["bots"]) == armed == composed
    assert st.on is bool(armed) and not st.unknown
    text = sw.format_table([st])
    if armed:
        assert f"{len(armed)} of 2 bot(s): {', '.join(armed)}" in text, text
    else:
        assert "off (opt-in)" in text
    assert ("reaches no bot" in text) is (shared is not None)
    assert "not-for-the-table" not in text + str(st.as_dict())


def test_the_resume_switch_without_a_team_is_unknown_and_without_the_levels_is_not(tmp_path, monkeypatch):
    import claudlobby.env_tiers as et

    root = _root(tmp_path)
    st = _state(sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), None), "keepalive-limit-resume")
    assert st.unknown and st.unknown_reason == "no-fleet" and st.bots == ()

    def boom(*a, **k):
        raise et.ResolverUnavailable("no resolver")

    monkeypatch.setattr(et, "read_tiers", boom)
    assert not _state(_resolve(tmp_path), "keepalive-limit-resume").unknown, "it reads no .env level"


_STAMP = "BOOT_CAPTURE_ENABLED"


@pytest.mark.parametrize("own, shared, bot_env, armed", [
    (None, None, None, []), ("1", None, None, ["a"]), (None, "1", None, ["a", "b"]), ("1", "0", None, []),
    ("0", "1", None, ["a", "b"]), ("1", "", None, []), ("0", None, "1", ["a"]), (None, "1", "0", ["b"])])
def test_the_boot_stamp_names_the_bots_that_have_it(tmp_path, own, shared, bot_env, armed):
    """#4153: a start loads bot.conf and then the .env levels, so a level wins. The script's own functions say the same."""
    bots = {name: {"expertise": ["software-engineering"], "env": {_STAMP: own} if name == "a" and own else {}}
            for name in ("a", "b")}
    (tmp_path / "fleet.yaml").write_text(yaml.safe_dump(
        {"fleet": {"name": "sw-fleet", "service_prefix": "com.sw", "manager": "a", "bots": bots}}))
    if shared is not None:
        (tmp_path / ".env").write_text(f"{_STAMP}={shared}\n")
    fleet, _ = load_fleet(tmp_path / "fleet.yaml")
    paths = Paths(root=tmp_path, fleet_dir=tmp_path, package=source_package())
    stamped = []
    for name in ("a", "b"):
        folder = paths.bot_runtime(name)
        folder.mkdir(parents=True)
        lines = [f"export CLAUDLOBBY_ROOT='{tmp_path}'", f"export FLEET_ROOT='{tmp_path}'", "export FLEET_NAME=sw-fleet",
                 f"export BOT_DIR='{folder}'"]
        if name == "a" and own:
            lines.append(f"export {_STAMP}={own}")
        (folder / "bot.conf").write_text("\n".join(lines) + "\n")
        if name == "a" and bot_env is not None:
            (folder / ".env").write_text(f"{_STAMP}={bot_env}\n")
        subprocess.run(["bash", "-c", '. "$1/lib-common.sh"; load_bot_conf "$2"; source_env_tiered;'
                        ' inject_stamp "$2" startup sending', "_", str(paths.lib), str(folder)],
                       check=True, capture_output=True, env=constructed_env())
        if (folder / "data" / ".inject").exists():
            stamped.append(name)
    st = _state(sw.resolve(paths, fleet), "boot-capture-stamp")
    assert list(st.bots) == armed == stamped
    assert st.on is bool(armed) and not st.unknown
    text = sw.format_table([st])
    assert (f"{len(armed)} of 2 bot(s): {', '.join(armed)}" if armed else "off (opt-in)") in text
    decided = "a, b" if shared is not None else "a" if bot_env is not None else ""
    assert (f"a .env sets {_STAMP} for {decided}, and a .env wins" in text) is bool(decided)


@pytest.mark.parametrize("only_the_bots_own", [False, True])
def test_the_boot_stamp_is_unknown_when_the_levels_cannot_be_read(tmp_path, monkeypatch, only_the_bots_own):
    import claudlobby.env_tiers as et

    real = et.read_tiers

    def read(paths, bot_name=None, **kw):
        if only_the_bots_own and bot_name is None:
            return real(paths, **kw)
        raise et.ResolverUnavailable("no resolver")

    monkeypatch.setattr(et, "read_tiers", read)
    rows = _resolve(tmp_path)
    st = _state(rows, "boot-capture-stamp")
    assert st.unknown and st.unknown_reason == "resolver" and st.bots == ()
    assert not _state(rows, "keepalive-limit-resume").unknown


def test_an_unreachable_resolver_says_so_rather_than_guessing(tmp_path,
                                                             monkeypatch):
    """Unreachable is not empty (source_state's rule). A table that quietly
    printed the shipped defaults as if it had measured them would be a worse
    lie than the dormancy it replaced."""
    import claudlobby.env_tiers as et

    def boom(*a, **k):
        raise et.ResolverUnavailable("no resolver")

    monkeypatch.setattr(et, "read_tiers", boom)
    rows = _resolve(tmp_path)
    st = _state(rows, "task-recheck")
    assert st.unknown and st.label == "unknown"
    assert "resolver unreachable" in st.detail
    assert "resolver unreachable" in sw.summary_line(rows)
    opt_ins = [row for row in rows if row.switch.polarity == sw.OPT_IN]
    on = sum(row.on and not row.unknown for row in opt_ins)
    off = sum(not row.on and not row.unknown for row in opt_ins)
    unknown = sum(row.unknown for row in opt_ins)
    assert f"{len(opt_ins)} opt-in ({on} on, {off} off, {unknown} unknown)" in sw.summary_line(rows)
    # An UNKNOWN state must never reach the known-off subset: unread is not off.
    assert st not in sw.target_workflow_off(rows)


# ---------------------------------------------------------------------------
# the surfaces
# ---------------------------------------------------------------------------


def test_the_table_leads_with_the_opt_ins(tmp_path):
    """Ordering is the surface. Three off switches buried under nine on ones
    have been named without being shown."""
    rows = _resolve(tmp_path)
    text = sw.format_table(rows)
    assert text.index("opt-in — ships OFF") < text.index("on by default")
    for s in sw.SWITCHES:
        if s.polarity == sw.OPT_IN:
            assert s.key in text and s.arm in text
            assert s.why_opt_in in text


def test_the_table_says_that_a_fleet_jobs_on_is_its_setting(tmp_path):
    job = _state(_resolve(tmp_path), "task-recheck")
    assert "removed by hand" in sw.format_table([job])
    assert "removed by hand" not in sw.format_table([_state(_resolve(tmp_path, "TASK_RECHECK_ENABLED=0\n"), job.switch.key)])
    # The sweep has no enroll of its own.
    sweep = sw.SwitchState(switch=next(s for s in sw.SWITCHES if s.key == "code-audit-sweep"), on=True, source="fleet.yaml")
    assert "removed by hand" not in sw.format_table([sweep])


def _cli(root: Path, *argv):
    return subprocess.run(
        [sys.executable, "-m", "claudlobby", "--root", str(root), *argv],
        capture_output=True, text=True, timeout=180, cwd=str(REPO))


def _cli_current(capsys, root: Path, *argv):
    """The public CLI, in-process, against the committed current configuration.

    Current doctor doors read the activated configuration and run under the
    fixture's admission identity, which a child interpreter would not share.
    """
    from types import SimpleNamespace

    from claudlobby.__main__ import main

    capsys.readouterr()
    code = main(["--root", str(root), *argv])
    out = capsys.readouterr()
    return SimpleNamespace(returncode=code, stdout=out.out, stderr=out.err)


def test_doctor_switches_prints_the_table_alone(current_runtime, capsys, tmp_path):
    root, _, _, _ = current_runtime
    (root / ".env").write_text("TASK_RECHECK_ENABLED=0\n")
    r = _cli_current(capsys, root, "host", "doctor", "--switches")
    assert r.returncode == 0, r.stderr
    assert "=== switches ===" in r.stdout
    assert "task-recheck" in r.stdout and "off" in r.stdout
    # A row shows the line the reader needs FROM WHERE IT IS: an off door
    # prints how to get it back, an on door prints how to stop it. Printing
    # both would double the table and halve the chance either is read.
    assert "arm: unset TASK_RECHECK_ENABLED" in r.stdout
    assert "turn off: PLANE_EXPIRE_ENABLED=0" in r.stdout
    assert "update-siblings" in r.stdout          # the opt-ins are always listed
    assert "claudna-harvest" in r.stdout
    assert "code-audit-sweep" in r.stdout
    # ...and ONLY the table: the shell setup doors call this, and a health
    # command's service probes / credential curls have no business in a
    # setup summary.
    # The npx-cache RUNG is the probe this guards against: its name, not
    # the word npx, which a switch row may name.
    assert "npx-cache" not in r.stdout and "=== claudlobby host doctor ===" not in r.stdout
    import json
    structured = _cli_current(capsys, root, "host", "doctor", "--switches", "--json")
    assert structured.returncode == 0, structured.stderr
    rows = json.loads(structured.stdout)["data"]["fleets"][0]["switches"]
    expected = {row.switch.key: row for row in _resolve(tmp_path / "expected", "TASK_RECHECK_ENABLED=0\n")}
    for row in rows:
        resolved = expected[row["switch"]["key"]]
        assert (row["arm"], row["disarm"], row["label"]) == (resolved.arm, resolved.disarm, resolved.label)


def test_the_doctor_rung_exists_and_never_fails(tmp_path):
    """Reported, never flagged. A fleet that turned the re-check off did so on
    purpose; warning about it would train operators to ignore the rung, and a
    surface people ignore is not a surface."""
    from claudlobby.doctor import DoctorReport, check_switches

    root = _root(tmp_path, "TASK_RECHECK_ENABLED=0\n")
    fleet, _md = load_fleet(root / "fleet.yaml")
    report = DoctorReport()
    check_switches(fleet, Paths(root=root, fleet_dir=root, package=source_package()), report)
    rung = next(c for c in report.checks if c.name == "switches")
    assert rung.status == "pass"
    assert "task-recheck" in rung.detail
    assert report.switch_rows


def test_status_header_names_a_disabled_reaction(tmp_path):
    from claudlobby.status import switches_off_note

    rows = _resolve(tmp_path, "TASK_RECHECK_ENABLED=0\n")
    note = switches_off_note("example-data", rows)
    assert "task-recheck off on example-data" in note
    assert "doctor --switches" in note
    assert switches_off_note("example-data", _resolve(tmp_path / "b")) == ""


# ---------------------------------------------------------------------------
# the composed side
# ---------------------------------------------------------------------------


def _switch_command(root, *argv, **env):
    result = subprocess.run(argv, cwd=root, env=constructed_env(CLAUDLOBBY_ROOT=root, **env),
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result


def _generate_switch_fleet(tmp_path, *, tier="", telegram=False, chat=False):
    fleet = yaml.safe_load(_FLEET)["fleet"]
    if telegram:
        fleet["bots"]["worker"]["telegram"] = {"token_env": "TELEGRAM_BOT_TOKEN"}
    if chat:
        fleet["telegram_group_chat_id"] = "-1001234567890"
    root = tmp_path / fleet["name"]
    root.mkdir()
    (root / ".claudlobby-harness-root").write_text(str(root.resolve()))
    (root / "fleet.yaml").write_text(yaml.safe_dump({"fleet": fleet}))
    if tier:
        (root / ".env").write_text(tier)
    result = _switch_command(root, sys.executable, REPO / "harness/compose.py", "--root", root)
    assert (root / "runtime/bots/worker/bot.conf").is_file()
    return root, result.stdout + result.stderr


def _check_plane_services(out):
    names = {p.name for p in out.iterdir() if p.is_file()}
    for job in ("plane-daemon", "plane-view"):
        assert f"claudlobby-{job}.service" in names
        assert f"claudlobby-{job}.plist" in names
        assert f"claudlobby-{job}.timer" not in names   # resident, not timed
    for job in ("plane-expire", "plane-prune", "plane-host-probe"):
        assert f"claudlobby-{job}.timer" in names


@pytest.mark.harness
def test_generated_fleet_switch_defaults_and_doctor(tmp_path):
    root, log = _generate_switch_fleet(tmp_path)
    assert "[alert-pane-only]" not in log  # #2654, no Telegram configured
    assert "PLANE_EMIT_DISABLED" not in (root / "runtime/bots/worker/bot.conf").read_text()
    timers = root / "runtime/fleet/timers"
    assert (timers / "com.sw.task-recheck.timer").is_file()
    assert "com.sw.task-recheck" not in (timers / "DORMANT").read_text().splitlines()
    assert "TASK_RECHECK_ENABLED" not in (timers / "com.sw.task-recheck.service").read_text()
    host = root / "runtime/_host/timers"
    assert not list(host.glob("claudlobby-update-siblings.*"))
    assert not (host / "DORMANT").exists()
    _check_plane_services(host)

    prepared = _switch_command(root, sys.executable, REPO / "harness/compose.py",
                               "--root", root, "--fleet", root.name, "--prepare-runtime")
    doctor = _switch_command(root, prepared.stdout.strip(), "--root", root, "host", "doctor", "--switches")
    for text in ("update-siblings", "claudna-harvest", "code-audit-sweep", "bots.<bot>.claudna.harvest: true"):
        assert text in doctor.stdout


@pytest.mark.harness
def test_generated_recheck_switch_reaches_both_units_and_skips_loudly(tmp_path, test_cli):
    root, _ = _generate_switch_fleet(tmp_path, tier="TASK_RECHECK_ENABLED=0\n")
    timers = root / "runtime/fleet/timers"
    unit = (timers / "com.sw.task-recheck.service").read_text()
    assert "Environment=TASK_RECHECK_ENABLED=0" in unit.splitlines()
    plist = plistlib.loads((timers / "com.sw.task-recheck.plist").read_bytes())
    flag = plist["EnvironmentVariables"]["TASK_RECHECK_ENABLED"]
    assert flag == "0"
    tick = _switch_command(root, test_cli, "--root", root, "_task-recheck-tick", root.name,
                           TASK_RECHECK_ENABLED=flag, PATH="/usr/bin:/bin")
    for text in ("task-recheck: OFF here", "TASK_RECHECK_ENABLED=0", "no re-check will be sent"):
        assert text in tick.stdout


@pytest.mark.harness
@pytest.mark.parametrize("chat", [False, True], ids=["pane-only", "fleet-chat"])
def test_generate_warns_only_when_telegram_alerts_end_at_the_pane(tmp_path, chat):
    _, log = _generate_switch_fleet(tmp_path, telegram=True, chat=chat)
    assert ("[alert-pane-only]" in log) is not chat


def test_host_timer_dormancy_is_COMPOSE_TIME_now(tmp_path):
    """REWRITTEN by the fold (F7): the contract this pinned has changed.

    The chunk shipped `enroll: false` on a host timer as composed-but-dormant
    plus a DORMANT manifest setup-system skipped. The fold deletes the
    manifest and does not compose the unit at all, for the reason the SERVICE
    branch already did it that way: setup-system enrolls every composed
    claudlobby-* unit it finds, so "compose it and remember not to enroll it"
    is a second mechanism that can only disagree with the first. No manifest
    for what is not composed.

    #1385 is still what is being closed — update-siblings MUTATES OPERATOR
    SOURCE — just one rung lower."""
    from claudlobby.composer import compose_host_timers

    root = tmp_path / "h"
    root.mkdir(parents=True)
    out = compose_host_timers(Paths(root=root, package=git_package(root)))
    names = {p.name for p in out.iterdir()}
    assert not [n for n in names if n.startswith("claudlobby-update-siblings")]
    assert "DORMANT" not in names, "a manifest for units nobody composed"
    # ...and the armed jobs beside it are unaffected.
    assert "claudlobby-notify-behind.timer" in names


def test_an_armed_to_unarmed_host_timer_is_PRUNED(tmp_path):
    """The leftover half. A composed unit from an earlier generate must not
    survive the flip, or the next setup run enrols a job this host has
    declared dormant — which is exactly how #1385 stayed invisible."""
    from claudlobby.composer import compose_host_timers

    root = tmp_path / "h"
    root.mkdir(parents=True)
    out = compose_host_timers(Paths(root=root, package=git_package(root)))
    stale = out / "claudlobby-update-siblings.timer"
    stale.write_text("[Unit]\n")
    (out / "DORMANT").write_text("claudlobby-update-siblings\n")
    compose_host_timers(Paths(root=root, package=git_package(root)))
    assert not stale.exists()
    assert not (out / "DORMANT").exists()


def test_the_plane_services_compose_by_default(tmp_path):
    from claudlobby.composer import compose_host_timers

    root = tmp_path / "h"
    root.mkdir(parents=True)
    _check_plane_services(compose_host_timers(Paths(root=root, package=git_package(root))))


def test_the_view_is_NOT_composed_without_its_extra(tmp_path, monkeypatch):
    """F1, the fold's blocking finding. `plane-view.enroll: true` composes a
    Restart=always / KeepAlive unit, and `claudlobby plane view` exits 1
    without fastapi+uvicorn — which live in an optional extra the documented
    install did not include. Every host that followed the README would have
    enrolled a service that crash-loops every 5s, forever.

    "The unit exits saying so" is an honest failure for a hand run and a crash
    loop under supervision, and enrolling by default is what turns the first
    into the second. So the extra is a COMPOSE-time gate: no extra, no unit."""
    from claudlobby import switches as _sw
    from claudlobby.composer import compose_host_timers

    monkeypatch.setattr(_sw, "extra_available", lambda extra: False)
    root = tmp_path / "h"
    root.mkdir(parents=True)
    out = compose_host_timers(Paths(root=root, package=git_package(root)))
    names = {p.name for p in out.iterdir()}
    assert "claudlobby-plane-view.service" not in names
    assert "claudlobby-plane-view.plist" not in names
    # ...the daemon, which needs no extra, is untouched.
    assert "claudlobby-plane-daemon.service" in names
    # ...and a unit composed before the extra was removed is pruned, or the
    # next setup run enrols the crash loop from stale files.
    (out / "claudlobby-plane-view.service").write_text("[Unit]\n")
    compose_host_timers(Paths(root=root, package=git_package(root)))
    assert not (out / "claudlobby-plane-view.service").exists()


def test_extra_available_reads_the_REAL_interpreter_both_ways():
    """The gate pins above monkeypatch the decision; this pins the DETECTOR,
    against a module that genuinely is not importable and one that genuinely
    is. A gate fed by a detector nobody exercised is the shape where the
    compositor would keep composing a unit that cannot start."""
    import pytest as _pytest

    assert sw.extra_available("plane-ui") is True   # the dev venv has it
    assert sw.extra_available("no-such-extra") is True   # nothing declared
    _pytest.MonkeyPatch().context()
    mp = _pytest.MonkeyPatch()
    try:
        mp.setitem(sw._EXTRA_MODULES, "plane-ui",
                   ("claudlobby_definitely_not_installed_xyz",))
        assert sw.extra_available("plane-ui") is False
        assert sw.missing_extra("plane-view") == "plane-ui"
        assert sw.missing_extra("plane-daemon") == ""
    finally:
        mp.undo()


def test_the_table_names_the_release_extra_when_it_is_missing(
        tmp_path, monkeypatch):
    """The other half of F1: the switch table stops saying "on". A row that
    claims a service is running when no unit exists sends a reader to debug
    supervision instead of preparing the runtime lock with the required dependencies."""
    from claudlobby import switches as _sw

    monkeypatch.setattr(_sw, "extra_available", lambda extra: False)
    rows = _resolve(tmp_path)
    st = _state(rows, "plane-view")
    assert st.on is False and st.unknown is False
    assert "plane-ui" in st.source
    assert "[plane-ui] dependencies" in st.arm and "runtime lock" in st.arm
    assert "[plane-ui] dependencies" in _sw.format_table(rows)
    assert st.as_dict()["arm"] == st.arm
    assert st.as_dict()["label"] == "off"


def test_the_composer_arming_tables_are_derived_not_listed():
    """The registry is the one place a knob's spelling lives. Four copies of
    "what knobs exist" is how the estate ended up with a `.env` full of flags
    nothing read."""
    from claudlobby.composer import FLEET_JOB_ARMING, HOST_JOB_ARMING

    assert FLEET_JOB_ARMING == sw.jobs_with_env(sw.FLEET_JOB)
    # DOOR is in the host list because a DOOR-scoped switch that NAMES a job
    # is a lane inside that job, and the job's script reads the flag by name.
    # Excluding it would leave such a flag unstampable and so unreachable from
    # the timer's closed environment (#1383's shape). The property this test
    # exists for is unchanged: the table is DERIVED from the registry, never
    # hand-listed.
    assert HOST_JOB_ARMING == sw.jobs_with_env(
        sw.HOST_JOB, sw.HOST_SERVICE, sw.DOOR)
    # claude-update (#1768): the staged mode is a DOOR lane inside that timer,
    # so its flag must be stamped there for the same closed-env reason.
    assert set(HOST_JOB_ARMING) == {"plane-expire", "plane-prune", "claude-update"}


def test_the_validator_namespaces_come_from_the_registry():
    """Derived, so a door deleted tomorrow warns without anyone touching the
    validator — and a fleet's own MYTOOL_ENABLED never does."""
    assert sw.namespaces() == {
        "TASK", "PLANE", "SESSION", "SPINDOWN", "PANE", "BOOT",
        # worker-unassigned (#1633): OBSERVABILITY_UNASSIGNED_CHECK existed
        # in claudlobby/_runtime_scripts/fleet-pulse.sh unregistered — the dead-flag sweep could not
        # tell it apart from a fleet's own tooling variable. Registering the
        # switch is what makes this namespace ours to claim.
        "OBSERVABILITY",
        # mcp-package-probe (#1058). The flag is CLAUDLOBBY_-prefixed rather
        # than the more readable MCP_PACKAGE_PROBE_ENABLED on purpose: claiming
        # a namespace means the dead-flag sweep warns about every unregistered
        # <NS>_..._ENABLED in a fleet .env, and "MCP" is an INDUSTRY term, not
        # ours — a fleet's own MCP_GATEWAY_ENABLED would have been reported
        # dead. CLAUDLOBBY_ cannot collide with a fleet's own tooling, which is
        # the bound this test's docstring exists to hold.
        "CLAUDLOBBY",
        # keepalive-limit-resume (#996). keepalive's own knobs already live
        # here (KEEPALIVE_ACTIVE_WINDOW_S, KEEPALIVE_BUSY_PATTERNS), none of
        # them an *_ENABLED key, so claiming it flags no existing setting.
        "KEEPALIVE",
    }
    assert "PLANE_SHADOW_ENABLED" not in sw.env_names()
    assert "PLANE_SHADOW_ENABLED" in sw.RETIRED
    assert "STARTUP_BOOTSTRAP_ENABLED" not in sw.env_names()
    assert "STARTUP_BOOTSTRAP_ENABLED" in sw.RETIRED
    assert "STARTUP_BOOTSTRAP_ENABLED" not in (REPO / "claudlobby/_runtime_scripts/lib-common.sh").read_text()


def test_doctor_switches_requires_current_configuration_and_prints_host_rows(current_runtime, capsys, tmp_path):
    """The host door prints host rows without needing a fleet-scoped answer.

    Current `host doctor` reads the ACTIVATED configuration, so a host with no
    active configuration is refused explicitly (never an empty table at rc 0:
    that silence is what this door exists to remove), and an active host prints
    its host rows. The resolver-level "no fleet named" behaviour stays pinned
    by test_a_host_run_says_UNKNOWN_for_a_fleet_it_never_read."""
    root, _, _, _ = current_runtime
    current = root / "state/config.json"
    saved = current.read_bytes()
    current.unlink()
    try:
        refused = _cli_current(capsys, root, "host", "doctor", "--switches")
        assert refused.returncode == 4
        assert "current doctor configuration cannot be read" in refused.stderr
        assert "=== switches ===" not in refused.stdout
    finally:
        current.write_bytes(saved)
    r = _cli_current(capsys, root, "host", "doctor", "--switches")
    assert r.returncode == 0, r.stderr
    assert "plane-daemon" in r.stdout and "update-siblings" in r.stdout
    if sys.platform == "darwin":
        assert "orphan-browser-reaper: OFF on macOS" in r.stdout


# ---------------------------------------------------------------------------
# the fold: a switch names its REAL carrier (F2)
# ---------------------------------------------------------------------------


def test_every_switch_declares_a_carrier_and_derives_its_two_lines():
    """The first build hand-wrote arm/disarm, and four rows named a carrier
    that cannot reach the door they gate — which is worse than no table: you
    write the flag, watch nothing happen, and conclude the door is broken. The
    carrier is declared; the lines are derived from it."""
    for s in sw.SWITCHES:
        assert s.carrier, s.key
        assert s.arm == sw._carrier_lines(s)[0]
        assert s.disarm == sw._carrier_lines(s)[1]
        if s.carrier == sw.ENROLL_HOST and s.config_extra:
            assert s.config_extra in s.arm
        if s.carrier in (sw.ENV_FLEET, sw.ENV_HOST, sw.BOT_CONF):
            assert s.env, f"{s.key}: an env carrier with no variable"
            assert s.env in s.arm and s.env in s.disarm


def test_the_four_corrected_carriers():
    """Each was measured, not argued:

    * `spindown-receipt` run INSIDE a bot session, and spin-down loads the
      bot's own bot.conf. bot.conf is the carrier.
    * `plane-host-probe` is a host timer with no flag of its own; naming the
      estate silencer as its arm pointed at a variable no unit carries.
    * `plane-recording` keeps the .env tier — and the composer now carries the
      resolved value to BOTH places that cannot read a tier themselves.
    """
    assert sw.by_key("spindown-receipt").carrier == sw.BOT_CONF
    assert sw.by_key("plane-host-probe").carrier == sw.ENROLL_HOST
    assert "PLANE_EMIT_DISABLED" not in sw.by_key("plane-host-probe").arm
    assert sw.by_key("plane-recording").carrier == sw.ENV_FLEET
    for key in ("spindown-receipt",):
        # whichever direction is the non-default one names the carrier: an
        # opt-in says it in `arm`, an opt-out in `disarm`.
        sd = sw.by_key(key)
        assert "bots.NAME.env:" in (sd.arm if sd.polarity == sw.OPT_IN
                                    else sd.disarm)


@pytest.mark.harness
def test_the_silencer_reaches_the_bot_conf_AND_the_timer_units(tmp_path):
    """F2's live half. A fleet that silences the plane silenced `generate` and
    nothing else: a timer sources no .env at all, so every door the fleet
    actually runs kept recording. An off switch that reaches one of its doors
    is not an off switch."""
    root, _ = _generate_switch_fleet(tmp_path, tier="PLANE_EMIT_DISABLED=1\n")
    conf = (root / "runtime/bots/worker/bot.conf").read_text()
    unit = (root / "runtime/fleet/timers/com.sw.task-recheck.service").read_text()
    assert "export PLANE_EMIT_DISABLED=1" in conf.splitlines()
    assert "Environment=PLANE_EMIT_DISABLED=1" in unit.splitlines()


# ---------------------------------------------------------------------------
# the chunk-O fold: a knob that restores a data-losing send is NAMED (F8)
# ---------------------------------------------------------------------------


def test_pane_send_chunking_is_a_registered_switch(tmp_path):
    """`PANE_SEND_CHUNK_BYTES=0` restores the pre-#1493 single send — the one
    that lost the head of 94 of 180 large dispatches in a week — and it reaches
    a live bot through `fleet.yaml env:` -> bot.conf like any other session
    knob. "Nobody would set that" is a hope, not a mechanism; the registry is
    the mechanism.

    It is an opt-OUT whose value is a BYTE CAP rather than a boolean, which the
    polarity already handles correctly: only an exact `0` is off, so `900`,
    `450` and an empty assignment all leave chunking on."""
    s = sw.by_key("pane-send-chunking")
    assert s.polarity == sw.OPT_OUT and s.scope == sw.DOOR
    assert s.env == "PANE_SEND_CHUNK_BYTES"
    # bot.conf, for the session-door reason: the door runs inside a bot session,
    # whose shell reads bot.conf last.
    assert s.carrier == sw.BOT_CONF
    assert "bots.NAME.env:" in s.disarm
    # ...and the `what` says BOTH carriers, because a host-side sender (a hand
    # run, a timer's dispatch) reads the host or root .env instead.
    assert "byte cap" in s.what and "host or root .env" in s.what

    rows = _resolve(tmp_path)
    assert _state(rows, "pane-send-chunking").on is True
    # a byte cap that is not 0 is still ON — the polarity must not read "set"
    # as "armed"
    assert _state(_resolve(tmp_path / "cap", "PANE_SEND_CHUNK_BYTES=450\n"),
                  "pane-send-chunking").on is True
    off = _state(_resolve(tmp_path / "off", "PANE_SEND_CHUNK_BYTES=0\n"),
                 "pane-send-chunking")
    assert off.on is False and off.label == "off"


def test_chunking_off_reaches_status_header_and_the_table(tmp_path):
    """The other half of F8: named where the operator looks. A dispatch that
    arrives TAIL ONLY has lost its envelope and its task id, so the row can
    never be reported against and never closes — which is a reaction that does
    not happen, not a slower one."""
    from claudlobby.status import switches_off_note

    rows = _resolve(tmp_path, "PANE_SEND_CHUNK_BYTES=0\n")
    st = _state(rows, "pane-send-chunking")
    assert st in sw.target_workflow_off(rows)
    assert "pane-send-chunking off on demo" in switches_off_note("demo", rows)
    assert "pane-send-chunking" in sw.summary_line(rows)
    assert "pane-send-chunking" in sw.format_table(rows)


def test_the_lib_door_and_the_registry_spell_the_knob_the_same_way():
    """The shell reads the variable and the table describes it; a rename on one
    side and not the other is how the estate ended up with flags nothing read.
    Pinned against the door's own source, not a second list."""
    body = (REPO / "claudlobby/_runtime_scripts" / "lib-common.sh").read_text()
    assert "PANE_SEND_CHUNK_BYTES" in body
    # the loud line the fold added, so an off switch is visible in the logs of
    # the host it is off on
    assert "chunking OFF (PANE_SEND_CHUNK_BYTES=0)" in (REPO / "claudlobby/standalone/pane_send.py").read_text()
    assert "pane-send-chunking" in body   # the door points at its registry row


# ---------------------------------------------------------------------------
# the fold: the host table admits what it did not read (F5)
# ---------------------------------------------------------------------------


def test_a_host_run_says_UNKNOWN_for_a_fleet_it_never_read(tmp_path):
    """`resolve(paths, fleet=None)` reported fleet-scoped switches as their
    shipped default with `set by: shipped default` — an assertion about a
    scope nobody opened, which is the unreachable-is-not-empty defect wearing
    a table. The host rows are still true; the fleet rows say so."""
    root = _root(tmp_path)
    rows = sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), None)
    st = _state(rows, "task-recheck")
    assert st.unknown and st.unknown_reason == "no-fleet"
    assert st.source == "?" and "no fleet named" in st.detail
    # the host-scoped rows are NOT degraded — they were read
    assert _state(rows, "plane-prune").unknown is False
    assert _state(rows, "plane-daemon").unknown is False
    # ...an unknown never reaches status's header (naming a door off when we
    # could not read it is the fabrication the rule exists to stop) and never
    # counts as "turned off here".
    assert sw.target_workflow_off(rows) == []
    assert "turned off here" not in sw.summary_line(rows)
    assert "no fleet named" in sw.summary_line(rows)
    assert "set by: ?" in sw.format_table(rows)


def test_an_unknown_row_prints_BOTH_directions(tmp_path):
    """We do not know which way it is set, so printing one line would be
    picking a side."""
    root = _root(tmp_path)
    text = sw.format_table(sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), None))
    block = text[text.index("task-recheck"):]
    assert "arm: unset TASK_RECHECK_ENABLED" in block
    assert "turn off: TASK_RECHECK_ENABLED=0" in block


def test_plane_doctor_and_doctor_switches_agree_on_one_fleet(current_runtime, capsys):
    """The plane subset discarded the --fleet it was given, so the two doors
    answered differently about the same fleet — one read the fleet tier, the
    other reported the shipped defaults."""
    root, _, _, _ = current_runtime
    (root / ".env").write_text("PLANE_EMIT_ENABLED=0\n")
    doc = _cli_current(capsys, root, "host", "doctor", "--switches")
    pln = _cli_current(capsys, root, "plane", "doctor")
    import re

    assert doc.returncode == 0, doc.stderr
    row = re.compile(r"^\s+registry-scan\s+(\S+)", re.M)
    for out in (doc.stdout, pln.stdout):
        states = row.findall(out)
        assert states, out
        assert set(states) == {"off"}, out


# ---------------------------------------------------------------------------
# the fold: one gate helper (F6)
# ---------------------------------------------------------------------------


def _gate(tmp_path: Path, value: str | None):
    import os

    script = tmp_path / "g.sh"
    script.write_text(
        f'. "{REPO}/claudlobby/_runtime_scripts/lib-common.sh"\n'
        'set +e\n'
        'switch_is_on DEMO_ENABLED demo-door "nothing will happen" || echo OFF\n'
    )
    env = {k: v for k, v in os.environ.items() if k != "DEMO_ENABLED"}
    if value is not None:
        env["DEMO_ENABLED"] = value
    return subprocess.run(["/bin/bash", str(script)], capture_output=True,
                          text=True, env=env, timeout=60)


@pytest.mark.parametrize("value,off", [
    (None, False), ("", False), ("1", False), ("true", False),
    ("00", False), ("0", True),
])
def test_switch_is_on_owns_polarity(tmp_path, value, off):
    """Four launchers hand-rolled `[ "${X:-1}" = "0" ]` and its loud line. One
    definition, because a copy is how a flag comes to mean something different
    in bash from what the table an operator reads says it means. Empty is a
    win at its tier (#1213) and is NOT a 0 — same rule as resolves_to."""
    r = _gate(tmp_path, value)
    assert ("OFF" in r.stdout) is off
    assert ("demo-door: OFF here" in r.stderr) is off
    if off:
        assert "nothing will happen" in r.stderr


@pytest.mark.parametrize("script,var", [
    ("claudlobby/_runtime_scripts/plane-expire.sh", "PLANE_EXPIRE_ENABLED"),
    ("claudlobby/_runtime_scripts/plane-prune.sh", "PLANE_PRUNE_ENABLED"),
    ("claudlobby/_runtime_scripts/spin-down-bot.sh", "SPINDOWN_RECEIPT_ENABLED"),
])
def test_the_remaining_shell_launchers_call_the_shared_gate(script, var):
    body = (REPO / script).read_text()
    assert f"switch_is_on {var}" in body
    assert f'"${{{var}:-1}}" = "0"' not in body


# ---------------------------------------------------------------------------
# the fold: the docs are a rendered copy, not a hand-kept one (F8)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc", sorted(sw.DOC_BLOCKS))
def test_the_doc_switch_tables_ARE_the_registrys_render(doc):
    """Three hand-written tables were a fourth copy of the registry, and the
    estate's recurring defect is a copy drifting (#892/#1143) — two of them
    were already wrong about the session-door carrier. The block is
    generated; regenerate with `claudlobby host doctor --switches --markdown`."""
    text = (REPO / doc).read_text()
    assert sw.DOC_BEGIN in text, f"{doc}: no generated block"
    body = text[text.index(sw.DOC_BEGIN):
                text.index(sw.DOC_END) + len(sw.DOC_END)]
    assert body == sw.format_markdown(**sw.DOC_BLOCKS[doc]), (
        f"{doc} is stale — regenerate:"
        " claudlobby host doctor --switches --markdown")


def test_the_markdown_render_is_state_free(tmp_path):
    """A doc describes what SHIPS. Rendering this host's state into it would
    make every operator's checkout differ from the repo."""
    a = sw.format_markdown()
    (tmp_path / ".env").write_text("TASK_RECHECK_ENABLED=0\n")
    assert sw.format_markdown() == a
    assert "unknown" not in a and "shipped default" not in a


def test_doctor_switches_markdown_prints_every_block(tmp_path):
    r = _cli(_root(tmp_path), "host", "doctor", "--switches", "--markdown")
    assert r.returncode == 0, r.stderr
    for doc in sw.DOC_BLOCKS:
        assert doc in r.stdout
    assert r.stdout.count(sw.DOC_BEGIN) == len(sw.DOC_BLOCKS)


def test_claudna_switch_carriers_and_export_enrollment(tmp_path):
    for key in ("claudna-session-summary", "claudna-harvest", "claudna-precompact-reflect"):
        row = sw.by_key(key)
        assert (row.scope, row.polarity, row.carrier) == (
            sw.DOOR,
            sw.OPT_IN,
            sw.COMPOSE_BOT,
        )
        assert row.config.startswith("claudna.")
    export = sw.by_key("session-export")
    assert (export.scope, export.polarity, export.carrier) == (
        sw.FLEET_JOB,
        sw.OPT_OUT,
        sw.ENV_FLEET,
    )
    assert export.env == "SESSION_EXPORT_ENABLED" and export.job == "session-export"
    assert sw.jobs_with_env(sw.FLEET_JOB)["session-export"] == (
        "SESSION_EXPORT_ENABLED",
    )
    root = _root(tmp_path)
    p = root / "fleet.yaml"
    text = p.read_text()
    text = (
        text.replace("    worker:", "    worker:\n      claudna: {harvest: true}")
        + "    helper:\n      expertise: [software-engineering]\n"
    )
    p.write_text(text)
    fleet, _ = load_fleet(p)
    row = _state(
        sw.resolve(Paths(root=root, fleet_dir=root, package=source_package()), fleet),
        "claudna-harvest",
    )
    assert row.on is True and "1 of 2" in row.source and "claudna.harvest" in row.source
