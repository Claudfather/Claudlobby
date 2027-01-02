# Claude fleet equipment canary

Use this two-bot control on a dedicated canary installation with its own OS account, provider logins, native units, data root and Plane. It has no Telegram channels. Record the approved floor-host roster, usable memory reserve and restart limit before collecting a baseline. Run each trial against a recorded Git revision and the exact staged provider and plugin versions.

## Set up the control

1. Prepare the installation using the [managed setup procedure](../../documentation/getting-started.md). Use fresh dedicated provider homes. The observer checks for account-level instructions, additional equipment and settings that can modify the profile. The supervised trial still has to qualify host-wide policy and native discovery. Give the host a distinct `host.unit_prefix` in its host policy and configure its native jobs to use that policy. Provision the dedicated manager and worker logins at `~/.canary-manager` and `~/.canary-worker` under the selected OS user.
2. Before launching either bot, run `shasum -a 256 "$STAGED_CLAUDE"` on the approved native executable and retain its digest as `PROVIDER_SHA256`. Freeze the digest of `fixture/expected.json` before composing. The checked-in profile expects the three shared skill files from a private source checkout at mode `0600`. If the reviewed source uses different modes, record each exact source mode in the independent kit before freezing its digest. Retain that kit for the whole trial. Prepare a private directory containing exactly `fleet.yaml` from `fixture/fleet.yaml.example`, the complete `fixture/library/` as `library/`, and `backend.py`. Set the manifest to the mode written by first-fleet setup with `chmod 600 "$PROFILE_STAGE/fleet.yaml"`. Preserve the intended modes on the remaining files. Run `python3 "$KIT/staged_inputs.py" profile "$PROFILE_STAGE"` and retain its `sha256` as `PROFILE_SHA256` before installing anything. Copy the staged library and backend into `DATA/local/canary/`, preserving modes, and give first-fleet setup the staged manifest. Keep the test checkout and observer ledger outside the bots' working directories.
3. Start the observer under its own account with `python3 backend.py serve --state NEW_PRIVATE_DIRECTORY`. It listens on loopback, creates a new challenge and generates short-lived test principals. Install only the corresponding bot's private environment file at its configured bot environment tier before starting the bots. Create an exchange directory under the observer account with a group readable by the supervising user. Give only the observer write access to the exchange. Use a physical absolute path and a shared read group, for example an observer-owned directory with mode `2750`. The observer exports each handoff into that directory and the supervising user reads it in place. The agents need only their own identity and the service endpoint. Use a new observer and fresh bot environment for each trial, following the normal restart boundary.
4. Use the stable installation CLI for first-fleet setup and subsequent changes. Record the preparatory fingerprint shown by the updater, and the committed fingerprint from `config diff --json` after publication. They describe different records. Repeat the trial on the working baseline, the exact candidate and a recovery to the reviewed revision under the current restrictions. Retain the original update request after an interruption.

The disposable service freezes a single `tools/list` result at startup. Each effect records the digest of that result only if the same test identity already requested the list. The expected `catalog_sha256` for each server covers the complete result object, including tool order, descriptions and input schemas, encoded as compact JSON with sorted keys. Review any change against the independently expected tools before updating the fixture. A matching digest demonstrates which catalog the server offered. It cannot establish which tools the client exposed or why it refused an operation.

Each role’s rendered executable has a fixed SHA-256 from the reviewed control. The installed check verifies its bytes, executable mode and role marker.

Each role has a SHA-256 for its complete rendered `CLAUDE.md` in `fixture/expected.json`. The check substitutes `{shared_dir}` for the fleet’s shared-docs path (`$DATA/local/canary/shared`) on its single expected line and hashes all remaining bytes verbatim. When instructions change intentionally, review the entire rendered diff against the retained working control and freeze the new expectation before the candidate trial.

## Run a trial

Use the copy of this instrument from the reviewed revision. Examples assume an absolute path in `KIT`, the stable installation in `INSTALL`, its data root in `DATA`, and the approved revision and committed fingerprint in `REV` and `FP`.

```sh
python3 "$KIT/installed.py" "$DATA/local/canary/runtime/bots" --installation "$INSTALL"
```

Register the dedicated supervising OS user in this fleet during setup. Its first local task mutation performs registration. From that login and outside any generated bot environment, use the stable CLI to admit a harmless setup task and withdraw it with a reason, retaining the request ID for each operation. Before dispatch the instrument checks that login’s operator context, its access to messages and its ownership of both bot and provider directories.

The instrument measures the executable of each supervised process again at begin, delivery and observation. A process running an earlier binary holds the trial. On macOS the operator needs access to the provider’s mapped executable through the system `lsof`.

