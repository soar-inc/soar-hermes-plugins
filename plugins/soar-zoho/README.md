# soar-zoho

Zoho sign-in for the team Hermes at **https://flowmind.soar.inc** (Twingate; was `hermes.soar.inc` until 29 Nov 2026). Installed on `chris-hermes` at `~/.hermes/plugins/soar-zoho/` and enabled in `~/.hermes/config.yaml` (`plugins.enabled`).

## Who gets in

`allowed.json`, re-read on every check:

- `domains`: `soar.inc`, `soar.sa`.
- `everyone_in_domains: true`: any verified address in those domains signs in. With `false`, only the local parts in `people` do.
- `people`: email local part → profile id, for profiles whose id isn't the local part (`ahmed.adly` → `ahmed`).
- `auto_profiles: true`: each person gets a profile of their own (below).

## Profiles, created automatically

At sign-in (and on the next request of anyone already signed in), `provision.py` makes sure the person has a profile:

- **Id:** the `people` entry, else the email's local part made a valid id (`sam@soar.sa` → `sam`, `first.last` → `first-last`). The soar.inc and soar.sa aliases of one person share a profile. A name Hermes reserves or uses as a command gets `-soar` appended.
- **Contents:** `template/config.yaml` and `template/SOUL.md` (the same set-up as the hand-made team profiles), the `.env` from `template/env` (on the VM only, it holds the LiteLLM key; `template/env.example` here has the secrets blanked) plus `GH_CONFIG_DIR` pointing at an empty per-profile `gh/` and the person's git name and email. Display name: the name on their Zoho account. Bundled skills are seeded.
- It runs in a background thread so sign-in isn't held up; the profile shows in the switcher a few seconds later. An existing profile is never touched. A failed creation is logged (`soar-zoho: creating profile … failed` in `~/.hermes/logs/gateway.log`) and not retried until the gateway restarts.

**Profiles are not private.** Hermes has no per-person access control: anyone signed in can open every profile, and all profiles run as the same `hermes` OS user. The own profile keeps people from working in someone else's by accident; it is not a security boundary.

## Deploy

Copy the directory to `~/.hermes/plugins/soar-zoho/` on `chris-hermes` (keep the VM's `template/env`), then `sudo systemctl restart hermes-team.service hermes-team-gateway.service`. Settings in `~/.hermes/.env`: `SOAR_ZOHO_CLIENT_ID`, `SOAR_ZOHO_CLIENT_SECRET`, optional `SOAR_ZOHO_ISSUER` (default `https://accounts.zoho.sa`). The Zoho client's redirect must be `https://flowmind.soar.inc/auth/callback`.
