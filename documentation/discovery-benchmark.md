# Measure installed discovery

Use the optional inventory scenario of the [runtime cost harness](../harness/cost_baseline.py).
It reads two pre-provisioned disposable installations, one selected destination per process.
It never provisions, sends, starts or stops anything. **Keep the flag.** The no-argument
harness exercises eleven other paths, including a real canary send.

## Prepare one cell

Use a [prepared disposable export](test-suite.md) and private HOME and TMPDIR.
On the target hardware prepare two independent managed fixtures with their own
native labels, data, recorder and channels disabled. Use the same synthetic fleet
names, bot roles, stopped records, ready sessions, bridge mix and telemetry in
both. Check the actual stop records and session identities independently before
and after. An absent observation alone cannot prove intent. The standard
two-bot canary and its legacy pulse overlay share sessions and cannot qualify
a multi-fleet workload.

Choose the machine, load, case, transport and candidate cost before sampling.
For a representative workload use four fleets with 21 bots, 17 ready and four
intentionally stopped. Include at least one ready and one stopped bot in the
scoped fleet. Record the load generator, duty cycle, hardware, OS, Python and
exact reviewed revisions in the private run notes. Repeat the same workload
first at idle, then under the same concurrent synthetic work in both arms.
An uncontrolled load change invalidates the comparison. Never flush caches.

Keep the input and raw results outside Git. This small example illustrates
the file format. Replace each revision and fingerprint with the full values
from that arm's independent publication record. For SSH, the installation and
HOME select the **client**. The revision and fingerprint select the **destination**.

```json
{
  "mode": "score", "machine": "pi", "load": "quiet", "transport": "local",
  "case": "scoped_running", "scope": "studio",
  "arms": [
    {"install": "/canary/a/install", "home": "/canary/a/home",
     "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
     "fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    {"install": "/canary/b/install", "home": "/canary/b/home",
     "revision": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
     "fingerprint": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
  ],
  "fleets": {
    "studio": {"manager": "lead", "sessions": {"lead": "ready", "writer": "absent"}},
    "support": {"manager": "guide", "sessions": {"guide": "ready", "scout": "ready"}}
  }
}
```

```sh
umask 077
.venv/bin/python harness/cost_baseline.py --inventory "$PRIVATE_SPEC" > "$NEW_REPORT"
```

Run a separate file for each combination. Cases are `fleet`, `bots`, `running`,
`scoped` and `scoped_running`. The last two use `scope`. Machines are `mac` and
`pi` (Linux). Loads are `quiet` and `loaded`. Labels describe the operator's setup.
The harness does not generate load or certify the machine.

| Transport | Evidence required |
|---|---|
| `local` | Direct installed CLI on the target. Omit `host`. |
| `fresh` | Give each arm a reviewed `host` label for a dedicated direct alias with sharing disabled, no control path, no proxy command and no jump host. Record the first connection separately. |
| `reused` | Use an already running private master. A dedicated client alias must select its absolute socket with `ControlMaster no` and `ProxyCommand false`, making a fresh fallback fail. The harness checks the effective settings, live master and unchanged socket around each invocation. |

Use a dedicated disposable SSH account with its own reviewed configuration and
keys. OpenSSH can consult the account home even with HOME overridden. Do not
edit an operator's SSH settings. The harness cannot start a master or approve
a route. A failed check keeps the row and invalidates that comparison.

## Read the evidence

- `score` records the first call per arm separately, then two rounds of 15
  pairs. AB and BA alternate and the second round reverses the first. Every
  call spawns the installed launcher and measures through output EOF and exit.
  The 20-second outer guard bounds a failed process. Output over
  1 MiB ends the child and records an oversize failure. Internal deadlines
  stay unchanged. The inventory JSON Lines table includes every exit, returned row
  count, missing expected row numbers (one-based, sorted by fleet then bot),
  coverage, identity match and errors. It checks scope, roles, order, session
  state, a new observation timestamp, provenance and the complete counts even
  after filtering. Missing display, activity or heartbeat fields and unexpected
  warnings invalidate the sample. The heartbeat value may be null.
