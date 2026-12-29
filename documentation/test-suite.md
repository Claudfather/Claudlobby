# Running the test suite

How to get a result you can trust out of `./.venv/bin/pytest`. Moved from the root `CLAUDE.md`
in #2035, which keeps a short summary; the rules are unchanged.

**Plane test isolation.** Run tests from a disposable checkout with its own
editable-install venv and scratch HOME; never from a live fleet root. Pytest's
session and function defaults silence incidental emission, and both shared
child-env builders do the same. New subprocess tests use `constructed_env`;
intentional recording uses `constructed_env(**scratch_plane_env(root))`, with a
pytest-owned root and private socket. Direct Python database writers still need
explicit scratch roots: the silencer is not a database access control. See
[`documentation/testing-plane-isolation.md`](testing-plane-isolation.md)
for recording, standalone-shell, and census conventions.

**Build test resources in the disposable export.** After its editable install, run `.venv/bin/python tests/prepare_resources.py --disposable-checkout "$PWD"`. Index a history-free export with `git init --quiet && git add --all` first. Reprepare after source changes. Compare separate prepared before/after exports; a stash/pop in one prepared tree leaves stale assets and is not a valid comparison.

**`python3 bin/test-local.py [pytest args]` does all of the above for a few tests.** It exports this working tree, makes a Python 3.11 venv with uv, prepares resources, runs the named tests (or, when no argument names a test path, the test files changed against `origin/main`) with a scratch HOME/TMPDIR and the venv on `PATH`, and removes the export and venv afterwards. Run it unsandboxed. It runs only what you name. CI runs the full suite. For a before/after comparison, run it once at each commit.

**Run `python3 bin/test-local.py --push` before every push, with the change committed and `origin/main` merged in.** It says
what four of GitHub's checks would find, in under two minutes:

- *Changelog fragment*, by that check's own code.
- *content-check*: addresses, keys and home folders in the added lines. The operator's private list is on GitHub only.
- *Rollout check*, with `--body FILE` holding the pull request's description.
- *tests*: every test file is loaded, so one that imports a name you renamed shows, and the pinned lists (below) run.
  Then, with two workers: the test files you changed that are known to be quick, the ones never timed before (for two
  thirds of the time left, to the first failure), and the quick ones that name a changed file, cheapest first.
  The quick ones are those whose known times add up to 80 seconds or less.

Changed test files known to be slow run last, for the time that is left and to the first failure. It names those of each
group it could not finish, with the command that runs them, and counts the slower ones that only name a changed file.
A part that runs out of time, the pinned lists too, doesn't refuse the push; a test seen to fail before the cut does.
When no test ran to its end, a line says so.
On a slow computer `--limit SECONDS` gives the tests longer (the default stops them 105 seconds after the start);
`--hook` takes none, since `bin/push-hook.py` stops it at its own time. It says when an added line skips a test,
which GitHub counts, though it misses a skip marker that is only reused. When tests fail and time is left, it runs them
on the base branch too and says which fail there, so you know a fault that is not yours. Otherwise it prints the `--on`
command that does. A test file that doesn't load there either, with the same error, is named and doesn't refuse the
push. With less than 1.7 GB of free disk it runs only the pinned lists, and says so. It is no full run: it leaves out
`harness` and `quarantine` tests, and it can't show what only Linux or only a Mac does.

`python3 bin/push-hook.py install` makes git run that check by itself before each push of this clone, from any of its
worktrees; `remove` takes it away. It tests the last commit and refuses only for something that commit does wrong. It
names what the base branch fails too or may fail, and what it had no time for. When it can't do its work (no Python,
under 2 GB of free disk, a crash, too little time) it says so and lets the push through. `git push --no-verify` skips
it. It takes three minutes at most, so give a push that long, and don't cut its output with `head`, which ends the
check. For a branch on another unmerged branch, once: `git config branch.<name>.pushBase <that branch>`.

A branch that sits on another unmerged branch adds `--base <that branch>`, and its pull request opens with the same
base. Opened against `main`, it also shows the lower branch's changelog note, and *Changelog fragment* fails. Its base
is set to `main` once the lower branch is merged, before it is merged itself.

**Nothing merges before its own Linux run has passed**, on the exact commit that merges. A fault that reaches `main`
fails every other branch's run until it is fixed.

