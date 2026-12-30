"""Which merge turned main red (tests/find_merge.py)."""

from __future__ import annotations

from tests import ci_shards, find_merge


COMMITS = ["green", "m1", "m2", "m3"]


def _said(broken):
    """`broken` holds the commits each test fails on, and `asked` what ran where."""
    asked = []

    def run(tests, commit):
        asked.append((commit, "".join(tests)))
        return None if commit in broken.get("none", ()) else {test for test in tests if commit in broken[test]}

    return list(find_merge.find([test for test in broken if test != "none"], COMMITS, run, str.upper)), asked


def test_each_test_is_blamed_on_the_first_merge_it_fails_on():
    lines, asked = _said({"a": {"m2", "m3"}, "b": {"m3"}, "c": set(), "d": set(COMMITS)})
    assert "`d` fails on GREEN too, whose run was green" in lines[0]
    assert lines[1:3] == ["- `a` fails since M2", "- `b` fails since M3"]
    assert "`c` failed on none of these commits" in lines[3] and len(lines) == 4
    # A test that was found runs only on its merge and the one before it again.
    assert asked == [("green", "abcd"), ("m1", "abc"), ("m2", "abc"), ("m2", "a"), ("m1", "a"), ("m3", "bc"), ("m3", "b"), ("m2", "b")]


def test_nothing_runs_once_every_test_is_found():
    assert [commit for commit, _ in _said({"a": set(COMMITS)})[1]] == ["green"]


def test_a_test_that_fails_now_and_then_blames_no_merge():
    answers = iter([set(), {"a"}, set(), set()])
    lines = list(find_merge.find(["a"], COMMITS[:2], lambda *_: next(answers), str.upper))
    assert lines == ["- `a` failed on M1, but not every time: it does not always fail."]


def test_a_commit_the_tests_could_not_run_on_is_named():
    lines, _ = _said({"a": {"m1", "m2", "m3"}, "none": {"m1"}})
    assert "could not run on M1" in lines[0] and lines[1] == "- `a` fails since M2"
    lines, _ = _said({"a": {"m1", "m2", "m3"}, "none": {"green"}})
    assert lines[1] == "- `a` fails on M1, and on no commit before it could it run."
    lines, _ = _said({"a": {"m3"}, "none": {"m3"}})
    assert lines[1] == "- `a` failed on none of these commits this time, where it could run."


def test_a_second_look_that_could_not_run_is_no_answer():
    for looks in ([None, set()], [{"a"}, None]):
        answers = iter([set(), {"a"}, *looks])
        lines = list(find_merge.find(["a"], COMMITS[:2], lambda *_: next(answers), str.upper))
        assert lines == ["- `a` failed on M1 first. The second look at it could not run."]


def test_the_failed_tests_of_a_shard_by_their_ids(tmp_path):
    nodes = ["tests/test_x.py::test_a", "tests/test_x.py::TestY::test_b[1-two words]", "tests/test_x.py::test_c"]
    (tmp_path / "collected.txt").write_text("\n".join(nodes) + "\n")
    assert find_merge.failed_in(tmp_path) is None  # it was cut off
    inside = ("<failure/>", "<error/>", "")
    cases = "".join(f'<testcase classname="{c}" name="{n}">{how}</testcase>'
                    for (c, n), how in zip(map(ci_shards.junit_key, nodes), inside))
    (tmp_path / "pytest-results.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    assert find_merge.failed_in(tmp_path) == set(nodes[:2])
