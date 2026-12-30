"""``workstream open --plan DIR``: a plan's folder becomes the team's goal and one task per slice.

The caller sees the goal and the slices first, and nothing is recorded without one yes: a word at a terminal, or a
second call whose ``--as-shown`` names what the first one showed. ``workstream.dispatch`` has looked at who calls before
this runs.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

from ..command_result import CommandFailure, CommandOutput, missing
from ..finished_tasks import shortened
from ..goal_tasks import TITLE, WORDS
from ..plain_words import visible
from ..plan_folder import FORM, PlanError, read_plan, request_text, task_title
from ..request_ids import canonical_request_id
from . import task_left_out as left_out


def _plan(args):
    try:
        return read_plan(args.plan)
    except PlanError as exc:
        name = visible(Path(args.plan).name) or "."
        raise CommandFailure("invalid_argument", "\n- ".join(
            (f"{name} is not a plan in {FORM}. Nothing was recorded.", *exc.faults)),
            data={"faults": list(exc.faults)}) from exc


def _in_scope(destination, data):
    """What the recording would refuse for its project, its repository or its goal's ID, before anybody is asked."""
    from ..task_operations import _scope_links
    from ..task_queries import TaskQueryError
    from ..workstream_operations import _slug

    try:
        _scope_links(SimpleNamespace(context=destination), None, data["project"], None, data["repo"])
    except TaskQueryError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    if not data["id"]:
        _slug(data["title"])


def _cut(text, limit=TITLE) -> str:
    """Cut before control characters are written out, so no cut falls inside one that is."""
    return visible(shortened(text, limit))


def _given(args) -> dict[str, str]:
    """What the call itself gives beside the plan."""
    return {name: value for name in ("project", "repo", "owner", "next", "id")
            if (value := getattr(args, name)) is not None}


def _shown(plan, given, *, texts_kept) -> tuple[str, ...]:
    lines = [f"The plan {visible(plan.name)}, {len(plan.slices)} slice{'s' * (len(plan.slices) > 1)}, in {FORM}",
             f"Goal: {_cut(plan.title)}"]
    if given:
        lines.append("This call gives: "
                     + " ".join(f"--{name} {shlex.quote(_cut(value, WORDS))}" for name, value in given.items()))
    for one in plan.slices:
        waits = ", ".join(map(str, one.after)) or ("no other slice" if one.words else "nothing")
        words = f", in its words: {_cut(one.words, WORDS)}" if one.words else ""
        lines.append(f"{one.number}. {_cut(one.title)}: {len(one.text.splitlines())} lines, waits for {waits}{words}")
    lines.append("Each task's request is its slice's whole text, which isn't shown here." if texts_kept else
                 "This team's record keeps no texts, so its bots get only the titles from these tasks. "
                 "Send each slice's file with its assignment.")
    if plan.not_read:
        why = ("they are neither the overview (00_….md) nor slices" if len(plan.not_read) > 1
               else "it is neither the overview (00_….md) nor a slice")
        lines.append(f"Not read, because {why} (01_….md): {', '.join(map(visible, plan.not_read))}")
    return (*lines, "Nothing is assigned, delivered or started by this.")