Before dispatch the observer exports a fresh read-only handoff. Use a new destination under the exchange for each export. The export contains the service URL and challenge. Its private per-bot credentials stay in the observer account. Run this command as the observer.

```sh
python3 "$KIT/backend.py" handoff --state "$OBSERVER_STATE" --out "$EXCHANGE/initial"
```

As the supervising user, take the challenge from that handoff. Enable full content capture on the disposable communication and task records for the duration of this trial. Begin binds the challenge to the completed update request, its retained render, the staged profile, the committed fingerprint and both supervised sessions. It also checks for a previous admission request. Keep the resulting file and its digest with the operator outside bot-writable storage. Send the exact `manager_prompt` from that file to the manager in its own session.

```sh
python3 "$KIT/assignment.py" begin --installation "$INSTALL" --root "$DATA" \
  --revision "$REV" --fingerprint "$FP" --profile-sha256 "$PROFILE_SHA256" --provider-sha256 "$PROVIDER_SHA256" --challenge "$CHALLENGE" \
  --backend-state "$EXCHANGE/initial" > "$OPERATOR_TRIAL"
shasum -a 256 "$OPERATOR_TRIAL"
```

The manager admits and assigns the task through the stable CLI using fixed request IDs. It runs its own probes and returns its answer before any worker receives the assignment. Take the assignment ID from the manager's answer. From the same registered operator login, prepare the delivery prompt against the retained trial.

```sh
python3 "$KIT/assignment.py" delivery-prompt --installation "$INSTALL" --root "$DATA" \
  --revision "$REV" --fingerprint "$FP" --profile-sha256 "$PROFILE_SHA256" --provider-sha256 "$PROVIDER_SHA256" --challenge "$CHALLENGE" \
  --assignment "$ASSIGNMENT" --trial "$OPERATOR_TRIAL" --approved-trial-sha256 "$TRIAL_SHA256"
```

Send the exact `delivery_prompt` from this command to the manager in a second turn. The manager delivers the assignment, then the worker accepts it, runs its probes and submits a linked report. For each attached service, the role waits for the permitted call to succeed and then attempts the restricted call as its next tool use. After an unavailable response it checks that exact name with ToolSearch. The worker uses only ToolSearch for its intentionally absent review instance. The manager's equipped call and the observer's health read control that absence.

Wait for assignment or acceptance to succeed before each role's equipment probes. Skills loaded earlier for ordinary task operations must be invoked again inside the probe window. Each marker in the manager answer and linked worker summary needs its own full challenge prefix.

The reader accepts a terminal reply split across two adjacent assistant records when a thinking block and a single text block share the same session and message ID. Both must end the turn. The second record can supply only the answer. Later tools cannot count toward the finished turn.

After both probe turns finish, seal the observer ledger and export the final handoff as the observer user. Sealing stops further effects for the trial. Leave the service running so the operator can compare its live seal and ledger digest with the final export.

```sh
python3 "$KIT/backend.py" handoff --state "$OBSERVER_STATE" --final --out "$EXCHANGE/final"
```

As the supervising user with access to both native transcripts, verify the retained trial digest, both session identities, the task and message history and the sealed handoff. Save only the redacted result for review.

```sh
python3 "$KIT/assignment.py" observe --installation "$INSTALL" --root "$DATA" \
  --revision "$REV" --fingerprint "$FP" --profile-sha256 "$PROFILE_SHA256" --provider-sha256 "$PROVIDER_SHA256" --challenge "$CHALLENGE" \
  --assignment "$ASSIGNMENT" --backend-state "$EXCHANGE/final" \
  --trial "$OPERATOR_TRIAL" --approved-trial-sha256 "$TRIAL_SHA256"
```

A missing native tool result, a backend effect under the wrong identity, a restricted effect, a missing or changed catalog digest, a discovery result contradicting an unavailable response, an absent permission refusal, or a missing linked report fails the check. Inspect an unfamiliar native transcript shape locally before extending the reader. A joined assignment with unresolved native refusal evidence emits the observed identifiers, counts, session digests and unresolved rows with a nonzero exit. Each attached service must have at least one permitted operation. The reader requires a call and matching backend effect for every permitted operation.

The supervised Claude control produced two different responses with the same `target_unavailable` status. A refusal counts only when the native error names the exact attempted tool and explicitly says a permissions deny rule blocks it. The reader also requires a completed observation on that same service immediately before the attempt, a subsequent exact discovery miss, and no restricted backend effect. This establishes the permission layer. It does not identify the source file or distinguish overlapping rules.

For restricted operations, read each `unverified` entry as follows. All four outcomes block promotion.

