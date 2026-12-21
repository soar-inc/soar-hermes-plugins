# soar_ai_notify

Tells the Comms server when a Soar AI answer, or a `/bg` background task, has finished, so Comms can record it as unread and send a content-free push. It sends **ids only**: never the question, the answer or the chat's name. It is the Hermes part of the design "Soar AI answer push notifications" (option B, 21 Dec 2026). Change docs: [`docs/changes/2026-12-21-soar-ai-push-notify/`](../../docs/changes/2026-12-21-soar-ai-push-notify/), decision: [`docs/adr/0001-soar-ai-notify-plugin.md`](../../docs/adr/0001-soar-ai-notify-plugin.md).

**Off by default.** Nothing is sent unless `SOAR_AI_NOTIFY_ENABLED=1` and every setting below is present. No change to Hermes's own code: it is a plugin on Hermes's existing `post_llm_call` hook.

## What it does

1. **Hook (`post_llm_call`, on the turn thread).** Hermes fires it once per finished turn, after the answer row is written, and never for a stopped answer or a `/btw` side question (see the spec for the source lines). The hook reads only ids: the chat id (`session_id`), `turn_id`, and the final answer's row id and time from `conversation_history` (the same `_row_id` the apps get as `row_id`). It skips subagent turns, scheduled (`cron_`) runs, the Desktop's `preview_` helper, and any turn whose last row isn't a stored final answer. It puts one event on an in-memory queue and returns: no network, no file reads, and it never raises into Hermes.
2. **Worker (one background thread).** For each event:
   - asks the Hub whether the chat is private (Incognito). **Unless the Hub confirms it is not private, nothing is sent** (Hub down, unknown chat, no Hub credential, any odd answer);
   - finds the person: their soar-id user id, with their email as a fallback (below). With neither, nothing is sent;
   - gets a soar-id machine token (`client_credentials`, client `hermes-notify`, audience `soar-comms-soar-ai`), reused until shortly before it expires and never longer than 5 minutes;
   - posts to Comms `POST /v1/soar-ai/answers`:

     ```json
     { "event_id": "<session_id>:<turn_id>", "user_id": "<soar-id user id or null>", "user_email": "<fallback or null>",
       "session_id": "<Hermes chat id>", "message_id": "<answer row id>", "answer_at": "2026-12-21T10:33:20.5Z",
       "kind": "answer | background" }
     ```

     `kind` is `background` when the chat id starts with `bg_`.
3. **Comms' answer.** `2xx`: done. `401`/`403`: logged as an error, not retried (and no new token is minted for it). `429`, `5xx`, no answer, or no token yet: retried with backoff (5 s doubling to 5 min, with jitter; `Retry-After` honoured) with the **same `event_id`**, for up to 1 hour after the first try. Any other status: logged, not retried. The privacy check runs again before every retry.

Logs carry the event id and an HTTP status only, never text, email, user id or a token.

## Settings

Machine-wide, so in the Hermes root `.env` (`~/.hermes/.env`) or the gateway service's environment, never in a profile's `.env` and never in git. A secret can be given as the value or as `<NAME>_FILE`, a path to a file holding it (a Secret Manager value mounted on the VM).

| Env | Required | Default | What |
|---|---|---|---|
| `SOAR_AI_NOTIFY_ENABLED` | | off | The switch: `1`, `true`, `yes` or `on` |
| `SOAR_AI_NOTIFY_COMMS_URL` | yes | | Comms server base URL (https), e.g. the `soar-comms-staging` service first |
| `SOAR_AI_NOTIFY_SOAR_ID_ISSUER` | yes | | soar-id issuer (https); the token is minted at `<issuer>/token` |
| `SOAR_AI_NOTIFY_CLIENT_ID` | | `hermes-notify` | soar-id machine client |
| `SOAR_AI_NOTIFY_CLIENT_SECRET` or `..._FILE` | yes | | Its secret, from Secret Manager |
| `SOAR_AI_NOTIFY_AUDIENCE` | | `soar-comms-soar-ai` | Expected `aud` of the minted token (a token for another audience is never used) |
| `SOAR_AI_NOTIFY_HUB_URL` | | `http://127.0.0.1:8790` | The Hub (https, or http on loopback only) |
| `SOAR_AI_NOTIFY_HUB_TOKEN` or `..._FILE` | yes | | Credential for the Hub's privacy check (see open items) |
| `SOAR_AI_NOTIFY_HUB_CHECK_PATH` | | `/hub/visibility/check` | Path of the Hub's privacy check |

Every URL must be https, or http to `127.0.0.1`/`localhost`; anything else counts as not set. Switched on with a setting missing, the plugin logs one error naming the missing env names and sends nothing.

## Who the person is

Read off the turn's profile folder by the worker, in this order:

1. `<profile>/plugin-data/soar-ai-notify/person.json`: `{"user_id": "<soar-id user id>", "email": "<email>"}`.
2. Email only: `GIT_AUTHOR_EMAIL` in the profile's `.env`, which soar-zoho writes from the person's verified sign-in email when it creates the profile (only that line is read).

**Gap:** at the pinned Hermes nothing stores a soar-id user id. The team gateway signs people in with Zoho (soar-zoho in soar-hermes), whose `sub` is not a soar-id id. Until the sign-in stores it (writing `person.json` at sign-in is the proposal for the Hermes owner), Comms gets `user_id: null` and finds the person by email. `person.json` can also be written by hand (mode 600, owned by the `hermes` user).

## The Hub privacy check

The worker calls `GET <hub><check path>?profile=<profile>&session_id=<chat id>` with `Authorization: Bearer <SOAR_AI_NOTIFY_HUB_TOKEN>` and sends only when the answer is `200` with exactly that `profile` and `session_id` and `"private": false` (no `undecided`). A confirmed "not private" is reused for 30 s, a "private" for 10 minutes; a failed check is never cached.

**Gap:** the Hub records private chats (`session_visibility`, set by `PUT /hub/visibility` and the Google-read rule), but at present no Hub route answers a machine caller: `GET /hub/visibility?profile=` answers only the profile's owner or an admin with their own sign-in, and can't tell an unknown chat from a public one. Until the Hub owner adds the check route above (or one like it, with a service credential), **every check fails closed and nothing is sent**, even with the switch on.

## Install and enable (Hermes owner)

Nothing here is live on merge. Do not touch the VM without the owner's OK.

1. **First, check the VM can reach both Comms servers** (from chris-hermes, as `hermes`): `curl -sS -o /dev/null -w '%{http_code}\n' "<soar-comms-staging URL>/"`, then the same for the live Comms URL and for the soar-id issuer. Any HTTP status means it is reachable; a timeout or DNS error means fix the network first.
2. **Prerequisites:** the soar-id registration for `svc:hermes-notify` is applied and its secret is in Secret Manager for the VM's service account; the Comms endpoint `POST /v1/soar-ai/answers` is live on staging (COMS ticket); the Hub check route and its credential exist.
3. **Install** next to the other plugins, the same way as `google_meet`/`soar_meet` ([deploy doc](../../docs/deploy-chris-hermes.md)):

   ```bash
   cp -R "$integration_dir/plugins/soar_ai_notify" "$hermes_repo/plugins/"
   ```
4. **Configure** the env names above in `~/.hermes/.env` (secrets as `*_FILE` paths to the mounted Secret Manager values), pointing `SOAR_AI_NOTIFY_COMMS_URL` at **staging** first. Leave `SOAR_AI_NOTIFY_ENABLED` unset.
5. **Enable the plugin** per profile: `hermes -p <profile> plugins enable soar_ai_notify`. The log says `soar-ai-notify: loaded, switched off`.
6. **Switch on** for the staging test: `SOAR_AI_NOTIFY_ENABLED=1`, restart the gateway, ask Soar AI one question in a public chat, and check the gateway log shows exactly one `accepted by Comms` line for it and that a private chat logs `not sent`. Then point it at live Comms.

**Roll back:** unset `SOAR_AI_NOTIFY_ENABLED` (or set it to `0`) and restart the gateway; nothing is sent. To remove it: `hermes -p <profile> plugins disable soar_ai_notify`, then delete `plugins/soar_ai_notify`. Comms' own `COMMS_PUSH_SOAR_AI` switch and suspending `svc:hermes-notify` in soar-id are independent kill switches.

## Tests

Stdlib only, Hermes stubbed, with a fake Comms, soar-id and Hub:

```bash
python3 -m unittest discover -s plugins/soar_ai_notify/tests -t .
```

`tests/test_notify.py` (38 cases): one call per finished answer and per background task; none for a turn without a stored final answer, a side-question fork, a subagent, cron/preview, a private chat, a Hub that is down, doesn't know the chat, errors or answers oddly, no Hub credential, or the switch off (also its default); retries reuse the `event_id` until 200 and stop after an hour; 401/403 stop without a re-mint; other 4xx stop; a chat made private while a retry waits isn't sent; the payload carries ids only and names the person by user id (email fallback, from `person.json` or the profile `.env`); logs hold no text, email, user id or secret; the token is reused and renewed before 5 minutes, refused mints cool down, a wrong-audience token is never used; the hook never raises, never touches the network, the queue is bounded, and the real background thread delivers.

`tests/test_contract.py` (6 checks) reads Hermes's own source at the pinned commit to confirm what the plugin relies on (the hook's arguments and when it fires, `/btw` forks, `bg_` ids, the turn-agent binding, `_delegate_depth`, the profile-home helpers, `_row_id`). It is skipped unless `HERMES_AGENT_SRC` points at that source.