def _ask(args, destination, plan, given, code, shown):
    """One question at the terminal, and before the recording the command that repeats it."""
    from uuid import uuid4

    many = f"these {len(plan.slices)} tasks" if len(plan.slices) > 1 else "this task"
    print(*shown, f"Open the goal and admit {many}? [y/N] ", sep="\n", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() not in ("y", "yes"):
        raise CommandFailure("conflict", "That was no yes, so nothing was recorded.")
    args.request_id = args.request_id or str(uuid4())
    options = [word for name, value in given.items() for word in (f"--{name}", value)]
    again = left_out.command(args, destination.fleet.name, "workstream", "open", "--plan",
                             str(Path(args.plan).expanduser().resolve()), *options, "--as-shown", code)
    print(f"Recording. If no result shows, run this. It admits no task twice:\n  {again}", file=sys.stderr, flush=True)


def _outcome(result, plan) -> tuple[str, ...]:
    many = len(plan.slices)
    goal, all_tasks = result.workstream_ids[0], f"all {many} tasks" if many > 1 else "its task"
    first = (f"On record already, and nothing was added: the goal {goal} with {all_tasks}." if result.replayed
             else f"Recorded: the goal {goal} with {all_tasks}.")
    return (first, *(f"{task_id} {_cut(task_title(plan, one))}"
                     for task_id, one in zip(result.admitted_task_ids, plan.slices, strict=True)),
            "Nobody has them yet: task assign gives one to a bot.")


def open_plan(args, destination, origin, selected, bindings) -> CommandOutput:
    from ..plane.capture_policy import capture_mode, load_capture_config
    from ..request_receipts import semantic_digest
    from ..workstream_operations import WorkstreamError, apply
    from .workstream import _admitted, _inputs

    if args.title is not None:
        raise CommandFailure("invalid_argument", "TITLE and --plan do not go together: the plan names the goal")
    if args.request_id is not None:
        canonical_request_id(args.request_id)
    elif args.as_shown is not None:
        raise CommandFailure("invalid_argument", f"invalid argument: {missing(['--request-id'])}")
    plan = _plan(args)
    args.title, given = visible(plan.title), _given(args)
    data = {**_inputs(args, destination), "repo": args.repo,
            "tasks": [{"title": visible(task_title(plan, one)), "body": request_text(plan, one)}
                      for one in plan.slices]}
    _in_scope(destination, data)
    code = semantic_digest({"recorded": data, "not_read": plan.not_read})[:12]
    texts_kept = capture_mode(load_capture_config(destination.paths.root), destination.fleet.name) == "full"
    shown = _shown(plan, given, texts_kept=texts_kept)
    if args.as_shown is None or args.dry_run:
        if args.json or args.dry_run or sys.stdin is None or not sys.stdin.isatty():
            return CommandOutput(
                {"fleet": destination.fleet.name, "mode": "preview", "recording": "not_attempted", "goal": args.title,
                 "given": given,
                 "tasks": [{"slice": one.number, "file": one.file, "title": visible(one.title),
                            "lines": len(one.text.splitlines()), "waits_for": list(one.after), "words": one.words}
                           for one in plan.slices],
                 "not_read": list(plan.not_read), "texts_kept": texts_kept, "as_shown": code, **selected.provenance},
                release_id=selected.release_id,
                lines=(*shown, "Nothing is recorded yet. If this is right, run the same command again with "
                       f"--as-shown {code} --request-id UUID"))
        _ask(args, destination, plan, given, code, shown)
    elif args.as_shown != code:
        raise CommandFailure("conflict", "--as-shown does not name what this command would show now, so nothing was "
                             "recorded. Look at it again without --as-shown.",
                             hint="If this repeats a call whose end you don't know, claudlobby request show "
                             f"{args.request_id} says what that one recorded.")
    try:
        with _admitted(destination, origin, selected, bindings) as (ctx, release_id):
            result = apply(ctx, "open", data, request_id=args.request_id)
    except WorkstreamError as exc:
        raise CommandFailure(exc.code, str(exc), hint=(
            "The goal and its tasks are recorded together or not at all. Run the same command again, with the same "
            f"--request-id {args.request_id}: it adds what is missing, and no task twice." if exc.code == "unavailable"
            else "This call recorded nothing: no goal and no task.")) from exc
    tasks = [{"slice": one.number, "task_id": task_id, "title": task["title"]}
             for one, task_id, task in zip(plan.slices, result.admitted_task_ids, data["tasks"], strict=True)]
    return CommandOutput({"fleet": destination.fleet.name, "mode": "recorded", **asdict(result), "tasks": tasks,
                          **selected.provenance}, release_id=release_id, lines=_outcome(result, plan))
