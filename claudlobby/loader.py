"""Library file loading with YAML frontmatter.

Library files (protocols, guardrails, resources, lessons, integrations,
post_actions, voices) start with optional YAML frontmatter:

    ---
    title: Multi-Angle Orchestration
    description: Pattern for substrate-shaping decisions
    ---

    For big architectural decisions...

If frontmatter is missing, `title` is derived from the filename. The body
is the rest of the file (after the closing `---` if present).

Expertise files are an exception — they may have a leading H1 that
provides the bot's title label; see `parse_expertise_file`.
"""

from __future__ import annotations
import copy
import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from .shown_text import shown_error

log = logging.getLogger("claudlobby.loader")


class PlacedLoader(yaml.SafeLoader):
    """Says where a value stands that its type does not fit, such as a date that does not exist, as for any other
    mistake in YAML. The parser alone ends there in Python's own words."""

    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep)
        except (ValueError, LookupError, AttributeError) as exc:
            no_date = isinstance(exc, ValueError) and node.tag.endswith(":timestamp")
            said = "a date or a time that does not exist" if no_date else "a value that does not fit its type"
            raise yaml.constructor.ConstructorError(None, None, said, node.start_mark) from exc


@dataclass(frozen=True)
class DoubledKey:
    """A key that stands more than once in one table, with the keys above that table."""

    above: tuple[str, ...]
    key: str
    merges: bool  # it is `<<`, which takes in the keys of other tables
    lines: tuple[int, ...]


def doubled_keys(table: yaml.MappingNode) -> list[tuple[yaml.ScalarNode, list[int]]]:
    """Each key that stands more than once in ``table`` itself, and its lines. YAML itself says nothing of it."""
    stands: dict[tuple[str, str], tuple[yaml.ScalarNode, list[int]]] = {}
    for key, _ in table.value:
        if isinstance(key, yaml.ScalarNode):
            stands.setdefault((key.tag, key.value), (key, []))[1].append(key.start_mark.line + 1)
    return [(key, lines) for key, lines in stands.values() if len(lines) > 1]


def doubled_below(top: yaml.Node) -> list[DoubledKey]:
    """The doubled keys of every table of a text, which is to be composed and not yet constructed: that takes the
    second one away. A table that an anchor lends to others is looked at once, where it is written."""
    found, seen, todo = [], set(), [((), top)]
    while todo:
        above, node = todo.pop()
        if id(node) in seen or isinstance(node, yaml.ScalarNode):
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            found += [DoubledKey(above, key.value, key.tag == "tag:yaml.org,2002:merge", tuple(lines))
                      for key, lines in doubled_keys(node)]
            inside = [((*above, key.value if isinstance(key, yaml.ScalarNode) else ""), value)
                      for key, value in node.value]
        else:
            inside = [(above, value) for value in node.value]
        todo += reversed(inside)
    return found


@dataclass
class LibraryItem:
    title: str
    description: str | None
    body: str
    source_path: Path


@dataclass
class ExpertisePermissions:
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    allow_all: bool = False
    bash_allow: list[str] = field(default_factory=list)


@dataclass
class ExpertiseItem:
    title_label: str | None  # text after "—" in the H1, if any
    body: str  # body without the H1
    source_path: Path
    permissions: ExpertisePermissions | None = None


@lru_cache(maxsize=1024)
def _parsed(head: str) -> tuple[object, str | None]:
    """What the lines between the fences hold, or why they can't be read. A team's render asks for the same few hundred
    files thousands of times, and reading YAML took nearly half of its time, so the last 1,024 texts are kept. They are
    kept by the text itself: a changed file is another text. Nobody may change what this returns."""
    try:
        return yaml.load(head, Loader=PlacedLoader), None
    except yaml.YAMLError as exc:
        said = shown_error(exc, above="---\n")
        return None, f"malformed YAML frontmatter: {said}"


