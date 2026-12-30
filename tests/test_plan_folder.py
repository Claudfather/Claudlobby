"""``claudlobby.plan_folder``: a plan's folder, as `/claudna:forge` writes it, read into a goal and one task per slice.

What is wrong with a folder is said all at once, each fault with its file, and nothing of it is taken.
"""
import pytest

from claudlobby import plan_folder
from claudlobby.plan_folder import PlanError, read_plan, request_text, task_title
from claudlobby.plane.registries import cap_for


FIRST_LINES = "Plan: Search by words, slice 1 of 3\nWaits for: no other slice\n\n"


def document(title, waits="None", *, kind="plan", steps="1. Do it."):
    """One document in the form that forge writes for a slice and for the overview."""
    return (f'---\ntitle: "{title}"\ntype: {kind}\nstatus: draft\nowner: forge\n---\n\n## Summary\nWords.\n\n'
            f"## Implementation Plan\n### Dependencies\n{waits}\n### Blocks\nNone\n### Steps\n{steps}\n\n"
            "## Test Plan\n- One.\n")


def folder(tmp_path, **changed):
    """A plan with three slices. ``changed`` replaces a file, adds one, or takes one away with None."""
    files = {"00_OVERVIEW": document("[plan] Search by words"),
             "01_read": document("[plan] Read the folder"),
             "02_show": document("[plan] Show the hits", "P1"),
             "03_guide": document("Write the guide", "Phases 1 and 2"), **changed}
    path = tmp_path / "search"
    path.mkdir()
    for name, text in files.items():
        if text is not None:
            (path / f"{name}.md").write_text(text, encoding="utf-8")
    return path


def faults(path):
    with pytest.raises(PlanError) as refused:
        read_plan(path)
    return list(refused.value.faults)


def test_a_plan_gives_the_goal_and_its_slices_in_order(tmp_path):
    path = folder(tmp_path)
    (path / "picture.png").write_bytes(b"\x00")
    plan = read_plan(path)
    assert (plan.name, plan.title) == ("search", "Search by words")
    assert [(one.number, one.file, one.title, one.after, one.words) for one in plan.slices] == [
        (1, "01_read.md", "Read the folder", (), None),
        (2, "02_show.md", "Show the hits", (1,), None),
        (3, "03_guide.md", "Write the guide", (1, 2), None)]
    assert [task_title(plan, one) for one in plan.slices] == [
        "Slice 1 of 3: Read the folder", "Slice 2 of 3, after 1: Show the hits",
        "Slice 3 of 3, after 1, 2: Write the guide"]


def test_the_request_holds_the_whole_slice_below_its_plan_its_number_and_what_it_waits_for(tmp_path):
    path = folder(tmp_path)
    plan = read_plan(path)
    first, second, third = (request_text(plan, one) for one in plan.slices)
    assert first == FIRST_LINES + (path / "01_read.md").read_text()
    assert second.splitlines()[:3] == [
        "Plan: Search by words, slice 2 of 3", "Waits for: slice 1 (Read the folder)", ""]
    assert third.splitlines()[1] == "Waits for: slice 1 (Read the folder), slice 2 (Show the hits)"


@pytest.mark.parametrize("words, after, shown", [
    ("None.", (), False),
    ("- none", (), False),
    ("None external. Fork F3 locked.", (), True),
    ("P1, P2", (1, 2), False),
    ("P1–P3", (1, 2, 3), False),
    ("P1-P3", (1, 2, 3), False),
    ("P1 - P3", (1, 2, 3), False),
    ("P1 -- P3", (1, 2, 3), False),
    ("`P1`–`P3`", (1, 2, 3), False),
    ("**P1** – **P3**", (1, 2, 3), False),
    ("[P1](01_read.md)–[P3](03_guide.md)", (1, 2, 3), False),
    ("01_read - 03_guide.md", (1, 2, 3), False),
    ("Slices 1 - 3", (1, 2, 3), False),
    ("P1 — 3 new tables.", (1,), True),
    ("P1 – 2 and P3", (1, 2, 3), False),
    ("01_read-03_guide", (1, 2, 3), False),
    ("01_read-03", (1,), True),
    ("01_read-03.md", (1,), False),
    ("[P1][1]", (1,), True),
    ("P1[1]", (1,), True),
    ("Phases **1**–**3**", (1, 2, 3), False),
    ("P1 … P3", (1, 3), True),
    ("P1 → P3", (1, 3), True),
    ("- P1\n- `P3`", (1, 3), False),
    ("– P1\n– P3", (1, 3), True),
    ("Phase 1 and Phase 3", (1, 3), False),
    ("Slices 1 to 3", (1, 2, 3), False),
    ("phases 1, 2 and 3", (1, 2, 3), False),
    ("- [Phase 2](02_show.md)", (2,), False),
    ("`01_read`, `03_guide.md`", (1, 3), False),
    ("P1's exact branch head.", (1,), True),
    ("Claudron E1 PR4, the 0.2.0 tag, #12 and P2.5", (), True),
])
def test_what_a_slice_waits_for_is_read_out_of_its_dependencies(tmp_path, words, after, shown):
    """The slices that it names, and its own words wherever they say more than that, or may."""
    last = read_plan(folder(tmp_path, **{"04_last": document("Last", words)})).slices[-1]
    assert (last.after, last.words) == (after, " ".join(words.split()) if shown else None)


