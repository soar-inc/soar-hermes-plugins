# Spec: soar_ai_notify plugin

2026-12-21 · Intent: [intent.md](intent.md) · Decision: [ADR 0001](../../adr/0001-soar-ai-notify-plugin.md) · Plugin: [`plugins/soar_ai_notify`](../../../plugins/soar_ai_notify/README.md)

## What Hermes gives the plugin (checked in source)

Read from hermes-agent at the pinned commit `2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19` (the one this repo's README and soar-hermes `HERMES_VERSION` name). `tests/test_contract.py` re-checks each point against that source.

| Question | Answer at the pinned Hermes | Where |
|---|---|---|
| What does `post_llm_call` receive? | Keyword arguments `session_id` (`agent.session_id`), `task_id`, `turn_id`, `user_message`, `assistant_response`, `conversation_history` (`list(messages)`, the live dicts), `model`, `platform`, `side_question_token`. | `agent/turn_finalizer.py` `_apply_output_hooks` |
| What is `turn_id`? | The relay's pending turn id when there is one, else `"<session_id>:<task_id>:<8 hex>"`. So `event_id` = `<session_id>:<turn_id>` repeats the session id; it is unique per turn, which is all Comms needs. | `agent/turn_context.py` |
| Is the answer row id passed? | Not as an argument. The final assistant message in `conversation_history` carries `_row_id` (the `messages` row id, stamped on the live dict at insert) and `timestamp` (epoch seconds). The turn is persisted (`_persist_step`) before the output hooks run. `_row_id` is the id the apps get as `persisted_turn.final_assistant_row_id` and as history `row_id` (soar-served-model, same reading). | `hermes_state_messages.py`, `agent/turn_finalizer.py` `finalize_turn` |
| Does a stopped answer fire it? | No. `_apply_output_hooks` runs only `if final_response and not interrupted`. | `agent/turn_finalizer.py` `finalize_turn` |
| Does a failed turn fire it? | Yes when it has text (for example an explanation of an abnormal exit). The plugin needs the last message to be a stored assistant answer without tool calls; otherwise it sends nothing. | same |
| Do `/btw` side questions fire it? | No. `/btw` (CLI, gateway, TUI/Desktop) calls `answer_side_question`: a cache-parity fork with `_persist_disabled = True`, for which `_apply_output_hooks` skips the hook, or a one-shot aux call that runs no agent turn. The plugin also refuses a turn agent with `_persist_disabled`. | `agent/side_question.py`, `agent/background_review.py` `build_cache_parity_fork` |
| Background tasks? | `/bg` runs a new `AIAgent` with `session_id=task_id`, minted `bg_<HHMMSS>_<6 hex>` (CLI, gateway) or `bg_<6 hex>` (TUI/Desktop). It fires the hook like any turn. | `gateway/run_background.py`, `hermes_state_ids.py` |
| Subagents? | A delegated subagent runs its own turns and fires the hook with its own session id; its agent has `_delegate_depth > 0`. Skipped. | `tools/delegate_tool.py` |
| Which agent is this turn's? | `agent.subagent_lifecycle.get_active_subagent_parent()`, bound by `turn_facade` around `run_conversation`. The plugin acts only when that agent's `session_id` equals the hook's. | `agent/turn_facade.py` |
| Which profile? | `hermes_constants.get_hermes_home()` (a per-turn context override on a gateway serving several profiles, so read on the turn thread), and `profile_name_for_home()` for its id. | `hermes_constants.py` |
| Is the hook awaited? | Yes, synchronously on the turn thread, before the turn result returns; bounded by `plugins.hook_callback_timeout` (30 s). Hence the background worker. | `hermes_cli/plugins.py` `invoke_hook` |

## Behaviour

### Hook (turn thread)

Returns at once, never raises, never reads `user_message` or `assistant_response`, does no network or file I/O.

1. Switch off (`SOAR_AI_NOTIFY_ENABLED` not `1/true/yes/on`): return.
2. Build an event, or return when any of these holds:
   - `session_id` or `turn_id` missing or not a plain id;
   - `session_id` starts with `cron_` or `preview_`, or `platform` is `cron` (internal work no person is waiting on);
   - no turn agent bound, or its `session_id` differs, or `_delegate_depth > 0`, or `_persist_disabled`;
   - the last non-system message is not an assistant message without tool calls and with an integer `_row_id`.
3. Event: `event_id` = `<session_id>:<turn_id>`, `session_id`, `message_id` = `str(_row_id)`, `answer_at` = the message's `timestamp` as ISO 8601 UTC (`Z`; now if missing), `kind` = `background` if `session_id` starts with `bg_` else `answer`, plus the profile id and home for the worker.
4. Put it on the queue (at most 1000; a full queue drops the event with a warning).

### Worker (one daemon thread per process, started on first event)

Per event, on each try:

1. Settings incomplete: log one error naming the missing env names; drop.
2. Privacy: `GET <hub><path>?profile=&session_id=` with `Authorization: Bearer <hub credential>`. Send only if `200` and the JSON is an object with the same `profile` and `session_id`, `private` exactly `false`, and no truthy `undecided`. Else drop (logged with the event id). Confirmed "not private" is cached 30 s, "private" 10 min, failures never.
3. Person (first try only): `person.json` `user_id` and `email`, else `GIT_AUTHOR_EMAIL` from the profile `.env`. Neither: drop.
4. Token: from the cache, or minted (below). None available: retry later.
5. `POST <comms>/v1/soar-ai/answers`, JSON body exactly the seven fields of the contract (`user_id`, `user_email` may be `null`), `Authorization: Bearer <token>`, 10 s timeout, redirects not followed.
6. Result: `2xx` done · `401`/`403` error log, done · `429`/`5xx`/no answer → retry · other → warning, done.

Retry delay: 5 s × 2^tries, capped at 5 min, ×0.8–1.2 jitter; for 429 at least `Retry-After` (capped at 5 min). A retry that would start more than 1 hour after the first try is dropped with a warning. The `event_id` never changes.

### Machine token

`POST <issuer>/token`, `Content-Type: application/x-www-form-urlencoded`, `Authorization: Basic base64(urlencode(client_id):urlencode(secret))`, body `grant_type=client_credentials`. Accept a `200` with `access_token` and positive `expires_in`, and whose (unverified) `aud` is the configured audience; log `aud`, `soar_role` and `expires_in`, never the token. Reuse until `min(expires_in, 300) - max(30, 20%)` seconds after minting. After a refused mint (4xx, or `server_error`): no new mint for 300 s; after 429: `Retry-After` (1–300 s); after no answer or another 5xx: 30 s.

### Security and privacy

- No question, answer or chat name in any request or log. Logs name the event id and an HTTP status.
- Secrets only from env or a file named by `*_FILE`; `Settings.__repr__` hides them.
- Every outbound URL https, or http only to loopback; the client refuses redirects, so a bearer never follows one.
- Private chats: never sent; anything short of an explicit "not private" from the Hub sends nothing.

## Edge cases

| Case | Behaviour |
|---|---|
| Stopped answer | Hermes doesn't fire the hook: nothing |
| `/btw` side question | Hermes doesn't fire the hook (detached fork / one-shot); the plugin also refuses `_persist_disabled`: nothing |
| `/bg` task finishes | One call, `kind: background`, if the Hub confirms its `bg_` chat is not private |
| Subagent, cron run, preview helper | Nothing |
| Several answers in one chat | One call each (distinct `turn_id`) |
| Comms down or slow | Retries for up to 1 hour, same `event_id` (Comms dedupes) |
| Comms answers 401/403 | Error log, no retry, no re-mint |
| soar-id refuses the mint | 300 s cooldown; the event waits and retries inside its hour |
| Hub down, chat unknown to the Hub, no Hub credential | Nothing (fail closed) |
| Chat made private while a retry waits | The next try's check fails: nothing more is sent |
| No soar-id user id stored | `user_id: null`, Comms uses `user_email` |
| No user id and no email | Nothing |
| Gateway restarts with events waiting | They are lost (in-memory queue) |
| Switch off | Nothing; the hook returns at once |

## Open items (outside this repo)

1. **Hub check route** (Hub owner, soar-hermes `services/hub`): a route a machine caller can use to ask whether one chat is private, answering `{profile, session_id, private: bool}` and `404` for a chat it doesn't know, with a service credential (for example a Hub-minted token scoped to that read). Proposed: `GET /hub/visibility/check?profile=&session_id=`. It should resolve the chat's lineage as the Hub already does for Google-read chats, and decide how a `bg_` task started from a private chat is treated (today the Hub doesn't know `bg_` sessions, so they fail closed). **Until it exists nothing is sent.**
2. **soar-id user id at sign-in** (Hermes owner): the gateway signs people in with Zoho; nothing stores a soar-id user id. Proposal: the sign-in plugin (soar-zoho) writes `<profile>/plugin-data/soar-ai-notify/person.json` with the soar-id user id (from soar-id's directory by email, or once sign-in moves to soar-id) and email. Until then Comms finds people by email.
3. **soar-id registration** for `svc:hermes-notify` on audience `soar-comms-soar-ai` (separate PR) and its secret in Secret Manager for the VM's service account.
4. **Comms endpoint** `POST /v1/soar-ai/answers` (COMS ticket), staging first on `soar-comms-staging`.
5. **Owner decisions this spec assumed:** cron runs and the preview helper don't notify; failed turns with a stored final answer do.
