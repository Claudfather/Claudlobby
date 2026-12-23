"""Choose the Linux tests a pull request runs, and check that a texts' run was complete.

Every pull request gets the whole Linux 3.10 suite, with two exceptions:

- the harness runs only for a change to what it tests: a test file with harness tests, or
  a file of HARNESS below;
- a change to documents alone (DOCS) runs the pinned lists and the tests that read what it
  changes, in one job, and nothing else. A text in the library, the skills or the
  templates is no document: the product reads it, so it gets everything.

Main's Linux runs and release runs always hold everything.

    python3 tests/linux_choice.py choose          the job `choose` of test.yml
    python3 tests/linux_choice.py check RESULTS   the gate of a change to documents

Standard library only: both run with the runner's own python3.
"""

from __future__ import annotations

import ast
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tests import ci_shards, macos_choice  # noqa: E402

DOCS = macos_choice.DOCS
# What the harness tests, besides the test files that hold its tests: those are found by
# their marker. A file that no other test names must be here (tests/test_linux_choice.py).
HARNESS = (
    "harness/**",
    "claudlobby/canary*.py",
    "claudlobby/commands/canary.py",
    "claudlobby/_runtime_scripts/heavy-slot-managed.py",
    "claudlobby/update_services.py",  # a harness test starts real timers through it
    "tests/conftest.py",  # its fixtures run around every harness test
    "tests/fixtures/channel-mcp-log/*",
    "tests/fixtures/input-box-stub.py",
    "tests/fixtures/menu-pane-stub.py",
    "tests/fixtures/pulse_channel.py",
    "tests/fixtures/pulse_clock.py",
    "tests/package_fixtures.py",
    "tests/test_pane_send_verified.sh",
    ".github/workflows/test.yml",  # its harness job
)
# A document as code names it: from the top of the repository, and not a folder's own README.
DOCUMENT = re.compile(r"(?<![\w./-])(?:(?:documentation|changelog\.d)(?:/[\w./-]*)?|README\.md|CHANGELOG\.md)(?![\w/-])")
# They read documents whose names stand elsewhere: in claudlobby/switches.py, and in tests/test_script_consumers.sh.
MORE_READERS = ("tests/test_switches.py", "tests/test_sh_suites.py")
LANE = "Linux tests of these documents"


def _matches(path, globs):
    return any(fnmatchcase(path, glob) for glob in globs)


def of_the_harness(path):
    """Whether the harness runs for a change to this path."""
    if _matches(path, HARNESS):
        return not path.endswith(".md")
    named = macos_choice._test_local()._is_test_file(path) and (REPO / path).is_file()
    return named and macos_choice.has_harness_tests(path)


def documents_named(source):
    """The documents and their folders that a file's code names. Comments and docstrings read nothing."""
    tree = ast.parse(source)
    texts = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return {found.rstrip("/.") for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in texts
            for found in DOCUMENT.findall(node.value.lstrip("/"))}  # as in f"{REPO}/README.md"


def _reads(named, paths):
    """Whether code that names these reads one of the changed documents. One that names a document
    of the repository reads that one. One that names a folder, or a README, may read anything."""
    return any(name in paths or not name.startswith(("documentation/", "changelog.d/")) or (REPO / name).is_dir()
               for name in named)


def readers(paths):
    """The test files that read these documents, by themselves or through a helper in tests/."""
    rule = macos_choice._test_local()
    found, helpers = set(), []
    for name in rule._git("ls-files", "tests").splitlines():
        if not name.endswith(".py") or not (REPO / name).is_file():
            continue
        if _reads(documents_named((REPO / name).read_text(encoding="utf-8")), paths):
            (found.add if rule._is_test_file(name) else helpers.append)(name)
    return sorted(found | set(rule.related_test_files(helpers)))


def choose(paths):
    """What a change to these paths runs: `suite` and `harness` say whether the whole of each does,
    and `tests` holds the files that stand in for the suite."""
    harness = sorted(filter(of_the_harness, paths))
    suite = not all(_matches(path, DOCS) for path in paths)
    tests = [] if suite else sorted({*macos_choice._test_local().pinned_test_files(), *readers(paths), *MORE_READERS})
    return {"suite": suite, "harness": harness, "tests": tests}


def described(choice):
    yield ("The whole Linux suite runs." if choice["suite"] else
           f"This change touches only documents, so {len(choice['tests'])} test files stand in for the suite: the pinned "
           "lists and those that read documents.")
    yield ("The harness runs, for " + ", ".join(choice["harness"]) + "." if choice["harness"] else
           "The harness does not run: this change touches nothing it tests (HARNESS in tests/linux_choice.py). "
           "Main's next Linux run has it.")


def main(argv):
    try:
        if argv == ["choose"]:
            choice = choose(macos_choice.changed_paths(os.environ["GITHUB_SHA"], os.environ["PR_HEAD"]))
            print("\n".join(described(choice)))
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"suite={json.dumps(choice['suite'])}\nharness={json.dumps(bool(choice['harness']))}\n"
                             f"tests={' '.join(choice['tests'])}\n")
        elif len(argv) == 2 and argv[0] == "check":
            print("\n".join(ci_shards.check(Path(argv[1]), LANE, 1, [], whole=False)))
        else:
            sys.exit(__doc__)
    except (macos_choice.ChoiceError, ci_shards.ShardError) as error:
        print(error, file=sys.stderr)
        print(f"::error::{str(error).splitlines()[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
