# Durable commitments

A commitment is a durable, editable contract attached to a profile-owned source
conversation, not a run or assistant reply. Its intended result, completion
criteria/evidence, next action/actor, scope, revisit rule/time and attention state
are stored in `commitments.sqlite3` under the profile home. Closed requires
nonempty evidence; closed/dropped clear the revisit time. Revisions fence edits
and every successful capture/edit/reminder records a history snapshot atomically.

`commitments.list`, `.capture`, `.update`, `.history` are profile-scoped RPCs.
Explicit action-shaped non-chat prompts capture before work starts (inline and
isolated compute). Automatic capture skips prompts starting with `Send` or
`Please send`: one-shot delivery is not automatically a durable outcome.
An intentional `commitments.capture` can still track delivery itself. Existing
rows are not silently archived or closed. Greetings are ignored; exact repeats and short continuation
prompts reuse a commitment. Capture is deliberately conservative, rule-based,
and editable, not an LLM inference pass or a promise to recognize all intents.
Nothing closes a commitment merely because an agent turn finishes.

The existing scheduler housekeeping and inbox reads sweep overdue revisit times.
A transaction records one durable inbox reminder per `(commitment_id, due)` and
moves it to Needs you. A second sweep cannot notify twice; a snooze sets a new
due time. Profile homes are isolated.

## Associate conversations and reconcile pull request evidence

Use the API-key-authenticated Portal `/v1/ws` connection. `gateway.capabilities`
advertises both operations only for that owner connection. Forum credentials,
including admins, do not confer owner authority.

1. Capture one Commitment normally. Call `commitments.associate` with its
   `commitment_id`, current `revision`, exact durable `source_session_id`,
   `project_key`, `outcome_key`, and optional `pull_requests` (GitHub PR URLs).
   Use the same Commitment and keys when attaching another private root. The
   owner makes the match explicitly; similar titles or prompt text never merge
   records. A second record claiming the same pair gets a conflict identifying the
   existing Commitment. The original source still owns Follow, reminders and
   progress; associated roots can display the contract without receiving those
   occurrences. At most 16 private roots and eight PRs can be attached.
2. Call `commitments.reconcile` with `commitment_id` and current `revision`.
   It reads each associated public GitHub PR and its check runs for the observed
   head SHA. It records a structured snapshot (`github_observations`, with the
   URL, head SHA, PR state and check summary; `github_observed_at` is when that
   snapshot last changed). Both source-to-PR provenance and all associated links
   remain separately available. Only read-only public GitHub REST requests are
   made; there is no background polling or PR mutation.
3. Use `commitments.list` or `commitments.history` to read the same ID, source
   links, `blocker`, and review action. Failed checks, closed-unmerged PRs,
   unknown checks and open PRs all require review. An all-merged snapshot with
   passing observed checks still asks the owner to review the completion criteria.
   Observations never write `completion_evidence` or close a Commitment. Check
   runs are not a full required-check, branch-protection, or deployment verdict.

The update and its history snapshot commit together. An unchanged refresh is a
no-op; a concurrent edit gets `4090` rather than being overwritten. GitHub read
failures return `5020` with no partial ledger update; the prior snapshot remains
historical evidence, not a fresh result. Adding a new PR invalidates the current
snapshot until reconciliation without deleting revision history. This first
slice supports add-only explicit associations and public GitHub pull requests.

## Explicit progress updates

An owner/operator can use `commitments.publish_progress` to publish a meaningful
Hank milestone. The method takes `commitment_id`, `source_session_id` (the exact
durable private native chat ID, not a live handle), `update_id` (a caller-generated
stable key), and `text` (nonblank, at most 4,000 characters). The connection selects
the profile; no profile override is accepted. An identical retry returns the
original `progress_update`; reusing the key with different text is rejected.

`commitments.list` exposes these occurrences in the separate `progress_updates`
array. Each contains the four input fields plus `created_at` (Unix seconds).
Consumers can feature-gate the producer on `gateway.capabilities` and match the
exact `source_session_id`, deduplicating by `(commitment_id, update_id)` within
that profile. The explicit publish RPC does not change status, revision, or
revisit time, write a transcript message, or queue push notifications.

## Follow this Commitment: durable consent

Portal's API-key-authenticated `/v1/ws` connection advertises
`commitments.follow.get`, `commitments.follow.opt_in`, and `commitments.follow.revoke`
in `gateway.capabilities`. The connection selects the authenticated profile; the
two IDs must identify the commitment and its exact durable private native source.
Neither a profile override nor a live session handle is accepted. Forum credentials
(including forum admins) and the ticketed `/api/ws` chat path cannot authorize these RPCs.

`get` returns `{follow: {commitment_id, source_session_id, enabled, revision,
updated_at}}`. An untouched commitment reads `false`, revision `0`, and `updated_at: null`.
The mutations take the same IDs plus `expected_revision` from `get`. A retry of the
latest transition returns the same decision and Unix timestamp. A superseded write
gets `4090`; refresh and require a fresh user decision rather than automatically
retrying a stale opt-in. Revocation leaves a durable revision even when it is the
first decision, so a delayed first opt-in cannot re-enable it.

Opening a thread, capturing a commitment, and sending a prompt do not opt in.
These RPCs do not directly invoke an agent, change existing reminders or
progress, or deliver notifications. An opt-in makes a matching due occurrence
eligible for the gateway's idle revisit worker.

## Guarded idle review

