# Review a managed Git render

This check binds a local operator decision to the update that will publish the files. It covers an existing managed installation whose stable updater and installed application both support the check. Use an isolated installation for qualification. Older versions ignore the directory. Complete any required sealed conversion first. Enroll only after the update that installs both supporting components has completed and the installation has a working team. First-team addition cannot retain a proposal across a refusal. Complete that setup before enrollment.

This mechanism assumes a trusted installation account. Private file modes cannot distinguish processes that share its user ID. Keep these decisions on a host where bot processes cannot write operator files. The operator and an independent reviewer must first verify the native canary results, the portable input set and any allowed host-local substitutions. The updater checks their local decision against its own frozen inputs. It cannot infer a successful trial or reviewer identity from a digest.

## Publish settings on the installed version

On the computer that owns the installation, run `claudlobby config apply` as the operator. It checks pending edits across that installation and leaves the software revision alone. It needs a compatible managed launcher and updater. Use the separate team and member commands for roster changes. An older `host update apply` can also change software.

The command shows the request, installed revision, affected members, changed settings and service order before stopping anything. If everything matches, it exits successfully without a restart. For a proposal, run `claudlobby config diff FINGERPRINT` using the displayed render fingerprint. Compare the protected `state/config.json` with `state/update-work/render/render.json` and its sibling `files/` under the data root. Check the actual rules even when the counts match. Keep these files private. Answer yes only after reviewing that exact proposal. No or Return declines it and leaves the edits in place. End of input leaves the choice open. On an enrolled installation you also need the independent decision described below.

The preview includes effective permission mode changes and any enrollment or removal of the restart notice job after restoration. A session must resume on its original account. If a member switches accounts or the account settings change, the command cannot verify that binding and policy. The command returns `account_review_required` and refuses approval. Decline that request, verify the account separately and restore the reviewed policy before trying again. If an output would change and its previous contents cannot be verified, `output_review_required` also blocks approval. Decline the request and verify the published copy before making a fresh proposal. A changed proposal that has already closed returns `stale` and asks for a new review.

For scripts, `claudlobby config apply --json` returns one version 1 result. A pipe or `--json` never answers the prompt. For `review_needed`, inspect the protected changes using `render` as the fingerprint. Use `request_id` for UUID and `review` for REVIEW in **one** of these commands.

```sh
claudlobby host update continue --expected-request UUID --approve REVIEW --json
claudlobby host update continue --expected-request UUID --decline REVIEW --json
```

Approval waits for completion or an actionable stop. Exit 0 means applied or unchanged, 6 means held, declined, refused or incomplete, 7 means a conflicting request or review, 2 means invalid usage and 130 means interrupted. Inspect `outcome` and `next`. If you lose the reply, use `claudlobby host update status --progress --expected-request UUID` with the original request. An earlier successful update can be current again. A closed proposal can appear as `refused` (exit 6) or `request_changed` (exit 7). In the latter case, look for the closure receipt in `stopped` before starting over. Ctrl-C while watching leaves the worker running. Wait for a running worker. If `next` is `continue` or status calls for continuation, run `claudlobby host update continue --expected-request UUID` with the original request. This also finishes interrupted cleanup. Only after a stale proposal closes should you start a fresh review with `claudlobby config apply`.

A scheduled job can finish during review without changing the approved command or enrollment. The updater checks the inputs again before stopping services. Once stops begin, later edits to fleet and project declarations, copied local library files, templates, voices and host job settings stay pending for the next review. Workers read the mission charter from its original path. A change there can hold restoration on the original request, even inside the local library. The selected account, launch settings and generated files must still pass their live checks.

A result of `health_issues` with `committed: true` means the settings were saved. Check the units in `outstanding`. If `next` is `repair`, fix the reported problem before continuing the original request. For a pending restart notice, `next` is `continue`. Neither case needs another settings publication.

## Enrollment and review

