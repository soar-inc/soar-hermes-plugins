# Plan: soar_ai_notify plugin

2026-12-21 · [intent](intent.md) · [spec](spec.md) · [ADR 0001](../../adr/0001-soar-ai-notify-plugin.md)

## Steps

| # | Step | Status |
|---|---|---|
| 1 | Confirm from Hermes source at the pinned commit what `post_llm_call` receives and when it fires (stopped answers, `/btw`, `bg_`, subagents, row id) | done: spec table, `tests/test_contract.py` |
| 2 | Find how the Hub records private chats and whether a plugin can ask it | done: `session_visibility`; no machine-callable route (open item 1) |
| 3 | Find where a profile's person is known | done: email only (Zoho sign-in via soar-zoho); no soar-id user id (open item 2) |
| 4 | `config.py`: env names, switch off by default, https/loopback URLs, `*_FILE` secrets | done |
| 5 | `soar_id.py`: client_credentials token provider (cache, ≤5 min, cooldowns, audience check) | done |
| 6 | `hub.py`: fail-closed privacy check with a short cache | done |
| 7 | `person.py`: user id from `person.json`, email fallback | done |
| 8 | `delivery.py`: background worker, retries with the same `event_id` up to 1 hour, 401/403 stop | done |
| 9 | `__init__.py`: the hook (ids only, skips, never raises, no I/O) and `register` | done |
| 10 | Unit tests with a fake Comms, soar-id and Hub; contract tests against the pinned source | done: 38 + 6 passing |
| 11 | README (env names, install/enable, reachability check first), intent, ADR, spec, plan | done |
| 12 | PR, ready for review | this PR |

## After merge (not done here; needs the owners)

1. Hub owner: the check route and its credential (spec open item 1).
2. Hermes owner: store the soar-id user id at sign-in (open item 2).
3. soar-id registration applied, secret in Secret Manager (separate PR).
4. Comms endpoint live on `soar-comms-staging` (COMS ticket).
5. Hermes owner: confirm the VM reaches the Comms servers and soar-id; install, configure against staging, enable, switch on, test one public and one private chat; then live.

## Verification

```bash
python3 -m unittest discover -s plugins/soar_ai_notify/tests -t .
HERMES_AGENT_SRC=<hermes-agent at 2bd378ed1b> python3 -m unittest plugins.soar_ai_notify.tests.test_contract
```

## Rollback

Unset `SOAR_AI_NOTIFY_ENABLED` and restart the gateway (nothing is sent), or disable the plugin per profile. Independently: Comms `COMMS_PUSH_SOAR_AI` off, or suspend `svc:hermes-notify` / remove its soar-id grant.
