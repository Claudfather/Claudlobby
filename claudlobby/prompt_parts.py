"""Measure a bot's composed CLAUDE.md and say which source each part came from.

The composer renders once. Each block it takes from a source file, a library
block or a manager's charter, is then looked for in that render as written, so
the total is what activation would install and composition is not changed.
Sizes are characters, the unit of Claude Code's warning line for an instruction
file.

``rest`` is what the template and the fleet configuration add around the
blocks. ``unattributed`` is the size, at source, of blocks that are not in the
render as written; it comes out of ``rest``, so parts, rest and unattributed
always add up to the total. A template override that leaves a section out
shows that section's sources there.

``growth`` compares two files instead, one of which may be of an older version
whose sources are gone. So it knows a part by its heading, not by its source.
"""

from __future__ import annotations

import os
from pathlib import Path
import re

from .composer import (_bot_template_context, _expand, _expand_item, claude_md_items,
                       compose_claude_md, compose_fleet_ops_orientation,
                       resolve_effective_protocols, resolve_effective_skills,
                       resolve_skill_sources)
from .loader import _demote_headings, load_voice, parse_expertise_file
from .shown_text import something_to_see, without_hidden

WARN_CHARS = 150_000
LARGEST = 5
COLUMNS = ("chars", "kind", "name", "tier", "path")
_HEADING = re.compile(r"(#{1,3})[ \t]+(\S.*)")
_FENCE = re.compile(r"\s*(`{3,}(?!.*`)|~{3,})")


def _blocks(bot, fleet, paths):
    """Yield (kind, source file, text) for each block the render takes from a source file."""
    ctx = _bot_template_context(bot, fleet, paths)
    is_manager = bot.bot_id in fleet.manager_bots()
    for area in bot.expertise:
        path = paths.find_library_file("expertise", area, ".md")
        item = None if path is None else parse_expertise_file(path)
        if item is not None:
            yield "expertise", path, _expand(item.body, ctx)
    if bot.voice:
        path = paths.find_voice_file(bot.voice)
        item = None if path is None else load_voice(path)
        if item is not None:
            yield "voice", path, _expand_item(item, ctx).body
    # A manager's CLAUDE.md holds the charter, its headings two levels down; a worker's only names the file.
    if fleet.mission and fleet.mission_file and is_manager:
        charter = paths.fleet_config_dir / fleet.mission_file
        if charter.is_file():
            yield "charter", Path(os.path.normpath(charter)), _demote_headings(_demote_headings(charter.read_text()))
    protocols = resolve_effective_protocols(bot, fleet, paths, is_manager=is_manager)
    for kind, items in claude_md_items(bot, paths, ctx, protocol_names=protocols).items():
        for item in items:
            yield kind, item.source_path, item.body
    orientation = compose_fleet_ops_orientation(bot, fleet, paths)
    skills = resolve_effective_skills(bot, fleet, paths, is_manager=is_manager)
    source = resolve_skill_sources(paths, skills, lambda _message: None)["fleet-ops"]
    yield "skills", source / "SKILL.md", orientation


def _as_rendered(text):
    """A block as the composer leaves it: trimmed, its blank runs collapsed."""
    text = text.strip()
    while "\n\n\n\n" in text:
        text = text.replace("\n\n\n\n", "\n\n\n")
    return text


def _found(rendered, texts):
    """Which texts the render holds, each on its own span, the longest placed first."""
    taken = []
    found = [False] * len(texts)
    for index in sorted(range(len(texts)), key=lambda i: -len(texts[i])):
        length = len(texts[index])
        start = rendered.find(texts[index])
        while start >= 0 and any(start < end and begin < start + length for begin, end in taken):
            start = rendered.find(texts[index], start + 1)
        if start >= 0:
            taken.append((start, start + length))
            found[index] = True
    return found


def _part(paths, kind, source, text):
    """Name a block the way an operator would change it."""
    library = paths.package.library
    if source.is_relative_to(library):
        tier, shown = "shipped", (Path(library.name) / source.relative_to(library)).as_posix()
    elif source.is_relative_to(paths.source_dir):
        tier, shown = "fleet", source.relative_to(paths.source_dir).as_posix()
    else:
        tier, shown = "other", str(source)
    name = source.parent.name if source.name == "SKILL.md" else source.stem
    return {"kind": kind, "name": name, "tier": tier, "path": shown, "chars": len(text)}


def _by_size(parts):
    return sorted(parts, key=lambda part: (-part["chars"], part["kind"], part["name"]))


def _rows(parts):
    """The parts as rows under ``COLUMNS``: a key on every value would double the record."""
    return [[part[column] for column in COLUMNS] for part in parts]