1. With no update pending, the operator creates a private directory at `state/canary-promotion` under the data root, mode `0700`. Keep it in place. Enrollment becomes permanent when the updater first records `promotion` in a prepared request. Check that field in `host update status --full` before relying on the hold. An enrolled computer with no team cannot add a first team through this flow. After enrollment, removing the directory leaves the next update waiting for approval. If an input changes and an untouched update closes, the updater keeps enrollment in `state/canary-promotion-required` before restoring the previous record. This file grants no approval. Existing installations without enrollment keep their usual flow.
2. Apply the exact Git revision through the normal managed update. Select the same host policy and environment each time you continue, including the same `CLAUDLOBBY_HOST_SYSTEM_YAML` setting. Inspect `host update status --full` for the pending request, the render held in `awaiting_review` and any preparation error. Use `config diff FINGERPRINT` with the held fingerprint to summarize the paths that would change. It also shows the bots whose CLAUDE.md grows, by how many characters, and [which parts grew](fleet-update-lifecycle.md#whose-claude-md-grows). The updater must be in `prepare` with no dispatch. Approval cannot fix failed validation. A proposal that has never passed preflight cannot be declined through this mechanism. Correct the underlying fault and continue the original request. If the revision itself cannot render, use `host update apply FULL_COMMIT` with the repair. Before a review hold or consent, the updater can close the untouched request and require approval for the replacement.
3. Review the exact retained render against the tested candidate. Read `state/update-work/render/render.json` and its sibling `files/` under the data root without modifying them. Check the full commit, dependency lock, inputs, selected policy at `effects.host_policy_path`, rendered content, modes and every host-local substitution. Keep these files private. If the candidate omits the policy path, decline that render and use a supporting version. Hold the request if any independent evidence is incomplete. Only after approval, the operator places a private regular file named `decision.json` in the directory, mode `0600`, using atomic replacement. The file must contain a single JSON object with exactly the following fields.

| Field | Reviewed value |
|---|---|
| `purpose` | `approve-git-render-v1` |
| `request_id` | Original update request |
| `before`, `target` | Full previous and proposed Git commits |
| `lock_sha256` | Target digest in `dependencies.target` |
| `render` | Exact host-local `candidate_render` fingerprint |
| `canary_inputs_sha256` | Digest of the independently tested portable inputs |
| `canary_evidence_sha256` | Digest of the independently retained evidence |

Use full lowercase SHA-256 values. Keep the private evidence outside the checkout. The updater reads these references from the operator's decision and records them with the configuration consent. Other publishers require their own evidence checks.

## Continuation and recovery

Continue the original request. The browser may show a preparation failure while review is pending. Read the full status on the host for the cause. A transient failure can retry the pending proposal. If the shell selected a different policy path, restore the original selection and continue. Decline the proposal before selecting a different policy or repairing the dependency cache. Declining leaves cached wheels in place. The operator must inspect and correct any invalid entries before retrying. If authored inputs, generated destinations or tracked runtime files such as Telegram access settings change, the freshness check refuses it and the next continuation renders again. A different render needs a fresh decision, even when its request and commit are unchanged.

The operator approves the render. After checking live consumers, the updater rechecks dependencies, environment switches, declarations and tracked files. It reads the decision again immediately before recording consent. To withdraw approval, replace it with the matching decline and confirm refusal in status. A file replacement racing that final read might be too late. If comparison fails, retry with the same request. A changed switch requires a new render and decision. A stale mission or project edit requires a fresh preview. The updater freezes the consumer scope with the render and decision in the final preparation write. For requests without `update_intent`, removing or replacing the review file after that point cannot change or revoke that operation. Interrupted work uses the original consent. If preparation explicitly refuses a changed file before dispatch and closes the request, keep the edit and start a new review. Check the exact retained decision in `host update status --full` and continue the operation through restoration.

To decline a held proposal before consent, replace the decision file with an object containing only `purpose` set to `decline-git-render-v1`, the exact `request_id`, `target` and `render`. Continue the request. The command reports refusal and retains the declined fingerprint in `declined_render`. Confirm that the request ended with no committed configuration or dispatch before preparing a replacement. A browser action that requires the last successful update may remain unavailable until the next update succeeds.

On an enrolled installation a mission edit also goes through review. If the mission inputs change during review, the updater can refuse the mission rather than prepare a different edit. Inspect its original request before another attempt.

## Approval for a separate software or settings change

An update with `update_intent` in its full record has a narrower contract. A software change uses the last verified publication, including inherited settings. A settings change uses the installed revision and requires explicit confirmation. The existing canary requirement still applies in both cases. Use `config apply` for the settings change.

For these requests only, compare the service order and effects with the reviewed plan. Include one more field in the approval object. Set `effects` to the exact `review_effects` digest from the held record. It binds the selection, source receipt, previous publication, render and ordered service effects, including parking. A decision for just the render cannot authorize this operation. A stale or withdrawn proposal needs fresh review. Keep the existing decision format for requests without `update_intent`.

For a request with `update_intent`, an exact decline observed before dispatch, on an untouched retry or after the idle wait closes the request. Removing the decision file alone does not withdraw recorded consent. Confirm the refusal in status. A decline racing the last check may arrive too late. Once stopping begins, continue the original request through restoration.
