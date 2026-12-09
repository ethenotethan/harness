# Durable commitments

A commitment is a durable, editable contract attached to a profile-owned source
conversation, not a run or assistant reply. Its intended result, completion
criteria/evidence, next action/actor, scope, revisit rule/time and attention state
are stored in `commitments.sqlite3` under the profile home. Closed requires
nonempty evidence; closed/dropped clear the revisit time. Revisions fence edits
and every successful capture/edit/reminder records a history snapshot atomically.

`commitments.list`, `.capture`, `.update`, `.history` are profile-scoped RPCs.
Explicit action-shaped non-chat prompts capture before work starts (inline and
isolated compute). Greetings are ignored; exact repeats and short continuation
prompts reuse a commitment. Capture is deliberately conservative, rule-based,
and editable, not an LLM inference pass or a promise to recognize all intents.
Nothing closes a commitment merely because an agent turn finishes.

The existing scheduler housekeeping and inbox reads sweep overdue revisit times.
A transaction records one durable inbox reminder per commitment revision, moves
it to Needs you, and clears the due time. A second sweep cannot notify twice;
a snooze creates a new due revision. Profile homes are isolated.

## Qualification

Use the canonical runner with the four `tests/tui_gateway/test_commitment*.py`
files, adjacent submit-time/session-target tests, and `tests/tui_gateway/contracts`.
The current focused run passed **34 tests across 8 files**. Generated TypeScript
and OpenRPC contracts are updated with `scripts/gen_gateway_contracts.py`.

The companion Portal script `scripts/verify-commitments-e2e.py` launches
`scripts/commitments_e2e_gateway.py` in a new synthetic home and ephemeral loopback
port. It runs the actual Swift GatewayClient against production WebSocket/RPC
handlers, stops/restarts the backend, and verifies reminder deduplication, correct
source transcript, production chat-model resume, revision/error gates, snooze,
evidence-close, drop, and first-prompt capture. No RPC transport is mocked.

## Explicit scope limits

- Reminders are durable inbox state, not APNs/email/Telegram push deliveries.
- No daily digest, natural-language revisit-rule executor, delegated-owner
  resolution, or automatic completion-evidence judgment is included.
- Scope is contract metadata, not a new authorization/approval system; existing
  tool approvals still apply. Source IDs must resolve in the active profile.
- First-prompt integration uses an unreachable synthetic model endpoint. It
  proves durable capture before model failure, not successful LLM execution.
- No deployment or live gateway/data migration is performed by this change.
