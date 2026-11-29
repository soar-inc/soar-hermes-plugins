# Soar Hermes Meet plugins

This repository packages the Hermes-based meeting bot deployed on `chris-hermes` under the `long-horizon` profile. It includes the full Google Meet and Soar Meet plugin source from the VM and one calendar watcher for both providers.

| Path | Contents |
| --- | --- |
| [plugins/soar_meet](plugins/soar_meet) | Soar Meet browser participant, sign-in, transcripts and voice lifecycle |
| [plugins/google_meet](plugins/google_meet) | The deployed Google Meet plugin, including Realtime GA, captions, wake chat and helpers shared with Soar Meet |
| [desktop-plugins/soar-intro-logo](desktop-plugins/soar-intro-logo) | Hermes desktop/web UI plugin: Soar logo instead of "HERMES AGENT" on the empty chat screen |
| [calendar-watcher](calendar-watcher) | Google Calendar watcher and the Hermes cron launcher |
| [docs/deploy-chris-hermes.md](docs/deploy-chris-hermes.md) | Installation, credentials, scheduler and verification for the existing VM |

Both plugins run on [Hermes Agent commit `2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19`](https://github.com/NousResearch/hermes-agent/commit/2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19) (v0.23.0). Install the two plugin directories together. The upstream Hermes license is included in [LICENSE.hermes-agent](LICENSE.hermes-agent).

## How the calendar flow works

- The cron job checks one authorized Google Calendar. It recognizes standard Google Meet conferencing and Soar Meet chat links in event **Location**. A Soar link in Location takes priority if both links are present.
- The watcher uses the event ID and start time to avoid duplicate joins. The event ID also identifies its Hermes chat. Rescheduling keeps the chat and updates its title. If the chat was deleted, a fresh one is created at the next eligible join.
- With captions available, the bot can answer spoken wake questions in the call using read-only FlowMind tools. Soar recognizes **Hey Dev** and **Hey Horizon**. Google Meet wake phrases are configured in the Hermes profile.
- Both bots use the scheduled end time or duration and can leave after being alone for 15 seconds once another participant has joined. A scheduled Soar call that the bot starts has a ten-minute wait for the first participant.

Browser sign-in sessions, OAuth credential files, profile secrets, databases, and meeting artifacts belong outside this repository.

## Soar intro logo (desktop app and web UI)

`desktop-plugins/soar-intro-logo/plugin.js` replaces the "HERMES AGENT" lettering on an empty chat with the Soar mark and wordmark (artwork from `soar-inc/soar-fe-client` `src/shared/components/brand/`).

- **Web UI on chris-hermes:** copy the folder to `/home/hermes/.hermes/desktop-plugins/soar-intro-logo/`. It loads for everyone on the shared gateway.
- **Desktop app:** the app loads plugins from its own machine, even when connected to the remote gateway. Open Capabilities → Plugins → **Install from Git**, paste `https://github.com/soar-inc/soar-hermes-plugins/tree/main/desktop-plugins/soar-intro-logo`, keep the Desktop target checked and install. To undo it, turn it off or remove it in the same list.