def _installed_matches(path, rendered):
    try:
        return path.read_text(encoding="utf-8") == rendered
    except (OSError, UnicodeDecodeError):
        return None


def _measure(bot, fleet, paths, full):
    rendered = compose_claude_md(bot, fleet, paths)
    blocks = [(kind, source, _as_rendered(text)) for kind, source, text in _blocks(bot, fleet, paths)]
    blocks = [block for block in blocks if block[2]]
    held, missing = [], []
    for block, found in zip(blocks, _found(rendered, [text for _, _, text in blocks])):
        (held if found else missing).append(_part(paths, *block))
    held, missing = _by_size(held), _by_size(missing)
    attributed = sum(part["chars"] for part in held)
    unattributed = min(sum(part["chars"] for part in missing), len(rendered) - attributed)
    report = {"state": "measured", "chars": len(rendered), "warn_chars": WARN_CHARS,
              "columns": list(COLUMNS), "largest": _rows(held[:LARGEST]),
              "rest": len(rendered) - attributed - unattributed,
              "unattributed": unattributed,
              "installed_matches": _installed_matches(
                  paths.bot_runtime(bot.bot_id) / "CLAUDE.md", rendered)}
    if full:
        report.update(parts=_rows(held), not_found=_rows(missing))
    return report


def size_report(bot, fleet, paths, *, full=False):
    """The size record ``bot show`` prints. A render that fails reads unknown."""
    try:
        return _measure(bot, fleet, paths, full)
    except Exception as error:  # the size is one field: the rest of bot show must answer
        reason = f"{type(error).__name__}: {' '.join(str(error).split())}"
        return {"state": "unknown", "reason": reason[:200]}


def size_lines(report):
    """The same record as lines of text."""
    if report["state"] != "measured":
        return [f"CLAUDE.md size: unknown ({report['reason']})."]
    installed = {True: "installed file matches a fresh render",
                 False: "installed file differs from a fresh render",
                 None: "no readable installed file"}[report["installed_matches"]]
    lines = [f"CLAUDE.md: {report['chars']} characters (warning line {report['warn_chars']}); "
             f"rest {report['rest']}, unattributed {report['unattributed']}; {installed}."]
    for label, key in (("", "parts" if "parts" in report else "largest"), ("not found: ", "not_found")):
        lines.extend(f"  {label}{chars} {kind} {name} ({tier} {path})"
                     for chars, kind, name, tier, path in report.get(key, []))
    return lines


def _heading_name(words):
    """A heading's words on one line, without hidden characters."""
    name = " ".join(filter(None, map(without_hidden, words.split())))
    return name if something_to_see(name) else "a heading with nothing to see"


def _by_heading(text):
    """Cut a CLAUDE.md at its headings down to ``###``: {name: [text, ...]}, every character in one of them.

    A ``###`` part is named after the heading it stands under, too. A line that looks like a heading inside a
    code block is text.
    """
    parts, above, fence = {}, "", ""
    current = parts["above the first heading"] = [""]
    for line in text.splitlines(keepends=True):
        mark = _FENCE.match(line)
        heading = None if fence or mark else _HEADING.match(line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and line.strip() == mark[1]:
            fence = ""
        if heading:
            name = _heading_name(heading[2])
            if len(heading[1]) < 3:
                above = name
            elif above:
                name = f"{above}: {name}"
            current = parts.setdefault(name, [])
            current.append("")
        current[-1] += line
    return parts


def _pairs(name, before, after):
    """The parts with one heading as (name, characters before, characters after); a new one has None before.

    A heading can stand more than once. A part that kept its text is known by it. The others belong together in
    their order while there are as many as before; if not, they are counted as one, and the name says so.
    """
    left, rest = list(before), []
    for place, text in enumerate(after, 1):
        if text in left:
            left.remove(text)
        else:
            rest.append((name if len(after) == 1 else f"{name} ({place} of {len(after)})", len(text)))
    if left and rest and len(left) != len(rest):
        return [(f"{name} (all parts with this heading: {len(before)} before, {len(after)} after)",
                 sum(map(len, left)), sum(size for _, size in rest))]
    return [(label, len(left[at]) if left else None, size) for at, (label, size) in enumerate(rest)]


def growth(before, after):
    """The parts that are larger in the second CLAUDE.md, in characters, the one that grew most first."""
    old = _by_heading(before)
    grew = [{"part": part, "before": was, "after": size} for name, texts in _by_heading(after).items()
            for part, was, size in _pairs(name, old.get(name, []), texts) if size > (was or 0)]
    return sorted(grew, key=lambda row: (row["before"] or 0) - row["after"])