After a normal gateway reaches readiness, it checks for Hank revisit work once
per minute while idle. It checks one owned profile and at most one due candidate
per pass, with no catch-up burst or concurrent reviews. Foreground activity,
gateway drain/shutdown, and emergency stop gate admission and publication. The
worker runs off the gateway and housekeeping loops; a stalled provider occupies
only that worker. Idle-exit gateways do not start it. The reminder sweep remains
independent and never invokes inference.

`gateway.hank_idle.execute_idle_commitment` is an internal worker entry point,
not a WebSocket method or a cron job. A candidate binds the owned profile, its
exact private durable source, the follow and Commitment revisions, and the due
time. Only a due, nonterminal, assistant-owned next action can be claimed. The
claim is consumed before inference and survives restart; the same revisit
occurrence is not attempted again, even after failure. The review receives the
Commitment snapshot, not the source transcript. Its only tool can publish a
single private progress occurrence; a review without meaningful evidence can
finish silently. The write rechecks source, consent, Commitment revision, and
live publication authority. No message is inserted into chat history and no
Commitment is edited. The scheduled worker may queue a private push for the
new occurrence in the owned launch profile.

### Scheduled review Activity

On the owner-authenticated `/v1/ws`, check `gateway.capabilities` for
`commitments.idle_attempts`, then call `commitments.list` with the exact durable
private root `source_session_id`. This read-only snapshot filters all ledger
arrays by origin and adds `idle_attempts` (newest first, at most 100). Linked
secondary roots do not inherit Activity. A call without a source keeps the
legacy profile-wide payload and omits `idle_attempts`.

Example `idle_attempts` row (timestamps are Unix seconds):

```json
{"id":"idle-0123456789abcdef0123456789abcdef","commitment_id":"example-id","source_session_id":"private-root-a","due":1700000000,"started_at":1700000001,"finished_at":1700000003,"state":"progress_published","progress_update_id":"idle-0123456789abcdef0123456789abcdef"}
```

The scheduled runner records `dispatched` at its guarded dispatch boundary,
after reservation and agent setup. This proves admission to dispatch, not that
a provider received or completed a request. If the process dies before recording
an outcome, the row replays as `dispatched` with `finished_at: null`: completion
is unknown, not necessarily still running. That due occurrence is not retried.
Terminal states are `progress_published`, `finished_without_progress`,
`authorization_lost` (the original review binding is no longer valid), and
`failed` (the run did not complete successfully). The progress link is non-null
only when the exact progress occurrence has committed, even if the runner's
terminal outcome was not recorded. Legacy reservations, reminders, and explicit
operator progress are not backfilled as dispatches. These records contain no
review prompt, transcript, tool arguments, or provider output.

## Private push

New Needs Attention reminders and new scheduled Hank progress may queue an
alert for the followed Commitment. A normal gateway sends from its owned launch
profile to scoped Portal device registrations only, never the legacy broadcast
registry. Payloads have generic lock-screen copy and carry only the registered
gateway scope and exact private root needed for routing.

Portal owners can call `commitments.push.get_mute` and `commitments.push.set_mute`
with the Commitment and durable source IDs (`set_mute` also takes `muted: bool`).
Mute is separate from Follow; it does not stop review or hide in-thread
occurrences. Muting or revoking Follow invalidates pending alerts even if the
owner later unmutes or follows again. A request already in flight cannot be
recalled.

The alert queue is bounded and expires after five minutes. A new ledger
occurrence and its queue row commit together; replay does not backfill old
occurrences. The sender consumes the row durably before I/O and makes at most
one attempt per still-current device binding. A crash, expired row, queue
overflow, or provider failure can lose an alert, but the in-thread occurrence
survives. This is not an exactly-once delivery guarantee.

## Qualification

Use the canonical runner with the `tests/tui_gateway/test_commitment*.py`
files, adjacent submit-time/session-target tests, and `tests/tui_gateway/contracts`.
Generated TypeScript and OpenRPC contracts are updated with `scripts/gen_gateway_contracts.py`.
`test_commitment_rpc.py` also publishes over the synthetic loopback WebSocket,
restarts the backend, and verifies that progress and due reminders replay separately.
`test_commitment_follow_rpc.py` covers owner consent, revocation, and restart
replay through the authenticated API adapter's Portal WebSocket in synthetic homes.
`test_commitment_reconcile_rpc.py` starts with an empty ledger and uses that
same authenticated adapter across process restarts; only the public GitHub HTTP
peer is replaced by a scripted loopback server. `test_commitment_delivery_rpc.py`
drives two real prompt admissions and tool dispatches with a test-only fixed
destination and an inert Telegram sender, then rechecks the ledger after restart.
`test_commitment_idle.py` drives real agent tool dispatch against a scripted loopback
inference endpoint, including concurrent/restarted workers and in-flight revocation.

The companion Portal script `scripts/verify-commitments-e2e.py` launches
`scripts/commitments_e2e_gateway.py` in a new synthetic home and ephemeral loopback
port. It runs the actual Swift GatewayClient against production WebSocket/RPC
handlers, stops/restarts the backend, and verifies reminder deduplication, correct
source transcript, production chat-model resume, revision/error gates, snooze,
evidence-close, drop, and first-prompt capture. No RPC transport is mocked.

## Explicit scope limits

- No email/Telegram delivery or secondary-profile APNs sender is included.
- No daily digest, natural-language revisit-rule executor, delegated-owner
  resolution, or automatic completion-evidence judgment is included.
- Scope is contract metadata, not a new authorization/approval system; existing
  tool approvals still apply. Source IDs must resolve in the active profile.
- First-prompt integration uses an unreachable synthetic model endpoint. It
  proves durable capture before model failure, not successful LLM execution.
- No deployment or live gateway/data migration is performed by this change.
