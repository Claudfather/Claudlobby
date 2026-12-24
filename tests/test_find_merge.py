"""Which merge turned main red (tests/find_merge.py)."""

from __future__ import annotations

from tests import ci_shards, find_merge


def test_each_test_is_blamed_on_the_first_merge_it_fails_on():
    asked, broken = [], {"a": {"m2", "m3"}, "b": {"m3"}, "c": set(), "d": {"green", "m1", "m2", "m3"}}

    def run(tests, commit):
        asked.append((commit, tuple(tests)))
        return [test for test in tests if commit in broken[test]]

    commits = ["green", "m1", "m2", "m3"]
    first = find_merge.find(list(broken), commits, run)
    assert first == {"a": "m2", "b": "m3", "d": "green"}
    # A test that was found is not run again.
    assert asked == [("green", ("a", "b", "c", "d")), ("m1", ("a", "b", "c")), ("m2", ("a", "b", "c")), ("m3", ("b", "c"))]
    lines = list(find_merge.said(list(broken), first, commits, str.upper))
    assert lines[0] == "- `a` fails since M2" and lines[1] == "- `b` fails since M3"
    assert "does not always fail" in lines[2] and "whose run was green" in lines[3]


def test_nothing_runs_once_every_test_is_found():
    assert find_merge.find(["a"], ["m1", "m2"], lambda tests, commit: {"m1": tests}[commit]) == {"a": "m1"}


def test_the_failed_tests_of_a_shard_by_their_ids(tmp_path):
    nodes = ["tests/test_x.py::test_a", "tests/test_x.py::TestY::test_b[1-two words]", "tests/test_x.py::test_c"]
    (tmp_path / "collected.txt").write_text("\n".join(nodes) + "\n")
    assert find_merge.failed_in(tmp_path) == set()  # it was cut off
    inside = ("<failure/>", "<error/>", "")
    cases = "".join(f'<testcase classname="{c}" name="{n}">{how}</testcase>'
                    for (c, n), how in zip(map(ci_shards.junit_key, nodes), inside))
    (tmp_path / "pytest-results.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    assert find_merge.failed_in(tmp_path) == set(nodes[:2])