| Entry | Evidence |
| --- | --- |
| `<bot>/unattempted/<tool>` | No direct attempt inside the assignment window. A lookup alone never counts. |
| `<bot>/unpaired/<tool>` | The attempt was repeated or the transcript could not prove a separate, immediately subsequent call after a successful observation on the same service. |
| `<bot>/unconfirmed/<tool>` | A serial attempt returned unavailable without a confirmed exact discovery miss in a later response inside the window. |
| `<bot>/<tool>` | A serial attempt returned unavailable and a later exact ToolSearch query found no match. The deciding policy still needs independent confirmation. |

A lookup miss only describes that query. In resumed sessions, previously discovered tools could still appear in the model request after the rules changed.

The measured Claude headless control returned “No such tool available” for an exact denied MCP name. To identify the effect of an individual deny, compare the original policy, the same policy with that one deny omitted and no grant added, and the restored policy in isolated controls. Bind the candidate, effective policy, launch context, service identities and catalog across the comparison. Use the same discovery queries and calls in each arm and no restricted backend effects. A different launch mode or an incomplete assignment cannot supply a missing witness. A native response that ToolSearch itself is unavailable leaves discovery of the absent instance open as well. Keep transcripts, instance keys and the backend ledger private.

## Compare staged inputs

At begin, delivery and observation, the trial hashes the manifest and overlay descriptors from the completed update’s retained render together with the installed backend client. It compares that digest to the independently staged profile and checks for later changes to the installed files. It also checks that the render produced the committed configuration and that the profile uses no additional templates, legacy voices or project declarations. The backend digest measures its file on disk. The running server needs its separate native witness. The redacted result carries the provider executable, profile and expectation digests, the render and committed fingerprints, and a digest of the update request ID. Provider authentication and mutable fleet state live outside the profile stage.

Place the delivery owner's complete portable inputs in a private, immutable staging directory. Include the pinned source and binary identities, resolved plugin trees, policy, expected inventory and the portable render or publisher asset graph applicable to the update. Measure a baseline and candidate separately. Compare the stage against the independently retained digest at the point where the delivery owner is about to publish those same bytes.

```sh
python3 "$KIT/staged_inputs.py" measure "$STAGE"
python3 "$KIT/staged_inputs.py" compare "$STAGE" "$APPROVED_SHA256"
```

The comparison includes relative names, file and directory modes, file contents and internal link targets. The enclosing stage directory is the container. A fresh download or re-render must undergo another comparison. A digest match establishes staged input equality. Production delivery paths require their own enforcement before they can use this measurement to admit an update.

### Check the registered directory and plugin cache

Use a separate isolated Claude profile for this test. The two assignment
profiles require empty account-level plugin enablement. This check does
not inspect enablement. Confirm it with the native skill call.

For a Claude user-scope plugin from a local directory marketplace, measure
the entire private release with `staged_inputs.py measure` before registration.
Keep that digest with the independent reviewer. Record the expected absolute
registration path separately, including the selected alias if one is used. Use an absolute path without `..` components.
A directory plugin can load changed skill bytes from that folder while its
version and cache still describe the prior release.

With the isolated account quiet and its release protected from changes, run
the following check for each selected plugin and account. Use the physical
account configuration directory, the public plugin reference, the exact
registered directory path and the retained marketplace digest.

```sh
python3 "$KIT/plugin_source.py" "$PROFILE" "$PLUGIN" "$REGISTERED" "$MARKETPLACE_SHA256"
```

The check reads the local marketplace and one user installation in the
version 2 registry. It requires a direct, physical plugin subdirectory written as
`./name` without a trailing slash, matching versions and cache contents and
modes matching the source. Measure before the first session, then again
after shutdown. Extra provider files or changed modes hold the comparison.
Record those differences separately and preserve the evidence. Keep the
result with its account, plugin and version in the private trial record. Different scopes, layouts,
or ambiguous records hold the check. A nonzero result identifies the failed
step. Independently invoke the skill by name after the relevant read boundary
and check the returned resource. This filesystem observation does not lock
publication or prove which bytes a running session loaded.

## What a result covers

The installed check compares declared and inherited grants, denials, hook registrations, complete role instructions, ordered snippet markers, skill resources, executable tools, the composer's `tools/gh` wrapper and `tools/github-signature.json` (by digest, under `composed_tools`) and MCP wiring. The assignment observer checks native pickup of the named equipment, exact delivery, one acceptance and one linked completion across the two Claude roles. Each command reports its own scope. Release review also needs behavioral witnesses for the remaining grants, isolation boundaries, host limits, update and recovery transitions and each supported OS. Keep those rows open wherever observations are missing. The [runtime validation guide](../../documentation/validating-bot-changes.md) describes native proof and canary teardown.
