# Supported-platform testing

The default suite runs on three GitHub-hosted platforms: Ubuntu with Python
3.10 (the declared Python minimum) in main's Linux runs and in release runs, as
`supported (ubuntu-latest, py3.10)`, and in part on every pull request, as `pull request tests (ubuntu-latest, py3.10)`
([what that leaves out](test-suite.md)); macOS with Python 3.11 on PRs with the
`macos-on-draft` label and in release runs, of which the nightly is one,
as `supported (macos-latest, py3.11)`; and Ubuntu with
Python 3.11 as `pytest`, in release runs only. Any other ready PR runs only
the macOS tests of what it changes, as `changed tests (macos-latest, py3.11)`
([what that proves](test-suite.md)). Each supported
platform's suite runs in shards (six on Linux, each running four tests at a time, and two on macOS, each running three),
behind a gate job that carries its check name ([test-suite.md](test-suite.md)).
These platforms do not expand our support promise.
No workflow deselects a test: `tests/test_ci_lanes.py` refuses `--deselect` and
`-k`, and a flaky test is quarantined instead. Optional vault/model/auth tests retain their skip reasons.

Every lane installs the package in a local virtual environment. Its log,
JUnit report (including skip reasons), completion marker and exit status are
uploaded even on failure. Run targeted checks in an
isolated checkout with scratch HOME and Plane isolation first; this repository
can also be a live fleet installation, so running an unreviewed full suite in
that installation is unsafe.

Native macOS coverage uses `/bin/bash`, `plutil`, `ps`, and the native long-path
bridge process test. The launchd lifecycle test additionally requires both
`CLAUDLOBBY_CI_NATIVE_SMOKE=1` and `RUNNER_ENVIRONMENT=github-hosted`. A local Mac
skips service mutation by default. On the hosted runner it composes a plist
with a unique `claudlobby-ci-<random>` prefix and a scratch launcher, observes
its harmless process, and boots out only that job. Cleanup is asserted both
for normal completion and an assertion raised after startup. No fleet
installer, authenticated bot session, Telegram account, or live fleet is used.
An unavailable launchd domain is a failure in this opted-in lane. The macOS
gate's JUnit check also refuses missing, skipped, duplicate, or failed native
observations across its shards, including each no-pidfile, early-exit and
post-readiness startup-cleanup case.

Bridge process startup owns cleanup from the moment it spawns: failure to
write readiness, an early exit, and failures after yielding all reap the
private process group. The group ID is the session leader's original PID,
which remains usable after the leader exits. The post-readiness case injects an
exception after the leaf has written its readiness PID but before the fixture
returns ownership to its caller.

The one-time mutation and deliberate-failure checks used to validate this CI
setup are retained as historical evidence: the [intentional failure run](https://github.com/Claudfather/Claudlobby/actions/runs/36248906539)
failed on the injected assertion, and the [restored run](https://github.com/Claudfather/Claudlobby/actions/runs/36313493053)
passed all three lanes at `6ff6ddff4133e2d7dda01a69e3003f6e9dcf037d`.
The historical mutation driver remains available in that commit; it is not
part of recurring CI. Main's runs and release runs still hold the complete suite,
including native cleanup regressions and the seven-case JUnit gate, across its
shards, each within its job's limit.

The checks must pass in the PR and then be selected as required checks in the
repository's default-branch ruleset. Adding jobs alone does not enforce that
merge policy. At implementation start, `Protect Main` required one approving
review and no status checks; enforcement of these three names is pending
operator approval. On a pull request `pytest` is skipped (it runs on
main), and each `supported` name is a gate job over its platform's shards: a
rule that requires a check names the gate, never a shard. A pull request's Linux gate is `pull request tests
(ubuntu-latest, py3.10)`: no `supported (ubuntu-latest, py3.10)` is reported there, so a rule cannot require that name. When the macOS
lane skips, or its run is cancelled before the shards finish, its gate appears under `matrix.macos-ci-not-selected`. A required check
reads a skipped job as met: a skipped result under the gate's own name would say that the
whole suite passed on macOS. The gate of a PR's own macOS job works the same way and shows as
`matrix.macos-changes-not-run` on a draft. No rule for every
PR can require either name: a labeled PR gets the whole suite's, and any other PR gets `changed tests
(macos-latest, py3.11)`, which also reports when no macOS job is needed. Removing a lane later
requires updating its required-check rule together with the workflow so a
nonexistent check does not block every merge.

Runner labels and availability are documented in
[GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
Native observations establish utility and harmless service behavior; they do
not prove authenticated bot startup or fleet rollout.

The unified-CLI integration reuses the final net change from
[#1859](https://github.com/Claudfather/Claudlobby/pull/1859) at
`476d33038ae97a2c89f3946467faad99aa785c8b`. Each lane also prepares the selected
editable package's resources and runs with private HOME, TMPDIR and XDG paths
with Plane emission disabled. Native composition fixtures explicitly select
their package resources and put their replacement launcher in a private native
directory. Historical upstream results above do not certify this integration;
its platform jobs must supply fresh evidence.
