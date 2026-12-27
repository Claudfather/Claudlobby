"""Source scaffolding commands; bot create does not compose or enroll."""

from __future__ import annotations

import logging
import os
import re
import shlex
from types import SimpleNamespace

from ._helpers import _resolve_paths

log = logging.getLogger("claudlobby")

# Why ``bot create`` writes nothing in a state, and what to do instead.
_REFUSED = {
    # An update refuses a bot that only the team's file names, and so every later update with it.
    "runs": ("The team {team} already runs on this computer. bot create is for a team that has not started yet",
             "write the bot's name and settings in a file of its own, then plan it with claudlobby --fleet {team} "
             "bot add --config FILE"),
    # A start was prepared from the files as they are: it refuses once one of them changes, or leaves the change out.
    "starting": ("A start on this computer is not finished",
                 "claudlobby host update status says what it waits for. Once it is done, run bot create again"),
    "older": ("This computer still has an older kind of installation, whose conversion refuses changed files",
              "convert it first: documentation/fleet-update-lifecycle.md, Converting an existing sealed host"),
    "elsewhere": ("{root} belongs to another installation than this claudlobby's",
                  "run bot create with the claudlobby of that installation"),
}


def _state(paths, team):
    """What the computer is to the team: ``new``, it can make its first start; ``beside``, it runs without the team; or
    one that ``bot create`` refuses. Raises with the cause when it can't be read, or can make no first start."""
    from ..active_config import read_current_config
    from ..git_update import _pending, read_update
    from ..update_operation import _fresh_root
    state, installation = paths.root / "state", paths.package.installation
    runs = os.path.lexists(state / "config.json")
    if installation is None:  # A checkout of the source. Every installation has that lock, before its first start too.
        if any(os.path.lexists(state / name) for name in ("runtime-use.lock", "update.json", "config.json")):
            return "elsewhere"
    else:
        record = read_update(installation)
        starts = {file for scope in ("initialization_scope", "addition_scope")
                  for file in ((record or {}).get(scope) or {}).get("manifests", ())}
        if (record is not None and not runs) or (_pending(record) and str(paths.root / "local" / team / "fleet.yaml") in starts):
            return "starting"
        if runs:
            return "runs" if team in read_current_config(paths.root, installation=installation)["fleets"] else "beside"
    if os.path.lexists(state / "selected-release.json"):
        return "older"
    _fresh_root(SimpleNamespace(root=paths.root))  # What the first start itself asks.
    return "new"


def _may_write(paths, team):
    """Whether the computer runs already, where a bot may be written into the team's file; refuses where it may not."""
    from ..command_result import CommandFailure
    from ..team_add import NAME
    if not isinstance(team, str) or not NAME.fullmatch(team):
        raise CommandFailure("conflict", f"No team starts under the name {team!r}; nothing was written.",
                             hint=f"in {paths.fleet_yaml}, give it a name in quotes, of letters, digits, - and _, that "
                             "begins with a letter or a digit")
    try:
        here = _state(paths, team)
    except (OSError, ValueError, RuntimeError) as exc:
        raise CommandFailure("conflict", f"This computer can't take in a team as it is: {exc}. Nothing was written.") from exc
    if here in _REFUSED:
        why, instead = (text.format(team=team, root=paths.root) for text in _REFUSED[here])
        raise CommandFailure("conflict", f"{why}; nothing was written.", hint=instead)
    return here == "beside"