def _split_frontmatter(text: str) -> tuple[dict | None, str, str | None]:
    """Core frontmatter splitter shared by ``parse_frontmatter`` (lenient, used
    at compose) and ``frontmatter_error`` (strict, used by ``validate``).

    Returns ``(fm, body, error)``:

    - No frontmatter block (no leading ``---``): ``({}, text, None)``.
    - Well-formed block: ``(mapping, body, None)``; an empty block (``---``
      immediately closed) yields ``({}, body, None)``.
    - Malformed block: ``(None, body, "<reason>")``. ``body`` is the content
      after the closing fence when one exists, so the unparseable block is
      dropped rather than emitted; a lone ``---`` with no closing fence keeps
      the original text (it is content — a horizontal rule — not a leaked block).

    The mapping is the caller's own copy.
    """
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text, None
    lines = text.splitlines(keepends=True)
    # First line is "---". Find the next line that is exactly "---".
    end = None
    for i, line in enumerate(lines[1:], start=1):
        if line.rstrip("\r\n") == "---":
            end = i
            break
    if end is None:
        return None, text, "opens with '---' but has no closing '---' fence"
    body = "".join(lines[end + 1 :]).lstrip("\n")
    fm, err = _parsed("".join(lines[1:end]))
    if err is not None:
        return None, body, err
    if fm is None:
        return {}, body, None
    if not isinstance(fm, dict):
        return None, body, f"frontmatter is not a mapping (got {type(fm).__name__})"
    return copy.deepcopy(fm), body, None


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a markdown file into (frontmatter dict, body str).

    Returns ({}, original_text) if no frontmatter is present. Malformed
    frontmatter degrades safely: the unparseable block is dropped and
    ({}, body) returned, so raw ``---`` frontmatter is never leaked into
    composed output. ``validate`` fails loud on the same condition via
    ``frontmatter_error`` so the offending file is fixed, not silently stripped.
    """
    fm, body, err = _split_frontmatter(text)
    if err is not None:
        log.warning("malformed frontmatter (%s); dropping the block", err)
        return {}, body
    return fm, body


def frontmatter_error(text: str) -> str | None:
    """Return a human-readable reason if ``text`` opens a ``---`` frontmatter
    block that does not parse to a YAML mapping, else ``None``. The strict
    counterpart to ``parse_frontmatter`` — used by ``validate`` to fail loud on
    malformed library frontmatter before it reaches compose.
    """
    return _split_frontmatter(text)[2]


def _derive_title(stem: str) -> str:
    """Filename `multi-angle-orchestration` → `Multi-angle orchestration`."""
    s = stem.replace("-", " ").replace("_", " ").strip()
    if not s:
        return stem
    return s[:1].upper() + s[1:]


def _demote_headings(body: str) -> str:
    """Demote any leading-`#` headings in body by one level.

    Library file bodies live inside an `### <title>` block in the
    composed CLAUDE.md, so any `## ` or `###` headings the body has
    would conflict with the template's level. Demote so they nest
    correctly: `## ` → `### `, `### ` → `#### `, etc.

    Stops at `######` (max H6).
    """
    out_lines: list[str] = []
    in_fence = False
    fence_re = re.compile(r"^(```|~~~)")
    for line in body.splitlines():
        if fence_re.match(line):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        m = re.match(r"^(#{1,5})(\s)", line)
        if m:
            out_lines.append("#" + line)
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


def _strip_leading_title_heading(body: str, title: str) -> str:
    """Drop a leading title-heading from `body` if it matches `title`.

    The CLAUDE.md template wraps each library item in `### <title>`.
    Authors who also write `### Title` (or `# Title`) at the top of the
    file get a duplicate heading in the rendered output. Strip such a
    heading when its text matches the LibraryItem title so authors can
    keep authoring with a leading title (natural in isolation) without
    paying for it in the composed CLAUDE.md.

    Match is case-insensitive on the heading text. If the leading
    heading doesn't match the title, it's left alone.
    """
    lines = body.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        return body
    m = re.match(r"^#{1,6}\s+(.+?)\s*$", lines[first_idx])
    if not m:
        return body
    if m.group(1).strip().lower() != title.strip().lower():
        return body
    del lines[first_idx]
    while first_idx < len(lines) and not lines[first_idx].strip():
        del lines[first_idx]
    return "\n".join(lines)


def load_library_item(path: Path) -> LibraryItem | None:
    """Load a single library file. Returns None if path doesn't exist.

    Body headings are demoted by one level so they nest correctly under
    the template's `### <title>` wrapper. A leading title-heading whose
    text matches the LibraryItem title is stripped first, to avoid
    duplicate headings when a file author writes `### Title` at the top.
    """
    if not path.is_file():
        return None
    return library_item(path, *parse_frontmatter(path.read_text()))


def library_item(path: Path, fm: dict, body: str) -> LibraryItem:
    """:func:`load_library_item`, for a file that is already read."""
    title = str(fm.get("title") or _derive_title(path.stem))
    description = fm.get("description")
    body = body.rstrip()
    body = _strip_leading_title_heading(body, title)
    body = _demote_headings(body)
    return LibraryItem(
        title=title,
        description=description,
        body=body,
        source_path=path,
    )


def load_library_items_overlay(items: list[str], paths, kind: str) -> list[LibraryItem]:
    """Overlay-aware loader with folder expansion.

    Each entry in `items` can be:
      - `name`       — single file at `<kind>/name.md`
      - `dir/name`   — single file at `<kind>/dir/name.md`
      - `dir/`       — folder expansion: every `*.md` under `<kind>/dir/`
                       (recursive). Overlay files override base files at
                       the same relative path.

    Overlay precedence: for any given file path, the fleet overlay wins
    over the public base.
    """
    def load(path):
        if kind == "resources" and path in paths.published_resources:
            return library_item(path, *parse_frontmatter(paths.library_text(path)))
        return load_library_item(path)

    out: list[LibraryItem] = []
    seen_paths: set[str] = set()  # tracks "dir/name" relative keys for folder loads

    for name in items:
        if name.endswith("/"):
            # Folder expansion — delegate to shared helper on Paths.
            dir_name = name.rstrip("/")
            collected = paths.expand_library_folder(kind, dir_name)
            for rel_key, path in collected.items():
                full_key = f"{dir_name}/{rel_key}" if dir_name else rel_key
                if full_key in seen_paths:
                    continue
                seen_paths.add(full_key)
                item = load(path)
                if item is not None:
                    out.append(item)
        else:
            # Specific file (possibly nested like "dbt/dim-first-architecture").
            if name in seen_paths:
                continue
            seen_paths.add(name)
            path = paths.find_library_file(kind, name, ".md")
            if path is None:
                continue
            item = load(path)
            if item is not None:
                out.append(item)
    return out


def _parse_expertise_permissions(fm: dict) -> ExpertisePermissions | None:
    """Extract permissions from expertise frontmatter, if present."""
    raw = fm.get("permissions")
    if not raw or not isinstance(raw, dict):
        return None
    return ExpertisePermissions(
        allow=list(raw.get("allow") or []),
        deny=list(raw.get("deny") or []),
        allow_all=bool(raw.get("allow_all", False)),
        bash_allow=list(raw.get("bash_allow") or []),
    )


def parse_expertise_file(path: Path) -> ExpertiseItem | None:
    """Load an expertise file. Strips the H1 if present, captures the title-label.

    H1 conventions:
      `# {{BOT_NAME}} — Manager / Orchestrator`  →  title_label = "Manager / Orchestrator"
      `# Manager`                                →  title_label = "Manager"
      no H1                                      →  title_label = None
    """
    if not path.is_file():
        return None
    text = path.read_text().rstrip()
    fm, text = parse_frontmatter(text)
    perms = _parse_expertise_permissions(fm)
    if fm.get("title_label"):
        # Frontmatter wins.
        return ExpertiseItem(
            title_label=fm["title_label"],
            body=text.lstrip(),
            source_path=path,
            permissions=perms,
        )
    # Otherwise look at the leading H1.
    lines = text.splitlines()
    if not lines:
        return ExpertiseItem(
            title_label=None, body="", source_path=path, permissions=perms
        )
    if lines[0].startswith("# "):
        h1 = lines[0][2:].strip()
        # Strip "{{BOT_NAME}} —" or "{{BOT_NAME}} -"
        for sep in (" — ", " - ", " – "):
            if sep in h1:
                _, _, after = h1.partition(sep)
                title_label = after.strip()
                body = "\n".join(lines[1:]).lstrip("\n")
                return ExpertiseItem(
                    title_label=title_label,
                    body=body,
                    source_path=path,
                    permissions=perms,
                )
        # H1 didn't have separator — use it as the label, drop body H1
        body = "\n".join(lines[1:]).lstrip("\n")
        return ExpertiseItem(
            title_label=h1, body=body, source_path=path, permissions=perms
        )
    return ExpertiseItem(
        title_label=None, body=text, source_path=path, permissions=perms
    )


#: The two rule lists a skill or an integration declares beside ``tool_grants``
#: (#2476). Each of their rules restricts, so they are read strictly (see
#: :func:`_read_tool_grants`).
_RULE_LISTS = ("ask_grants", "deny_grants")

#: One Claude Code permission rule, the form each entry of those lists takes: an
#: ``mcp__`` glob, a bare tool name, or a tool name with its specifier in
#: parentheses (``Bash(curl *)``, ``Read(//srv/x/**)``), with nothing around it.
_RULE_RE = re.compile(r"mcp__[^*]*\*?|[A-Z][A-Za-z0-9]*(?:\(.+\))?")


def _read_tool_grants(
    fm: dict, key: str = "tool_grants", source: str = ""
) -> list[str]:
    """Read the additive ``tool_grants`` list from a markdown file's frontmatter.

    Shared by skills (``<skill>/SKILL.md``) and integrations (``<name>.md``). Returns
    ``[]`` when the ``tool_grants`` list is absent.
    ``key`` reads a sibling rule list the same way (#2476): ``ask_grants``, rules
    that always prompt, or ``deny_grants``, rules that always refuse.

    Those two are read strictly. A rule dropped from either fails open, a deny that
    never refuses or an ask that never prompts, so a value that is not a list, an
    entry that is not a string and an entry that is not a permission rule each
    raise ``ValueError``, opened by ``source`` (``skill 'name'``) to name the item.
    ``tool_grants`` stays lenient, read as ``[]`` when it is not a list: a grant
    dropped there withholds a tool, and ``validate`` reports its shape.
    """
    grants = fm.get(key)
    if key in _RULE_LISTS and key in fm:
        return _rule_list(grants, f"{source} {key}".lstrip())
    return list(grants) if isinstance(grants, list) else []


def _rule_list(value: object, where: str) -> list[str]:
    """``value`` when it is a list of permission rules; else ``ValueError`` saying why not."""
    if not isinstance(value, list):
        if value is None:
            shape = "empty"
        elif isinstance(value, str):
            shape = "a string"
        elif isinstance(value, dict):
            shape = "a mapping"
        else:
            shape = f"of type {type(value).__name__}"
        raise ValueError(
            f"{where} is {shape}, not a list, so no rule in it would compose: "
            "write each rule as a list item"
        )
    bad = [rule for rule in value if not (isinstance(rule, str) and _RULE_RE.fullmatch(rule))]
    if bad:
        verb = "is not a permission rule" if len(bad) == 1 else "are not permission rules"
        raise ValueError(
            f"{where} holds {', '.join(map(repr, bad))}, which {verb}: each entry is "
            "one mcp__ glob, tool name, or tool name with its specifier in "
            "parentheses, such as Bash(curl *), with nothing around it"
        )
    return list(value)


def library_requires(md_path: Path) -> dict[str, list[str]]:
    """Read the generic ``requires.<entity_type>: [names]`` block (spec §10).

    The consumers are protocols -> skills and integrations -> skills and
    protocols, and the schema is deliberately generic so protocols ->
    guardrails or skills -> mcp follow without a format change.
    Returns ``{}`` when the file, its frontmatter, or the block is absent, and
    drops a non-list value rather than raising: a malformed block is
    ``validate``'s to report (the ``_read_tool_grants`` posture, one door over).

    A non-string element inside an otherwise-well-formed list (``skills: [3]``)
    is dropped rather than raising, same posture — ``.endswith``/path lookups
    downstream (``link_skills``, the validator's own resolvability check)
    assume a string. The validator's ``_validate_library_requires`` reports a
    dropped element by re-reading the raw frontmatter itself, since by the
    time it is filtered out here the fact that something was dropped is gone.
    """
    if not md_path.is_file():
        return {}
    try:
        fm, _ = parse_frontmatter(md_path.read_text())
    except OSError:
        return {}
    return requires_in(fm)


def requires_in(fm: dict) -> dict[str, list[str]]:
    """:func:`library_requires`, for a frontmatter that is already read."""
    requires = fm.get("requires")
    if not isinstance(requires, dict):
        return {}
    return {
        key: [v for v in value if isinstance(v, str)]
        for key, value in requires.items()
        if isinstance(value, list)
    }


def _read_skill_grants(
    skill_dir: Path, key: str = "tool_grants", source: str = ""
) -> list[str]:
    """Read a skill's ``tool_grants`` (or ``key``) from its ``SKILL.md`` marker (never sibling files)."""
    try:
        fm, _ = parse_frontmatter((skill_dir / "SKILL.md").read_text())
    except OSError:
        return []
    return _read_tool_grants(fm, key, source)


def skill_copy_lacks(paths, skill_dir: Path) -> dict[str, list[str]]:
    """What a fleet's own copy of a shared skill leaves out of the shared one's lists, by list (#2686).

    The copy replaces the shared skill whole, so an entry that it does not repeat
    reaches no bot: a grant is missing, or a rule of ``ask_grants`` or
    ``deny_grants`` restricts nothing. Empty for a skill that is no such copy. A
    list that does not read is left out here: it is an error of its own.
    """
    own = paths.overlay_library / "skills"
    if not skill_dir.is_relative_to(own):
        return {}
    shared = paths.base_skills / skill_dir.relative_to(own)
    lacks = {}
    for key in ("tool_grants", *_RULE_LISTS):
        try:
            kept = _read_skill_grants(skill_dir, key)
            lost = [entry for entry in _read_skill_grants(shared, key) if entry not in kept]
        except ValueError:
            continue
        if lost:
            lacks[key] = lost
    return lacks


def parse_guardrail_permissions(path: Path) -> ExpertisePermissions | None:
    """Read a guardrail's deny-capable ``permissions:`` block (F2), if declared.

    Guardrails share the expertise ``permissions:`` schema (``allow`` / ``deny`` /
    ``allow_all`` / ``bash_allow``); a guardrail typically sets only ``deny``.
    Returns ``None`` when no block is present — prose-only guardrails stay prose.
    """
    if not path.is_file():
        return None
    try:
        fm, _ = parse_frontmatter(path.read_text())
    except OSError:
        return None
    return _parse_expertise_permissions(fm)


def iter_skill_grants(
    paths, equipped: list[str], key: str = "tool_grants"
) -> list[tuple[str, list[str]]]:
    """Resolve equipped skill entries to ``(display_name, tool_grants)`` pairs.

    Entry forms mirror the skill loader: ``name`` / ``dir/name`` (a single skill) and
    ``dir/`` (folder-expansion — every skill dir beneath it). Folder-expanded members
    are each resolved so their grant contracts are not silently skipped. ``key``
    reads ``ask_grants`` or ``deny_grants`` instead (#2476); a list of those that
    would not compose as written raises ``ValueError`` naming the skill.
    """
    out: list[tuple[str, list[str]]] = []
    for entry in equipped:
        if entry.endswith("/"):
            base = entry.rstrip("/")
            for leaf, skill_dir in paths.expand_skill_folder(base).items():
                name = f"{base}/{leaf}" if base else leaf
                out.append((name, _read_skill_grants(skill_dir, key, f"skill '{name}'")))
        else:
            skill_dir = paths.find_library_dir("skills", entry)
            grants = (
                _read_skill_grants(skill_dir, key, f"skill '{entry}'")
                if skill_dir is not None
                else []
            )
            out.append((entry, grants))
    return out


def iter_library_requires(
    paths, kind: str, names: list[str]
) -> list[tuple[str, dict[str, list[str]]]]:
    """Resolve ``names`` (entries of ``kind``, e.g. ``"protocols"``) to
    ``(display_name, requires)`` pairs (spec §10). Mirrors :func:`iter_skill_grants`'s
    entry-resolution shape, generalized over ``kind``: ``name`` / ``dir/name`` (a
    single file) and ``dir/`` (folder-expansion — every ``.md`` beneath it). A
    missing file yields ``{}`` rather than being skipped, so a library-wide scan
    (the validator) still sees the gap.
    """
    out: list[tuple[str, dict[str, list[str]]]] = []
    for entry in names:
        if entry.endswith("/"):
            base = entry.rstrip("/")
            for rel_key, path in paths.expand_library_folder(kind, base).items():
                name = f"{base}/{rel_key}" if base else rel_key
                out.append((name, library_requires(path)))
        else:
            path = paths.find_library_file(kind, entry, ".md")
            out.append((entry, library_requires(path) if path is not None else {}))
    return out


def iter_expertise_permissions(
    paths, equipped: list[str]
) -> list[tuple[str, ExpertisePermissions | None]]:
    """Resolve equipped expertise areas to ``(area, permissions)`` pairs.

    The expertise sibling of :func:`iter_guardrail_permissions`, and deliberately
    NOT a copy of it: expertise entries are **not** folder-expanded. The two
    shipped expertise resolvers — ``composer._resolve_expertise_permissions`` and
    the validator's own existence check — both resolve an area with a bare
    ``find_library_file``, so expanding ``dir/`` here would make this reader
    disagree with what actually composes. A missing file is skipped rather than
    yielded as ``None`` for the same reason: that is what the composer does, and
    validate already raises a hard error for it elsewhere.
    """
    out: list[tuple[str, ExpertisePermissions | None]] = []
    for area in equipped:
        path = paths.find_library_file("expertise", area, ".md")
        if path is None:
            continue
        item = parse_expertise_file(path)
        if item is None:
            continue
        out.append((area, item.permissions))
    return out


def iter_guardrail_permissions(
    paths, equipped: list[str]
) -> list[tuple[str, ExpertisePermissions | None]]:
    """Resolve equipped guardrail entries to ``(display_name, permissions)`` pairs.

    Handles ``name`` / ``dir/name`` (a single guardrail) and ``dir/`` (folder-expansion
    — every ``.md`` beneath it), so grant contracts in expanded folders are validated too.
    """
    out: list[tuple[str, ExpertisePermissions | None]] = []
    for entry in equipped:
        if entry.endswith("/"):
            base = entry.rstrip("/")
            for rel_key, gpath in paths.expand_library_folder(
                "guardrails", base
            ).items():
                name = f"{base}/{rel_key}" if base else rel_key
                out.append((name, parse_guardrail_permissions(gpath)))
        else:
            gpath = paths.find_library_file("guardrails", entry, ".md")
            perms = parse_guardrail_permissions(gpath) if gpath is not None else None
            out.append((entry, perms))
    return out


def load_voice(path: Path) -> LibraryItem | None:
    """Voice files are LibraryItems but also accept the legacy `## Voice: <Name>` H2 line."""
    if not path.is_file():
        return None
    text = path.read_text()
    fm, body = parse_frontmatter(text)
    if fm.get("name"):
        return LibraryItem(
            title=fm["name"],
            description=fm.get("description"),
            body=body.rstrip(),
            source_path=path,
        )
    # Legacy: `## Voice: <Name>` on the first non-blank line.
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "":
            continue
        if line.startswith("## Voice:"):
            name = line[len("## Voice:") :].strip()
            rest = "\n".join(lines[i + 1 :]).lstrip("\n").rstrip()
            return LibraryItem(
                title=name,
                description=None,
                body=rest,
                source_path=path,
            )
        # Any other first line: derive from filename and treat whole body as content.
        break
    return LibraryItem(
        title=_derive_title(path.stem),
        description=None,
        body=body.rstrip(),
        source_path=path,
    )