**A throwaway or measuring branch never ends in a failed run.** A failed run alerts the person whose account pushed it.
Such a branch opens no pull request, not even a draft. Its own workflow runs on a push to that branch only, sets
`continue-on-error: true` on each job, and writes its result to the summary, so read the result there and not from
the run's colour:

```yaml
on:
  push:
    branches: [measure/my-question]
jobs:
  measure:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - uses: actions/checkout@v4
      - name: Measure
        run: |
          rc=0; ./measure.sh > result.txt 2>&1 || rc=$?
          { echo "Result: exit $rc"; echo '```'; tail -50 result.txt; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
```

**`python3 bin/test-local.py --pins` runs only the pinned lists.** They are the tests marked `pin`:
exact lists and counts that an ordinary change has to refresh, such as the canary bots' expected
files. A failure names the list and where its refresh steps are; the command never refreshes one.
When a list that is not marked breaks a branch on CI, mark its test too, beside the test:
`@pytest.mark.pin("<the list>", steps="<where>")`. The front-end samples are left out, because they
take minutes.

**Three things about the test suite that will otherwise cost you an hour.**

*Run it unsandboxed — and do not diff sandboxed runs either.* `claudlobby/_runtime_scripts/` scripts call `mktemp -d`
into the real `$TMPDIR`. Under a restrictive agent sandbox those calls return `Operation not
permitted` and roughly **250 phantom failures** appear across every bash-script suite. They are
not real.

It is tempting to assume a *diff* of two sandboxed runs is still sound, since the sandbox
penalises both equally. **It is not.** A test the sandbox already breaks fails in the before run
*and* the after run, so it cancels out of the diff — and any regression you introduce inside it
is invisible. That is not hypothetical: it is exactly how a `claudlobby_cli` regression reached
CI in #947, after a sandboxed diff reported one clean delta. Take the baseline unsandboxed or
not at all.

*Know the baseline, and measure it.* On 2026-10-25 the whole suite was **green** on macOS:
`10294 passed, 116 skipped`, rc 0, at `c7529c7`. That was a full unsandboxed run of a prepared
export on Python 3.11, #2517's before run. It has been red before: 34 failed / 2125 passed on
2026-08-01, 24 of them the `tests/test_setup_backbone.py` cluster (#951). It can go red again,
so take the baseline from a fresh before run, never from this paragraph. Do not assume your
change caused a failure, and do not assume it didn't because the *count* matched — compare the
failing test **names**:

Prepare two separate disposable exports, one at the base commit and one with
the candidate bytes. Give each its own editable-install venv, run
`tests/prepare_resources.py --disposable-checkout "$PWD"` in each, then compare
the failing test names and counts. Reusing one tree with `git stash -u` removes
the prepared assets from the before run and hides regressions.

*An empty diff is not the same as a clean one.* The naive `pytest | grep ^FAILED` this
recipe used to print was wrong in **two independent directions**, and it could also fail
*as a mechanism* while looking fine. **Three checks, all load-bearing, each covering what
the other two cannot** (#1035). Drop any one and a live hole reopens.

| rc | situation | what the naive check did |
|---|---|---|
| 0 / 1 | passed / real failures | missed every failure — `addopts` was `-rs` then (`-rsfE` now), which **replaced** pytest's default `fE` reportchars (`-r` is store, not append), so no `FAILED` line was ever printed |
| 2 | collection error, suite aborted | printed `ERROR`, not `FAILED` — and the count line reads `1 error` rather than `N failed, M passed`, so counts do not catch this one either; the rc gate does |
| 4 | bad path or flag | **invented a failure** — `ERROR: file or directory not found:` matches, so a typo in the *after* run fabricates a regression |
| 5 | nothing collected | nothing to match — reads clean |
| 127 | no `.venv` (e.g. run from the shared install, not your checkout) | nothing to match — reads clean |

1. **The `rc` gate — catches *the run did not complete*.** `rc` not in {0,1} → the diff is
   not evidence. Only this sees rc 2 / 5 / 127, where zero or partial tests ran. Scoping
   cannot: those emit no summary block to scope to.
2. **Scoping to the summary block — catches *phantoms inside the evidence band*.** Captured
   logs and `log_cli` output appear *above* that banner; only pytest's verdict lines appear
   inside it. Only this sees the rc 0 / rc 1 phantoms; the gate cannot, because they exit
   inside the band it certifies. Also makes `--tb=no`, verbosity and `log_cli` irrelevant
   by construction.
3. **The count line — catches *how many*, the only axis that moves on an already-red suite.**
   When the before run is red, `rc = 1` is the **normal state of both the before run and the
   after run**. The gate then cannot tell a healthy 34-failure baseline (2026-08-01's) from a
   38-failure baseline plus four regressions: both are `rc 1`. It can only discriminate *did
   not complete* (rc 2 / 5 / 127). On a suite that is already red, counts are not a hedge;
   they are **the** signal on the only axis that changes. When the before run is green,
   `rc 1` in the after run is a regression signal by itself, but read the names and counts
   anyway.

   They are also the last survivor when the names mechanism itself breaks — which is exactly
   what #1012 did here. Measured on this suite: `1 failed, 20 passed` printed correctly
   while `grep "^FAILED"` returned **0 lines** and no summary banner was emitted at all.
   Names dead, `rc` still 1, diff lands inside the evidence band and reads clean. **A count
   change with an empty name diff is evidence the names mechanism is broken, not a clean
   run.** Counts are a cross-check rather than a substitute — they miss rc 2, where the gate
   covers. Ravi validated counts-plus-names on ai-platform under this same bug, catching
   **four** real regressions the old recipe called clean; clog established the
   baseline-is-red reasoning.

**Never pipe pytest into grep.** You would capture *grep's* status, which is only ever 0 or
1 — every broken mode laundered into "this is evidence" and the gate passes silently.
Redirect, read `$?`, then grep the file. Same `${PIPESTATUS[0]}` trap as
`gh api ... | head`.

**CI's lanes: quarantine a flaky test, never deselect it.** On each platform, each test runs in
exactly one CI lane, chosen by its markers (pinned by `tests/test_ci_lanes.py`). On a pull
request, `test.yml` runs `-m "not quarantine and not harness"` on each supported platform, Linux
with Python 3.10 and macOS with Python 3.11, in shards (below); a `harness` job runs the
validation harness (`@pytest.mark.harness`) beside them, on Linux with Python 3.11 (in three
shards behind a gate; below) and on macOS; on a pull request it runs only for a change to what it tests (below);
a pull request runs the whole macOS side only with a label, and otherwise a part of it (below);
and `quarantine.yml` runs every test marked `@pytest.mark.quarantine(issue=<N>)`. The `pytest`
job runs the shards' selection on Linux with Python 3.11, in release runs only (below), in shards. The `[vault]`
tests skip in the shards and in `pytest`, and run in conformance's `vault-tests`. Fix a flaky
test when its cause is clear and small. Otherwise quarantine it: it leaves the required lanes
(the shards, both platforms' harness, `pytest`, conformance's `vault-tests`) but still runs on every
PR and push to main, in a check nothing should require. Collection refuses a quarantine that
names no tracking issue. Never `--deselect` or `-k` a test out of a workflow: a node id that
stops matching deselects nothing and says so nowhere. `tests/macos_choice.py` does so for one test, whose name a test checks. The suite still runs everything locally,
and `pytest -m "not quarantine and not harness"` mirrors the required lanes. A quarantined test
that shows up in your before/after name diff is a known flake, so rerun it on both arms before
attributing it.

**What a pull request leaves out on Linux.** Main runs everything within about an hour of the merge, so a push
runs a part, chosen by the job `choose` (`tests/linux_choice.py`), whose log names what it chose:

- **Slow tests that the PR doesn't need.** Every test of at most three seconds by `.test_durations` runs (`SLOW_SECONDS`), and
  so does every test without a recorded time. A slower one runs when the PR changes its file, or when its file belongs
  to a changed one: by name, or because it uses it, as for the macOS job below. A slow shell suite (`tests/test_*.sh`) runs when the PR
  changes it, or a file that its text names; what it reaches only through another script is left to main. The check's log says how many
  stayed out. They share one to six machines, by how long they take.
- **The harness**, unless the PR changes what it tests: a test file that holds harness tests, or a file on the list
  `HARNESS`. A test fails when only harness tests name a file and the list does not have it. The check `harness`
  is then green, and its log says that nothing ran. Main's next Linux run has the harness.
- **Most of the suite, when the PR changes only documents**: `documentation/**`, `README.md`, `CHANGELOG.md` or
  `changelog.d/**`. One job then runs the test files with pinned lists and those whose code names a changed document, a folder of
  documents or the README. The check is green only when each of their tests ran. A
  `.md` file in the library, the skills or the templates is no document here, because the product reads it.

Everything runs when the PR changes the test setup itself (`SETUP`, or a file that `tests/conftest.py` loads), when no
test is found for a changed file, and when `choose` fails.

The check is called `pull request tests (ubuntu-latest, py3.10)`, never `supported (ubuntu-latest, py3.10)`: that name is for the runs
of everything, on main and in release runs. A green PR can therefore still turn main red.

A slow test that must run on every push whatever changed, such as one that guards a security boundary or that reads the
whole package, carries `@pytest.mark.every_push(reason="...")`. A `pin` test runs on every push too. Each one makes every push slower, so keep them few. Don't mark a test as slow by
hand: its recorded time decides. When a new test takes more than three seconds, the check's log names it, and it runs on every
push until `.test_durations` has its time (below).

**What a pull request proves on a Mac.** A ready PR gets one macOS job (`macos-changes.yml`,
`tests/macos_choice.py`) of about ten minutes at most: six by the recorded times, which are Linux's except for the first step. In this order,
the shortest first within each step, until they are full:

1. the tests that only a Mac can run (`MAC_ONLY`, which holds their times on a Mac). The one that turns a team's job on and
   off takes three minutes, so it runs only when the PR changes a file it uses, and starts first. The log names that file, or says that the test was left out;
2. the test files the PR changes; of one that does not fit, the tests whose own code changed;
3. the test files that belong to a changed file by name: for `config.py`, `test_config.py` and then `test_config_*.py`;
4. the test files that use a changed file: they import it or give its file name. Only for a file in
   `_runtime_scripts`, or one whose test file of exactly its name does not exist or fit. When there are none, those with
   its name anywhere in them.

The log names what did not fit and is left to the nightly, and the changed files for which no test runs. It counts the
test files that only use a changed file whose own tests run here. `conftest.py` counts as
one of these, because nearly every test uses it. A file with no recorded time counts as an average test for each it holds, and the log
names it. The job stops the tests after 15 minutes, and says that it was the limit and not a failed test. No harness test runs
here: none has a recorded time, and the canary's take about 50 minutes. The check `changed tests (macos-latest, py3.11)` is green only when every
chosen test ran, or when none was needed. It is red when the changed files can't be told, when the
macOS job did not finish, and when tests that the PR adds, and that ran here, skip on macOS without raising the ceiling.

A PR that changes only `documentation/**`, `changelog.d/**` or a `.md` file at the top of the
repository starts no macOS job.

**What only the nightly and a release run prove.** The whole suite and the Git installation rehearsal on Linux with
Python 3.11 run only there. A fault of that version alone therefore shows up about a day after its merge, a little
more on a quiet night, unless the harness, which runs on 3.11, or a PR's macOS job meets it. So does a test that
leaves files nobody can delete: only the 3.11 suite and the nightly one-process run check that. A test that fails
only now and then, or only after certain others, also takes longer to show up, because main's runs have the suite
once and not twice. A branch cannot run the Linux 3.11 suite on GitHub: merge the fix, then start a release run of
that commit (below). The whole suite and the whole harness run on macOS
only there too (below). So a change that breaks a distant test only on a Mac, or any harness test there,
shows up at night, about a day after its merge, not on the PR and not in main's Linux run. Cold-host validation still applies to changes to onboarding commands.

Open a PR as a draft while you iterate and mark it ready when its Linux lanes are green. Marking
it ready repeats none of them. It starts the macOS job, unless that commit already has a green macOS
result. An unlabeled draft runs nothing on macOS. A gate that did not run is shown by its matrix key,
`matrix.macos-changes-not-run` or `matrix.macos-ci-not-selected`, never by its check name. The check
name `supported (macos-latest, py3.11)` is reserved for the gate of the whole macOS suite. See [supported-platform testing](testing-platforms.md)
for how the check name interacts with branch rules.

The `macos-on-draft` label asks for the whole macOS suite and its harness on any PR, draft or ready, in
place of the one job. Use it for a change to how the tests or macOS support work in general, or on a
long-lived draft that other PRs merge into. A fresh workflow event, such as
a push, picks up label changes. Re-running an older run uses its original draft flag and labels
and can cancel a newer run in the same concurrency group. Merging or closing a PR cancels
what is left of its runs (`stop-tests-on-close.yml`), which frees its macOS slots. GitHub starts no such
workflow for a PR with a merge conflict, so cancel those runs by hand when you close one. When a run is
cancelled, summary checks that had not finished read `cancelled`, not passed or failed. A release run needs three of the account's
five macOS slots (two shards and `harness-macos`).

**Release runs: everything on one commit.** `release-tests.yml` runs Linux 3.10, Linux 3.11, macOS and both
harnesses on one exact commit of main and writes the commit status `release tests`. Green: every part ran and passed.
Red: the last run did not pass, or was cut off or stopped. Yellow: the first run has not ended yet. No status: never
tested. It changes only when a run ends, so a green commit stays green while it is tested again. To start one:

    gh workflow run release-tests.yml --ref main -f commit=<full 40-character id>

It refuses a short id, a commit that is not one of main's own, and one from before 2026-12-23 (#3780), whose
test helpers do not know today's parts. It starts no tests when the commit already passed or its run is going.
After a random failure, re-run the failed jobs: the status follows. When a later run of the commit is red, a re-run of
the older one does not make it green: start a new run.

**The newest version that passed** is on the branch `tested`, in the one file `version`: the full id of main's newest
commit with a green `release tests`, or nothing when there is none. The last job of a release run that tested something writes it, so it
follows a result within minutes, also back to an older commit when the newest one turns red. If that job fails, re-run
it: until then the file keeps the older answer. Don't delete the branch or write to it by hand. To read it: `git fetch origin tested && git show FETCH_HEAD:version`.

The nightly is a release run of main's newest commit. The first look (below) after 03:00 UTC starts it, once a night, also
beside a release run of the same commit that is going. When the commit has already passed, it ends after its check and tests nothing. GitHub starts a workflow's own schedule 6 to 11 hours late, so
the nightly does not wait for one. On a night without a merge and without the end of a run it still comes with the late
timer, in the morning. A red nightly, or one that could not check its commit, opens or
comments on a `nightly-macos` issue.

`one-process.yml` runs the whole suite in one process every night, so a test that fails only after another one shows up
there. It has no say in `release tests` and its own `nightly-one-process` issue. When it is cut off by its time
limit, it ends `cancelled` and the issue says that it did not finish.

**Main's Linux runs take turns.** A merge starts no run itself. `main-tests.yml` looks at every
merge, at the end of every Linux run and every three hours, and starts `test.yml` for main's newest
commit when no such run is going and that commit has had none (`tests/main_runs.py`), at most one an hour, counted
from start to start. When the hour is not up yet, the look waits for it, so the last merge of a burst gets its run too.
So nothing is started only to be cancelled, and a run tests every merge since the last one. It runs Linux 3.10 and the
Linux harness. It leaves out Linux 3.11 (`pytest`) and macOS on purpose, and its last job, `Every part's result`, turns
the run red when any other part is missing. Its event is
`workflow_dispatch`: `gh run list --workflow tests --branch main --event workflow_dispatch`.

A fault that shows only after a merge can take up to an hour and a half to turn up. When main is red and a fix is in, don't
wait for the hour: `gh workflow run test.yml --ref main` starts a run at once, or right after the one that is going.

Each commit on main carries the status `linux tests on main` (`full tests on main` until 2026-12-23, when the runs still
had macOS). Green: a green Linux run contains the
commit, its own or a later one, which the text then names. Red: the commit's own run did not pass;
a later green run does not change that. Yellow: no green Linux run contains it yet. The
cause of a red run is in one of the merges since the last green one. Read this
status, not the other checks on the commit: those pass without these tests.

**Which merge turned main red.** `gh workflow run find-merge.yml --ref main -f run=<id of the red run>` runs that run's failed tests, and no
others, on the last commit with a green run and on each merge after it (`tests/find_merge.py`). One machine does it, in a few
minutes for each merge. Before it blames a merge, it runs the test on that merge and the one before it again. The summary names
the merge for each test, or says that the test does not always fail.

A failed run does not hold up the next one. A run marked `cancelled` ran into a time limit, or
somebody stopped it, so open it. It counts as finished and red, and is not started again by itself:
re-run it, or wait for the next merge. After a re-run the status follows the new result. Re-run an old
run only when no newer one is waiting, because GitHub keeps one waiting and the re-run takes its
place. A commit more than 200 merges back that no green run contained stays yellow. To make a look
by hand: `gh workflow run main-tests.yml --ref main`.

**CI's shards.** Linux's suite runs in `TEST_SPLITS` (six) shard jobs (`test.yml`),
`supported (ubuntu-latest, py3.10) shard 1` to `shard 6`, or on a PR in as many as it needs, `pull request tests
(ubuntu-latest, py3.10) shard 1` and so on, and macOS's in `MACOS_TEST_SPLITS` (two),
`supported (macos-latest, py3.11) shard 1` and `shard 2`. A shard runs one test per core of its
runner at a time (pytest-xdist: `-n 4` on Linux, `-n 3` on macOS, with a short `--basetemp` because
xdist's nested worker directories push Unix socket paths past macOS's 104-byte limit). In release
runs the Linux 3.11 suite runs the same way, in six jobs, `pytest shard 1` to `shard 6`, behind a gate named
`pytest`. Besides these, only a PR's macOS job passes `-n`, so local runs stay serial. pytest-split
hands each shard a share by the recorded times in `.test_durations`, on macOS with those of the single tests in `MAC_ONLY` added. Each shard first lists the
whole suite it collected, in the step and environment it runs it in. The platform's gate job
carries its check name, `supported (ubuntu-latest, py3.10)` (on a PR `pull request tests (ubuntu-latest, py3.10)`) or `supported (macos-latest,
py3.11)`, and passes only when every shard passed, every shard listed the same suite, the shards'
JUnit reports hold each listed test exactly once, and the platform skipped no more tests,
counted across all its shards, than its ceiling in `tests/ci_shards.py` (`SKIP_CEILINGS`). A
change that adds a skip on a platform raises its ceiling in the same change and says why. A new test
that only a Mac can run also goes into `MAC_ONLY` in `tests/macos_choice.py`, with its seconds there. A test
id must not change between runs: a parametrize value that embeds something random (a fresh
uuid, the time) needs explicit `ids=`, or the shards' listings disagree. To run what one shard
ran, with the `dev` extra installed: `PYTHONHASHSEED=0 pytest -m "not quarantine and not
harness" --splits 6 --group 3 --splitting-algorithm least_duration`.

The Linux harness runs the same way, in `HARNESS_SPLITS` (three) jobs, `harness shard 1` to `shard 3`,
behind a gate named `harness`. Each runs one test at a time on a runner of its own, because the
canaries on one computer share its systemd user manager and can disturb one another. They share
the tests by count: `.test_durations` holds none of them. The macOS harness is still one job.

**Refreshing `.test_durations`.** A test missing from it gets the average time and runs on every push. Stale times
make the shards uneven, and a test that became slow or quick is treated as before. Only a run of everything leaves a `test-durations` artifact. The file's times come from the Linux shards'
JUnit reports: on 2026-12-24 from the nightly's, and from main's next run for the tests added after it. xdist cannot store times, and tests that are quick on Linux but slow on macOS
can end up in one macOS shard, so compare both platforms' shards after a refresh. A PR's macOS job also keeps
its six minutes by these times: the staler they are, the longer it runs, and so it does after a run on quick machines. Judge drift over several green runs, not one:
runner speed alone moves a shard a long way (with the same tests, one macOS shard took 10
minutes in one run and 16 in the next). When the macOS shards stay more than about a quarter
apart run after run, take the `test-durations` artifact of a green nightly (a
run on quick machines alone records times that are too short for the macOS job) and commit it at the repository root: `rm .test_durations`, since `gh run download`
will not overwrite it, then `gh run download <run-id> -n test-durations`.
