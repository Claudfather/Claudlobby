# Review a managed Git render

This check binds a local operator decision to the update that will publish the files. It covers an existing managed installation whose stable updater and installed application both support the check. Use an isolated installation for qualification. Older versions ignore the directory. Complete any required sealed conversion first. Enroll only after the update that installs both supporting components has completed and the installation has a working team. First-team addition cannot retain a proposal across a refusal. Complete that setup before enrollment.

This mechanism assumes a trusted installation account. Private file modes cannot distinguish processes that share its user ID. Keep these decisions on a host where bot processes cannot write operator files. The operator and an independent reviewer must first verify the native canary results, the portable input set and any allowed host-local substitutions. The updater checks their local decision against its own frozen inputs. It cannot infer a successful trial or reviewer identity from a digest.

## Enrollment and review

1. With no update pending, the operator creates a private directory at `state/canary-promotion` under the data root, mode `0700`. Keep it in place. Enrollment becomes permanent when the updater first records `promotion` in a prepared request. Check that field in `host update status --full` before relying on the hold. An enrolled computer with no team cannot add a first team through this flow. After enrollment, removing the directory leaves the next update waiting for approval. If an input changes and an untouched update closes, the updater keeps enrollment in `state/canary-promotion-required` before restoring the previous record. This file grants no approval. Existing installations without enrollment keep their usual flow.
2. Apply the exact Git revision through the normal managed update. Select the same host policy and environment each time you continue, including the same `CLAUDLOBBY_HOST_SYSTEM_YAML` setting. Inspect `host update status --full` for the pending request, the render held in `awaiting_review` and any preparation error. Use `config diff FINGERPRINT` with the held fingerprint to summarize the paths that would change. The updater must be in `prepare` with no dispatch. Approval cannot fix failed validation. A proposal that has never passed preflight cannot be declined through this mechanism. Correct the underlying fault and continue the original request. If the revision itself cannot render, use `host update apply FULL_COMMIT` with the repair. Before a review hold or consent, the updater can close the untouched request and require approval for the replacement.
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

The operator approves the render. The updater checks live consumers, then rechecks dependencies and environment switches just before consent. If comparison fails, retry with the same request. A changed switch requires a new render and decision. A stale mission or project edit requires a fresh preview. The updater freezes the consumer scope with the render and decision in the final preparation write. Removing or replacing the review file after that point cannot change or revoke that operation. Recovery uses the original consent. Check the exact retained decision in `host update status --full` and continue the operation through restoration.

To decline a held proposal before consent, replace the decision file with an object containing only `purpose` set to `decline-git-render-v1`, the exact `request_id`, `target` and `render`. Continue the request. The command reports refusal and retains the declined fingerprint in `declined_render`. Confirm that the request ended with no committed configuration or dispatch before preparing a replacement. A browser action that requires the last successful update may remain unavailable until the next update succeeds.

On an enrolled installation a mission edit also goes through review. If the mission inputs change during review, the updater can refuse the mission rather than prepare a different edit. Inspect its original request before another attempt.