def _next_step(paths, team, runs):
    """What gets the team with its new bot further from here, for the operator: lines, the commands indented."""
    root, folder, place, installation = paths.root, paths.source_dir, paths.root / "local" / team, paths.package.installation
    program = "claudlobby" if installation is None else shlex.quote(str(installation.bin / "claudlobby"))
    cli, file = f"{program} --root {shlex.quote(str(root))}", shlex.quote(str(place / "fleet.yaml"))
    lines = [f"Review {paths.fleet_yaml}."]
    if folder != place:
        # The .env in the data root is every team's.
        beside = "library and projects.yaml" if folder == root else "library, projects.yaml and .env"
        lines.append(f"Then move the team to {place}, where the commands below read it: its fleet.yaml, and its own "
                     f"{beside} where it has them. Leave no copy of the fleet.yaml behind.")
    if paths.legacy_overlay_voices.is_dir():
        lines.append(f"What lies in its voices folder, {paths.legacy_overlay_voices}, belongs in {place / 'library/voices'}. "
                     "Move it there too, and leave no empty folder behind.")
    if runs:
        return (*lines, "This computer already runs, so this team is added to it. From an operator shell, plan that:",
                f"  mv {file} FILE", f"  {cli} fleet add --config FILE",
                f"FILE is a new file of your own, outside {root}. Everything else stays in {place}, where the team finds "
                "it. The plan prints how to start it.")
    if installation is None:
        lines.append(f"{root} has no installation yet. Prepare one with step 1 of documentation/getting-started.md. "
                     "Then, with the claudlobby of that installation:")
    else:
        lines.append("No team has started on this computer yet. From an operator shell, prepare its first start, then "
                     "start it:")
    return (*lines,
            f"  {cli} --fleet {team} fleet setup --config {file} --install-directory NATIVE_DIRECTORY --plan-only",
            f"  {cli} host update continue",
            "NATIVE_DIRECTORY is the one you chose from install_directories in what host setup printed.")


_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


