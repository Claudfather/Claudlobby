"""A plan's folder, as `/claudna:forge` writes it, read into a goal and one task per slice.

The folder holds one overview (``00_….md``), which names the goal, and one document per slice (``01_….md`` and so on).
Everything in it is data. Titles, texts and "waits for" are taken; no line chooses a bot, a repository, a deadline or a
command. A folder in another form gives no plan at all, and every fault is named with its file. A document whose name
doesn't begin with a digit, such as a run log, is no part of the plan: it is not read, and ``not_read`` names it. A
document's name ends in ``.md``; other files are not looked at.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from .plain_words import visible
from .plane.registries import cap_for

#: Forge writes no version of its form into the files, so its package's version names it.
FORM = "the form that /claudna:forge writes (clauDNA 0.42.0)"
#: More than any request can hold. A larger file is not read.
READ_AT_MOST = 1 << 20

_FILE = re.compile(r"(\d\d)_[^/]+\.md")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)[ \t#]*")

_ONE = r"(?:P|[Pp]hases?\s+|[Ss]lices?\s+)"
_NUMBER = r"\d{1,2}(?!\w|\.\d)"
#: A slice's file by its name. It ends where a hyphen and the next file's name follow.
_BY_FILE = r"\d\d_(?:(?!-\d\d_)[\w-])+(?:\.md)?"
_NAME = rf"(?:{_ONE}{_NUMBER}|{_BY_FILE})"
_DASH = r"[ \t]*(?:-{1,3}|[–—])\s*"
_LIST = r"(?:\s*[,&]\s*(?:and\s+)?|\s+(?:and|to|through)\s+)"
#: "P1", "Phase 2", "Slices 1, 2 and 4", "P4 – P6", "01_read - 03_show". A number alone goes on from a name too, but not
#: behind a dash with blanks when more words follow it: "P1 — 3 new tables" names one slice.
_NAMED = re.compile(rf"(?<![\w#./-]){_NAME}(?:(?:{_DASH}|{_LIST}){_NAME}|(?:[–—-]|{_LIST}){_NUMBER}"
                    rf"|{_DASH}{_NUMBER}(?![ \t]+(?!and\b)\w))*")
_EACH = re.compile(rf"{_BY_FILE}|\d+")
#: "01_read-03" can be one file's name, or two slices.
_EITHER = re.compile(r"(?<![\w#./-])\d\d_[\w-]*-\d{1,2}(?![\w-]|\.md)")
_UP_TO = re.compile(r"[–—-]|\bto\b|\bthrough\b")
#: What dresses a name and says nothing: a list's bullet, a link, code marks and emphasis.
#: A blank takes the place of the marks, so that the digits beside them stay apart.
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+", re.MULTILINE)
_LINK = re.compile(r"\[([^][\n]*)\]\(([^()\n]*)\)")
_MARKS = re.compile(r"[`*[\]]+")
#: What only lists names, or says that there are none. Any other sign or word can say more.
_NO_MORE = re.compile(r"\b(?:and|none)\b|[\s,;&+()]+|\.(?!\.)", re.IGNORECASE)


class PlanError(ValueError):
    """The folder gives no plan. ``faults`` holds one sentence for each thing that is wrong, with its file."""

    def __init__(self, faults):
        self.faults = tuple(faults)
        super().__init__("; ".join(self.faults))


@dataclass(frozen=True)
class Slice:
    number: int
    file: str
    #: As it stands in the header, on one line. Who shows or records it writes its control characters out.
    title: str
    #: The numbers of the slices that it waits for.
    after: tuple[int, ...]
    #: Its own words on what it waits for, where they say more than ``after``, or may.
    words: str | None
    text: str


@dataclass(frozen=True)
class Plan:
    name: str
    title: str
    slices: tuple[Slice, ...]
    #: The folder's other documents, by name.
    not_read: tuple[str, ...] = ()


def task_title(plan: Plan, one: Slice) -> str:
    """The number and the order stand in the title too: a team that keeps no texts keeps the titles."""
    after = f", after {', '.join(map(str, one.after))}" if one.after else ""
    return f"Slice {one.number} of {len(plan.slices)}{after}: {one.title}"


def request_text(plan: Plan, one: Slice) -> str:
    """What the task's bot reads: where the slice belongs, what it waits for, then its document as it is."""
    return _request(plan, one, {other.number: other.title for other in plan.slices})