@pytest.mark.parametrize("waits, steps, after, words", [
    ("None.\n#### Also\nP2 lands first.", "1. Do it.", (2,), "None. #### Also P2 lands first."),
    ("P1", "1. Do it.\n### Dependencies\nP2", (1, 2), None),
])
def test_a_section_holds_what_stands_below_a_deeper_heading_and_further_down(tmp_path, waits, steps, after, words):
    last = read_plan(folder(tmp_path, **{"04_last": document("Last", waits, steps=steps)})).slices[-1]
    assert (last.after, last.words) == (after, words)


def test_a_document_that_has_no_number_is_left_out_and_named(tmp_path):
    path = folder(tmp_path)
    without = read_plan(path)
    (path / "RUN_LOG.md").write_text("# What was done\n")
    (path / "INDEX.md").write_bytes(b"\xff\x00")
    plan = read_plan(path)
    assert (without.not_read, plan.not_read) == ((), ("INDEX.md", "RUN_LOG.md"))
    assert plan.slices == without.slices


def test_a_heading_inside_a_code_block_is_no_heading(tmp_path):
    steps = "```\n### Dependencies\nP3\n## Summary\n```"
    first = read_plan(folder(tmp_path, **{"01_read": document("Read", steps=steps)})).slices[0]
    assert (first.after, first.words) == ((), None)


NO_HEADER = "02_show.md: it does not begin with a header between two lines of ---"


@pytest.mark.parametrize("changed, fault", [
    ({"02_show": document("", "P1")}, "02_show.md: its header has no title"),
    ({"02_show": document("[plan]", "P1")}, "02_show.md: its header has no title"),
    ({"00_OVERVIEW": document("")}, "00_OVERVIEW.md: its header has no title"),
    ({"02_show": "# Show\n"}, NO_HEADER),
    ({"02_show": "---\ntitle: [\n---\n"}, "02_show.md: its header can't be read as YAML"),
    ({"02_show": f"---\ntitle: {'[' * 3000}{']' * 3000}\n---\n"}, "02_show.md: its header can't be read as YAML"),
    ({"02_show": '---\ntitle: "\\UFFFFFFFF"\n---\n'}, "02_show.md: its header can't be read as YAML"),
    ({"02_show": '---\ntitle: "\\ud800"\n---\n'}, "02_show.md: its header can't be read as YAML"),
    ({"02_show": document("Show", kind="review")},
     "02_show.md: its header says type review, and a slice has type plan"),
    ({"02_show": document("Show").replace("### Dependencies\nNone\n", "")},
     '02_show.md: it has no "### Dependencies" under "## Implementation Plan"'),
    ({"02_show": document("Show").replace("### Steps", "### Notes")},
     '02_show.md: it has no "### Steps" under "## Implementation Plan"'),
    ({"02_show": document("Show", "")},
     '02_show.md: its "### Dependencies" is empty; it says what the slice waits for, or None'),
    ({"02_show": document("Show", "P7")}, "02_show.md: it waits for slice 7, and the plan has no slice 7"),
    ({"02_show": document("Show", "P2")}, "02_show.md: it waits for itself"),
    ({"01_read": document("Read", "P3"), "04_last": document("Last", "P3")},
     "01_read.md, 02_show.md, 03_guide.md: they wait for each other"),
    ({"00_OVERVIEW": None}, "no overview: one file named 00_….md belongs in the folder"),
    ({"00_second": document("Second")}, "2 overviews: 00_OVERVIEW.md, 00_second.md; a plan has one"),
    ({"01_read": None, "02_show": None, "03_guide": None},
     "no slice: each is a file named 01_….md, 02_….md and so on"),
    ({"02_other": document("Other")}, "2 slices with number 2: 02_other.md, 02_show.md"),
    ({"02_show": None, "03_guide": document("Guide")}, "no slice 2, although the slices go up to 3"),
    ({"4_send": document("Send")}, "4_send.md: neither the overview (00_….md) nor a slice (01_….md)"),
    ({"04-send": document("Send")}, "04-send.md: neither the overview (00_….md) nor a slice (01_….md)"),
    ({"04_review": document("Review", kind="review")},
     "04_review.md: its header says type review, and a slice has type plan"),
    ({"02_show": document("Show") + "\0"}, "02_show.md: it is not plain UTF-8 text"),
])
def test_a_folder_in_another_form_is_refused_with_its_file(tmp_path, changed, fault):
    assert faults(folder(tmp_path, **changed)) == [fault]