def cmd_new_bot(args):
    """Author one bot declaration through the existing stanza and voice owners."""
    import sys
    import yaml
    from ..command_result import CommandFailure, CommandOutput
    from ..context import generated_selectors, load_context, resolve_paths
    from ..dotenv import set_key
    from ..newbot import (FleetYamlEditError, NewBotInputs, insert_bot_stanza,
                          interactive_collect, materialize_voice, render_stanza,
                          token_env_refusal)
    from ..paths import InvalidPathSelector
    from .setup import _write_config

    if args.seed:
        raise CommandFailure("conflict", "seed fleet source cannot be edited")
    if args.json and args.interactive:
        raise CommandFailure("invalid_argument", "JSON bot creation requires complete flags")
    if args.voice and args.voice_text:
        raise CommandFailure("invalid_argument", "choose --voice or --voice-text")
    for old in ("mcp", "integrations"):
        if getattr(args, old, None) is not None:
            raise CommandFailure("invalid_argument", f"--{old} is now --connectors, which gives the bot a service's server and its guide",
                                 hint="for the guide alone, write `- NAME: {server: false}` under the bot's `connectors:` in fleet.yaml")
    if args.interactive or (not args.name and not args.json and sys.stdin.isatty()):
        interactive = True
    else:
        interactive = False
        if not args.name or not args.expertise:
            raise CommandFailure("invalid_argument", "--name and --expertise are required")
        if not args.dry_run and not args.yes and (args.json or not sys.stdin.isatty()):
            raise CommandFailure("invalid_argument", "noninteractive creation requires --yes or --dry-run")

    try:
        fleet, _ = generated_selectors(fleet=args.fleet, seed=False)
        paths = resolve_paths(root=args.root, fleet=fleet, seed=False)
        context = load_context(paths, fleet=fleet)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid root or fleet selector") from exc
    except FileNotFoundError as exc:  # Its words name a place and quote nothing.
        raise CommandFailure("conflict", f"There is no team file to write the bot into: {exc}",
                             hint="put the team's fleet.yaml at local/TEAM/fleet.yaml in the data root, where TEAM is "
                             "the team's name, then run bot create again") from exc
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise CommandFailure("conflict", "fleet source cannot be loaded") from exc
    team = context.fleet.name
    _may_write(paths, team)

    if interactive:
        try:
            inp = interactive_collect(paths)
        except (EOFError, KeyboardInterrupt) as exc:
            raise CommandFailure("invalid_argument", "interactive bot creation was interrupted") from exc
    else:
        def csv(value):
            return [item.strip() for item in value.split(",") if item.strip()] if value else None

        inp = NewBotInputs(
            name=args.name, expertise=csv(args.expertise) or [], voice=args.voice,
            mission=args.mission, model=args.model, effort=args.effort, account=args.account,
            connectors=csv(args.connectors), skills=csv(args.skills), guardrails=csv(args.guardrails),
            protocols=csv(args.protocols), resources=csv(args.resources),
            lessons=csv(args.lessons),
            remote_control=args.remote_control,
            dangerously_skip_permissions=True if args.dangerously_skip_permissions else None,
            extra_flags=csv(args.extra_flags), scope_org=args.scope_org,
            scope_repos=csv(args.scope_repos),
            scope_snowflake_targets=csv(args.scope_snowflake_targets), team=args.team,
            telegram_handle=args.telegram_handle,
            token_env=args.token_env or (
                f"TELEGRAM_TOKEN_{args.name.upper().replace('-', '_')}"
                if args.telegram_handle else None),
            require_mention=(args.require_mention if args.require_mention is not None
                             else True if args.telegram_handle else None),
            chat_id=args.chat_id, startup_prompt=args.startup_prompt,
        )
        if args.voice_text:
            inp.voice_text = args.voice_text
            inp.voice = f"voices/{inp.name}.md"

    if not inp.name or not _SLUG_RE.fullmatch(inp.name) or not inp.expertise:
        raise CommandFailure("invalid_argument", "bot name or expertise is invalid")
    if (refusal := token_env_refusal(inp.token_env, inp.name)) is not None:
        raise CommandFailure("invalid_argument", refusal)
    if inp.name in context.fleet.bots:
        raise CommandFailure("conflict", f"bot is already declared: {inp.name}")
    if inp.team and inp.team not in context.fleet.teams:
        raise CommandFailure("invalid_argument", f"team is not declared: {inp.team}")
    try:
        paths.assert_writable(paths.fleet_yaml)
        backup = paths.fleet_yaml.with_suffix(".yaml.bak")
        paths.assert_writable(backup)
        if paths.fleet_yaml.resolve() != paths.fleet_yaml or backup.resolve() != backup:
            raise CommandFailure("conflict", "fleet source or backup is redirected")
        if inp.voice_text:
            voice_path = paths.overlay_voices / f"{inp.name}.md"
            paths.assert_writable(voice_path)
            if voice_path.resolve() != voice_path or voice_path.exists() or voice_path.is_symlink():
                raise CommandFailure("conflict", "fleet voice source already exists")
            legacy = paths.legacy_overlay_voices / f"{inp.name}.md"
            if legacy.exists() or legacy.is_symlink():
                raise CommandFailure("conflict", "fleet voice source already exists at the old voices/ path")
        if inp.telegram_token:
            set_key(paths.env_file, inp.token_env, inp.telegram_token, check_only=True)
            paths.assert_writable(paths.env_file)
            if paths.env_file.resolve() != paths.env_file:
                raise CommandFailure("conflict", "fleet token tier is redirected")
        stanza = render_stanza(inp)
        new_text = insert_bot_stanza(paths.fleet_yaml, stanza, team=inp.team)
        yaml.safe_load(new_text)
    except (ValueError, OSError, FleetYamlEditError, yaml.YAMLError) as exc:
        raise CommandFailure("conflict", "bot declaration cannot be authored in the selected fleet") from exc

    data = {"fleet": team, "bot": inp.name, "fleet_yaml": str(paths.fleet_yaml),
            "stanza": stanza, "dry_run": args.dry_run, "written": False,
            "voice_path": str(paths.overlay_voices / f"{inp.name}.md") if inp.voice_text else None,
            "next_step": None}
    if args.dry_run:
        return CommandOutput(data, lines=(stanza.rstrip(), "dry run: no source written. Without --dry-run, bot create "
                                          "also prints the commands that come next."))
    if not args.yes and input("\nWrite to fleet.yaml? [Y/n]: ").strip().lower() not in ("", "y", "yes"):
        raise CommandFailure("conflict", "bot creation declined; no source written")

    runs = _may_write(paths, team)  # Again: a person may have answered questions for a while.
    try:
        _write_config(backup, paths.fleet_yaml.read_bytes(), replace=True)
        if inp.voice_text:
            materialize_voice(paths, inp.name, None, inp.voice_text)
        # A temporary file beside each (created owner-only), then a rename: a reader
        # or a crash never meets a truncated file, and the token never reaches a file
        # another account can read, even through a descriptor opened earlier.
        if inp.telegram_token:
            set_key(paths.env_file, inp.token_env, inp.telegram_token)
        _write_config(paths.fleet_yaml, new_text.encode("utf-8"), replace=True)
    except OSError as exc:
        raise CommandFailure("unavailable", "bot source write did not complete; inspect authored files") from exc
    guidance = _next_step(paths, team, runs)
    data.update(written=True, next_step="\n".join(guidance))
    return CommandOutput(data, lines=(stanza.rstrip(), f"updated {paths.fleet_yaml}", *guidance))