def _request(plan, one, titles) -> str:
    waits = ", ".join(f"slice {number} ({visible(titles.get(number))})" for number in one.after) or "no other slice"
    return f"Plan: {visible(plan.title)}, slice {one.number} of {len(plan.slices)}\nWaits for: {waits}\n\n{one.text}"


def _text(path: Path) -> str:
    """The file's text. ``ValueError`` says why there is none."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("it is not a plain file")
    try:
        with path.open("rb") as stream:
            raw = stream.read(READ_AT_MOST + 1)
    except OSError:
        raise ValueError("it can't be read") from None
    if len(raw) > READ_AT_MOST:
        raise ValueError(f"it is larger than {READ_AT_MOST:,} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        raise ValueError("it is not plain UTF-8 text")
    return text


def _header(lines) -> dict[str, str]:
    """The header's title and type, where they are text. Nothing else in it is looked at."""
    import yaml

    end = next((at for at, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
    if not lines or lines[0].rstrip() != "---" or end is None:
        raise ValueError("it does not begin with a header between two lines of ---")
    try:
        # Every value stays the text that stands there.
        header = yaml.load("\n".join(lines[1:end]), Loader=yaml.BaseLoader)
        if isinstance(header, dict):
            found = {key: header[key] for key in ("title", "type") if isinstance(header.get(key), str)}
            "".join(found.values()).encode()
            return found
    except (yaml.YAMLError, RecursionError, ArithmeticError, ValueError):  # Too deep, or a character that isn't one.
        pass
    raise ValueError("its header can't be read as YAML")


def _title(header) -> str:
    title = " ".join(header.get("title", "").split())
    title = re.sub(r"^\[plan\]\s*", "", title, flags=re.IGNORECASE)
    if not title:
        raise ValueError("its header has no title")
    return title


def _sections(lines) -> dict[str, str]:
    """The text under each ``###`` heading of "## Implementation Plan". A deeper heading belongs to it, and a second one
    of the same name goes on with it. A code block has no headings."""
    found, inside, here, fence = {}, False, None, None
    for line in lines:
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line[mark.end():].strip():
                fence = None
        elif mark:
            fence = mark[1]
        elif (heading := _HEADING.fullmatch(line.rstrip())) and len(heading[1]) <= 3:
            level, name = len(heading[1]), heading[2].lower()
            if level <= 2:
                inside, here = level == 2 and name == "implementation plan", None
            else:
                here = name if inside else None
                if here:
                    found.setdefault(here, [])
            continue
        if here:
            found[here].append(line)
    return {name: "\n".join(part).strip() for name, part in found.items()}


def _waits(text) -> tuple[tuple[int, ...], str | None]:
    """The slices that the text names, and the text itself where it says more than their names, or may."""
    after, plain = set(), _MARKS.sub(" ", _LINK.sub(r"\1 \2", _BULLET.sub("", text)))
    for named in _NAMED.findall(plain):
        names = list(_EACH.finditer(named))
        for one, following in zip(names, names[1:] + [None]):
            up_to = following and _UP_TO.search(named[one.end():following.start()])
            ends = sorted(int(name[0][:2]) for name in (one, following if up_to else one))
            after.update(range(ends[0], ends[1] + 1))
    more = _NO_MORE.sub("", _NAMED.sub("", plain)) or _EITHER.search(plain)
    return tuple(sorted(after)), " ".join(text.split()) if more else None


def _slice(number, name, text, faults) -> Slice:
    """The slice as far as it can be read. What is wrong with it goes to ``faults``."""
    lines, title, after, words = text.splitlines(), "", (), None
    try:
        header = _header(lines)
    except ValueError as exc:
        faults.append(str(exc))
        return Slice(number, name, title, after, words, text)
    try:
        title = _title(header)
    except ValueError as exc:
        faults.append(str(exc))
    kind = header.get("type")
    if kind != "plan":
        says = f"type {visible(kind)}" if kind else "no type"
        faults.append(f"its header says {says}, and a slice has type plan")
    sections = _sections(lines)
    faults += [f'it has no "### {wanted}" under "## Implementation Plan"'
               for wanted in ("Dependencies", "Steps") if wanted.lower() not in sections]
    waits = sections.get("dependencies")
    if waits:
        after, words = _waits(waits)
    elif waits is not None:
        faults.append('its "### Dependencies" is empty; it says what the slice waits for, or None')
    return Slice(number, name, title, after, words, text)


def _circle(slices) -> list[str]:
    """The files of the slices that wait for each other."""
    waiting = {one.number: {*one.after} - {one.number} for one in slices}
    # Take away what waits for nothing that is left, then what nothing left waits for: only circles stay.
    for free in (lambda: {number for number, after in waiting.items() if not after & waiting.keys()},
                 lambda: waiting.keys() - set().union(*waiting.values())):
        while gone := free():
            for number in gone:
                del waiting[number]
    return [one.file for one in slices if one.number in waiting]


def _numbered(folder) -> tuple[dict[int, list[str]], tuple[str, ...], list[str]]:
    """The folder's documents by their number, those that have none, and what is wrong with the names. A document whose
    name begins with a digit is meant as a slice, so a mistyped name is a fault."""
    numbered, others, faults = {}, [], []
    for name in sorted(path.name for path in folder.iterdir() if path.name.lower().endswith(".md")):
        if match := _FILE.fullmatch(name):
            numbered.setdefault(int(match[1]), []).append(name)
        elif not name[0].isdigit():
            others.append(name)
        else:
            faults.append(f"{visible(name)}: neither the overview (00_….md) nor a slice (01_….md)")
    overviews, last = numbered.get(0, []), max(numbered, default=0)
    if not overviews:
        faults.append("no overview: one file named 00_….md belongs in the folder")
    elif len(overviews) > 1:
        faults.append(f"{len(overviews)} overviews: {', '.join(map(visible, overviews))}; a plan has one")
    if not last:
        faults.append("no slice: each is a file named 01_….md, 02_….md and so on")
    for number in range(1, last + 1):
        same = numbered.get(number, [])
        if not same:
            faults.append(f"no slice {number}, although the slices go up to {last}")
        elif len(same) > 1:
            faults.append(f"{len(same)} slices with number {number}: {', '.join(map(visible, same))}")
    return numbered, tuple(others), faults


def read_plan(folder) -> Plan:
    """The plan in ``folder``. ``PlanError`` names everything that is wrong with it, and then there is no plan."""
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise PlanError(["it is not a folder"])
    try:
        numbered, others, faults = _numbered(folder)
    except OSError:
        raise PlanError(["it can't be read"]) from None
    wrong = {name: [] for number in sorted(numbered) for name in numbered[number]}
    goal, slices = "", []
    for number in sorted(numbered):
        for name in numbered[number]:
            try:
                text = _text(folder / name)
                if number:
                    slices.append(_slice(number, name, text, wrong[name]))
                else:
                    goal = _title(_header(text.splitlines()))
            except ValueError as exc:
                wrong[name].append(str(exc))
    plan, cap = Plan(folder.resolve().name, goal, tuple(slices), others), cap_for("work_item", "body")
    titles = {one.number: one.title for one in slices}
    for one in slices:
        for number in one.after:
            if number == one.number:
                wrong[one.file].append("it waits for itself")
            elif not number or number not in numbered:
                wrong[one.file].append(f"it waits for slice {number}, and the plan has no slice {number}")
        size = len(_request(plan, one, titles).encode("utf-8"))
        if size > cap:
            wrong[one.file].append(f"{size:,} bytes as a request, over the limit of {cap:,} for a task's request; "
                                   "shorten it, or split it in the plan")
    faults += [f"{visible(name)}: {fault}" for name in wrong for fault in wrong[name]]
    if circle := _circle(slices):
        faults.append(f"{', '.join(map(visible, circle))}: they wait for each other")
    if faults:
        raise PlanError(faults)
    return plan
