# ADR 0001: Soar AI answer notifications from a Hermes plugin, with a machine token and a fail-closed privacy check

- Status: proposed (2026-12-21)
- Context: design "Soar AI answer push notifications", option B; change docs in `docs/changes/2026-12-21-soar-ai-push-notify/`

## Context

Comms will push "Soar AI replied" when Hermes tells it an answer is ready. Something in Hermes must notice the end of an answer and call Comms. Three rules bind the choice: Hermes's own code and the Hermes VM are not changed by us; Hermes signs in to Comms with a soar-id machine token, never a shared key; and a private (Incognito) chat must leave no trace in Comms.

## Decision

1. **A plugin on Hermes's existing `post_llm_call` hook** (`plugins/soar_ai_notify`), no change to Hermes core. At the pinned Hermes the hook fires once per finished turn after it is persisted, not for interrupted (stopped) turns and not for detached forks, which is how `/btw` runs; `/bg` tasks fire it with a `bg_` session id. `soar-served-model` (soar-hermes) is the precedent for reading the final answer's `_row_id` from `conversation_history` and checking the turn agent bound on the thread.
2. **Delivery off the answer path.** The hook only queues an event of ids. One background thread does the Hub check, the token and the HTTP call, and retries 429/5xx/no answer with backoff for up to an hour with the same `event_id`. 401/403 stop. Nothing in the plugin can raise into Hermes.
3. **A soar-id machine token** (`client_credentials`, client `hermes-notify`, subject `svc:hermes-notify`, audience `soar-comms-soar-ai`), following soar-id's integrator guide Step 7: minted at `<issuer>/token` with HTTP Basic, cached until shortly before expiry (at most 5 minutes), a cooldown after a refused mint, never re-minted because Comms answered 401. The secret comes from env or a Secret Manager file mount.
4. **Fail-closed privacy.** The worker asks the Hub (which is where private chats are recorded) for this chat, and sends only on an explicit `private: false` for exactly that profile and chat. Down, unknown chat, no credential or any other answer: nothing is sent. Re-checked before each retry.
5. **Person by soar-id user id, email as fallback**, read from the profile folder (`plugin-data/soar-ai-notify/person.json`, else the sign-in email soar-zoho wrote into the profile's `.env`).
6. **Its own switch**, `SOAR_AI_NOTIFY_ENABLED`, off by default; every URL must be https (http only on loopback).

## Consequences

- No Hermes patch to carry across updates; a Hermes update can still rename what the plugin reads. `tests/test_contract.py` checks those names in Hermes's source at the pinned commit.
- **Nothing is sent until two gaps are closed outside this repo:** the Hub has no route a machine caller can use to ask "is this chat private?" (its visibility reads need the owner's or an admin's sign-in and can't tell an unknown chat from a public one), and no profile stores a soar-id user id (sign-in is Zoho). The first blocks everything by design (fail closed); the second only means Comms finds people by email until it is fixed.
- The queue is in memory: a gateway restart drops events still waiting. Comms dedupes on `event_id`, so persisting and re-sending later would be safe; not done in this version.
- Each gateway process that loads the plugin has its own worker and its own token.

## Alternatives considered

- **Patch Hermes's turn finalizer** to call Comms: refused by the owner's rule, and every Hermes update would have to carry it.
- **Post synchronously from the hook:** simplest, but a slow Comms or soar-id would hold the turn thread (the hook runs before the turn result returns).
- **A shared static key between Hermes and Comms:** refused; Comms takes only soar-id machine tokens from services.
- **Fail open on privacy (send unless the Hub says private):** a Hub outage would leak that a private chat exists. The owner chose fail closed.
- **Decide privacy inside Hermes:** Hermes has no Incognito flag; private chats live only in the Hub.