REPEATS = "\n".join(["v0: &v0 [x, x, x, x]", *(f"v{n}: &v{n} [*v{n - 1}, *v{n - 1}, *v{n - 1}, *v{n - 1}]"
                                                 for n in range(1, 5))])


@pytest.mark.parametrize("other", [
    pytest.param(REPEATS, id="a header whose values repeat"),
    pytest.param('note: "\\ud800"', id="half a character in another value"),
    pytest.param("note: [one, {two: 3}]", id="a value of several parts"),
])
def test_only_the_title_and_the_type_of_a_header_are_looked_at(tmp_path, other):
    path = folder(tmp_path, **{"02_show": document("Show", "P1").replace("status: draft", other)})
    assert read_plan(path).slices[1].title == "Show"


@pytest.mark.parametrize("line, value, fault", [
    ('title: "Show"', "title: *v4", "02_show.md: its header has no title"),
    ("type: plan", "type: *v4", "02_show.md: its header says no type, and a slice has type plan"),
])
def test_a_title_and_a_type_are_text(tmp_path, line, value, fault):
    text = document("Show", "P1").replace("---\n", f"---\n{REPEATS}\n", 1).replace(line, value)
    assert faults(folder(tmp_path, **{"02_show": text})) == [fault]


def test_every_fault_is_named_at_once(tmp_path):
    path = folder(tmp_path, **{"01_read": document("", "P9"), "02_show": "# Show\n", "4_notes": "x"})
    assert faults(path) == [
        "4_notes.md: neither the overview (00_….md) nor a slice (01_….md)",
        "01_read.md: its header has no title", "01_read.md: it waits for slice 9, and the plan has no slice 9",
        NO_HEADER]


def test_every_slice_over_the_limit_is_named_with_its_size(tmp_path):
    """The size is the request's, its first lines counted, and nothing is cut."""
    cap = cap_for("work_item", "body")
    path = folder(tmp_path, **{"01_read": document("Read", steps="é" * cap),
                               "03_guide": document("Guide", steps="x" * cap)})
    first, third = (len(FIRST_LINES) + (path / name).stat().st_size for name in ("01_read.md", "03_guide.md"))
    too_long = f"over the limit of {cap:,} for a task's request; shorten it, or split it in the plan"
    assert faults(path) == [f"01_read.md: {first:,} bytes as a request, {too_long}",
                            f"03_guide.md: {third:,} bytes as a request, {too_long}"]


def test_a_slice_at_the_limit_is_taken_whole(tmp_path):
    cap = cap_for("work_item", "body")
    path = folder(tmp_path)
    room = cap - len(request_text(plan := read_plan(path), plan.slices[0]).encode())
    (path / "01_read.md").write_text((path / "01_read.md").read_text() + "x" * room)
    whole = read_plan(path)
    assert len(request_text(whole, whole.slices[0]).encode()) == cap


def test_a_title_stands_on_one_line_and_a_request_writes_its_control_characters_out(tmp_path):
    plan = read_plan(folder(tmp_path, **{"00_OVERVIEW": document(r"Search\nby \e[31mwords"),
                                         "01_read": document(r"Read\u202e it")}))
    assert (plan.title, plan.slices[0].title) == ("Search by \x1b[31mwords", "Read\u202e it")
    assert request_text(plan, plan.slices[1]).splitlines()[:2] == [
        r"Plan: Search by \u001b[31mwords, slice 2 of 3", r"Waits for: slice 1 (Read\u202e it)"]


def test_only_plain_files_of_a_folder_are_read(tmp_path, monkeypatch):
    path = folder(tmp_path, **{"02_show": None})
    (path / "02_show.md").symlink_to(path / "01_read.md")
    assert faults(path) == ["02_show.md: it is not a plain file"]
    assert faults(path / "01_read.md") == ["it is not a folder"]
    assert faults(tmp_path / "absent") == ["it is not a folder"]
    monkeypatch.setattr(plan_folder, "READ_AT_MOST", 100)
    assert faults(tmp_path / "search")[0].startswith("00_OVERVIEW.md: it is larger than 100 bytes")