- Summary statistics use all timed calls including failures. Report n, timed n,
  failures, median, nearest-rank p95 and maximum by arm. Failed or mismatched
  pairs have a null saving. Warm local and reused SSH each require all 30 reads
  correct and p95 ≤2,000 ms. Never pool cells. Fresh SSH has no warm target.
  Exit 1 flags failed observations or a missed target. Invalid setup exits 2.
  A clean exit covers only the named cell.
- `fault` exercises a separately injected slow or unobservable peer. Set that
  expected session to `unknown`. Require exit 6 with the correct surviving
  rows and complete counts on both full and running-only reads. Keep a failed
  target in the report. This single pair has no tail estimate.
- `screen` compares the first parent of #3431 (`efcfa465`) with its merge
  (`2d74dd28`) directly on each target. Provide the full revisions and a new
  private `timings` file path. Each arm must first exercise the installed
  ancestry gate and catalog successfully. Five pairs per path test whether
  discovery reaches that gate. If both arms show zero calls, stop the historical
  comparison and record no demonstrated effect. There is no historical p95.
  Continue measuring current main regardless.
- `profile` takes two five-pair rounds with ordinary and separately traced
  reads. Choose a new `timings` file. Each difference includes wrapper overhead
  and replacement of the outer launcher step. Discard attribution if tracing
  alters coverage, causes timeouts or dominates the difference. Keep the
  independent ordinary `score` report.

The private file has mode 0600 and is created exclusively. The wrapper runs
the installed runtime half under the same maintenance checks and reader lock.
It traces startup from the wrapper's runtime entry, parser, binding and validation,
SSH, publication and stamp, initial and subsequent catalog reads, batches,
individual enrollment, in-process and native ownership reads, quiet checks,
session probes, per-fleet SQLite calls, wire
encoding, rendering and emission. Worker and nested intervals overlap. Compare
call counts, peak workers, misses, timeouts and inclusive spans individually.
Never sum them into wall time or subtract timestamps across machines.

For a remote profile also give each arm a separate approved `trace_host` label
for a disposable timing wrapper on the same destination. Only the traced calls
use this label. The destination owner runs the following from an explicit private
wrapper with fixed paths, the installed interpreter and a fresh local side path
per invocation. The wrapper limits the installed server to `identity`,
`fleet.list` and `bot.list`. Forward the original stdio unchanged. Keep side files on that
machine and match the ordered reads to the client run, excluding the approval
handshake. Missing destination evidence leaves destination attribution unknown.

```sh
exec "$INSTALL/env/bin/python" -I -B "$HARNESS/cost_inventory_trace.py" \
  "$INSTALL/bin/claudlobby" "$PRIVATE_DIR/read-$$.json" "$@"
```

## Qualification report

The synthetic fixture checks the instrument. Representative hardware qualification
remains open. Fill each row separately for every case and both load levels.

| Workload | Timed per arm | Coverage and errors | Median / p95 / maximum | Round savings | Target |
|---|---:|---|---|---|---|
| Mac local | 0 | Unmeasured | — | — | Unmeasured |
| Pi local | 0 | Unmeasured | — | — | Unmeasured |
| Reused SSH | 0 | Unmeasured | — | — | Unmeasured |
| First calls and fresh SSH | 0 | Unmeasured | — | — | Separate |

Report the largest supported cost and the limits on attribution. The
`paired_threshold` flag checks only whether the median A minus B wall saving
was at least 100 ms in **each** round with equal coverage. Before claiming a
gain, also prove the predeclared call ran and its work decreased in both rounds,
verify the independent session and load evidence and report the absolute warm
target separately. Retain negative results. With no supported cause, leave the
implementation alone.
