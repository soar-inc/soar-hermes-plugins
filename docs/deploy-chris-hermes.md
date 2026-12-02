# Deploy on chris-hermes

Use the existing SSH/IAP access path for `chris-hermes`. Run the VM commands as the `hermes` account. The existing Hermes launcher, `long-horizon` profile and gateway should be available.

## 1. Install the code

Clone this repository into an approved workspace on the VM. From that repository:

```bash
integration_dir="$PWD"
hermes_repo="$HOME/.hermes/hermes-agent"
profile_dir="$HOME/.hermes/profiles/long-horizon"
watcher_dir="$profile_dir/calendar-watcher"
hermes_cli="$HOME/.local/bin/hermes"

test "$(git -C "$hermes_repo" rev-parse HEAD)" = 2bd378ed1b8d6bf2192cb26e0a55ff3091e6bd19
```

Continue once the check succeeds. Before an update, pause the watcher and stop any running test bot. Compare the plugin directories against the deployed copies and review any local changes:

```bash
for plugin in google_meet soar_meet; do
  if [ -d "$hermes_repo/plugins/$plugin" ]; then
    diff -qr --exclude=__pycache__ \
      "$hermes_repo/plugins/$plugin" "$integration_dir/plugins/$plugin"
  fi
done
```

Back up the existing plugin directories, shared wake-chat module, and watcher files. Then install the two plugin directories, the shared module, and the calendar files:

```bash
for plugin in google_meet soar_meet; do
  cp -R "$integration_dir/plugins/$plugin" "$hermes_repo/plugins/"
done
install -m 644 "$integration_dir/plugins/meeting_wake_chat.py" "$hermes_repo/plugins/meeting_wake_chat.py"

install -d -m 700 "$profile_dir/calendar-watcher" "$profile_dir/scripts"
install -m 600 "$integration_dir/calendar-watcher/calendar_watcher.py"   "$profile_dir/calendar-watcher/calendar_watcher.py"
install -m 700 "$integration_dir/calendar-watcher/calendar-join.sh"   "$profile_dir/scripts/calendar-join.sh"
```

The launcher uses the `long-horizon` profile and the existing PulseAudio socket `/run/hermes-meet-audio/native`.

## 2. Enable and configure the plugins

```bash
"$hermes_cli" -p long-horizon plugins enable google_meet
"$hermes_cli" -p long-horizon plugins enable soar_meet
"$hermes_cli" -p long-horizon meet install
export PULSE_SERVER=unix:/run/hermes-meet-audio/native
pactl info
command -v paplay
"$hermes_cli" -p long-horizon meet join --help
"$hermes_cli" -p long-horizon soar-meet join --help
```

On this VM the PulseAudio socket is provided by `hermes-meet-audio.service`. An administrator can check it with `systemctl status hermes-meet-audio.service`. Use the VM's configured package management if Chromium prerequisites or PulseAudio tools are missing.

Configure the Realtime credential as `HERMES_MEET_REALTIME_KEY` in the profile's private `.env` through the approved secret process. The plugin can also use `OPENAI_API_KEY`. For event chats, the profile needs a working model provider, the default Compressor context engine, and an enabled MCP server named `flowmind` with the approved endpoint. The shared wake-chat code accepts an explicit read-only selection of `list_projects`, `list_tickets`, `count_tickets`, and `get_ticket`, or `include: ["*"]` for all native FlowMind tools. Disable MCP resources and prompts in either configuration. Merge these settings into the existing profile configuration.

## 3. Authorize the three accounts or sessions

Existing working credentials can be reused. The following commands run as `hermes` when a session needs to be enrolled.

**Google Calendar.** Enable the Google Calendar API in the approved Cloud project and provision a Desktop app OAuth client. Place the client JSON on the VM in a private location. Use the calendar owner’s account and a loopback SSH tunnel to forward local port `8768` to `127.0.0.1:8768` on the VM. Add `-L 127.0.0.1:8768:127.0.0.1:8768` to the SSH/IAP connection from your workstation. Keep the tunnel open during authorization.

```bash
python3 -m venv "$watcher_dir/oauth-venv"
"$watcher_dir/oauth-venv/bin/python" -m pip install google-auth-oauthlib
"$watcher_dir/oauth-venv/bin/python" "$watcher_dir/calendar_watcher.py"   --authorize /path/to/private/oauth-client.json   --credentials "$watcher_dir/calendar-credentials.json"   --ssh-oauth-port 8768
```

Open the authorization URL on your workstation and select the account whose primary calendar the bot will watch. The output contains a refresh credential and is created with private permissions. To replace an existing authorization, use a new output filename, verify it with `--preview`, then move it into place.

**Google Meet and Soar Meet.** Run these in a graphical terminal on the VM, or use the VM's existing VNC session through SSH/IAP. Complete each sign-in in its own Chromium window, then press Enter in the corresponding terminal.

```bash
"$hermes_cli" -p long-horizon meet auth
"$hermes_cli" -p long-horizon soar-meet auth
```

Google Meet saves its browser state under `workspace/meetings/auth.json`. Soar Meet saves it under `workspace/soar-meet/auth.json`. The Soar account needs membership in the target conversation.

### Unattended Soar Meet and FlowMind

Enable this only once the matching Soar ID registrations and the Comms and FlowMind browser exchanges are available. Configure the following in the bot profile via the approved secret process:

| Variable | Value |
| --- | --- |
| `SOAR_MEET_SOAR_ID_TOKEN_URL` | The approved Soar ID HTTPS token endpoint, ending in `/token`. |
| `SOAR_MEET_COMMS_CLIENT_ID`, `SOAR_MEET_COMMS_CLIENT_SECRET` | Dev's confidential Comms client and its secret. Comms must map this credential to the existing participant account. |
| `SOAR_MEET_COMMS_WS_URL` | The approved Comms WebSocket URL, ending in `/ws`, without a query string. Used for direct invites. |
| `SOAR_MEET_FLOWMIND_CLIENT_ID`, `SOAR_MEET_FLOWMIND_CLIENT_SECRET` | Dev's separate confidential FlowMind client and its secret. FlowMind must map it to the approved presentation account. |

Each pair enables service authentication for its app. Leave the pair unset to use the existing browser sign-in. A service-auth failure is reported without falling back to a saved human session. Client secrets belong on the server and are excluded from Chromium's process environment.

Run the direct invite listener in the same bot profile using the existing supervised process setup:

```bash
"$hermes_cli" -p long-horizon soar-meet listen-invites
```

The listener opens its own Comms session and reconnects with a fresh WebSocket ticket. The meeting browser opens and renews its own Comms session independently. Before presenting FlowMind in a Soar meeting, the plugin opens a browser session in the same context as the shared tab and renews it while the tab is being shared. The Google Calendar watcher and Google Meet continue to use their existing sign-ins. For a legacy direct invite listener, enroll separately with `soar-meet invite-auth` before running `listen-invites`.

Verify with an empty test browser profile and no saved Soar Meet or invite state. Use **Add to call**, confirm the existing Dev Agent account joins, and ask Dev to share the FlowMind home dashboard. Keep the call and share open through token expiry to verify renewal. Then verify a scheduled Soar Meet join using the existing calendar watcher.

With service authentication enabled, the listener checks Comms for named invites after every WebSocket reconnect. Test by disconnecting the listener briefly, using **Add to call**, then reconnecting within 45 seconds while the same call is still running. The Comms backend must include the pending-invite endpoint. If the roster is briefly unavailable, Dev retries while the invite is still fresh.

For browser recovery, close Dev's Chrome window during a test call while another participant stays connected. Dev tries to reopen the original call up to twice and keeps the existing transcript. Use `soar-meet status` to see `rejoining`, `rejoinAttempts`, and the last successful `rejoinedAt`. It won't start a replacement call. Ask Dev to share again if it was presenting when Chrome closed. A deliberate leave or the scheduled end cancels recovery.

## 4. Verify the watcher before scheduling

```bash
/usr/bin/python3 "$watcher_dir/calendar_watcher.py"   --credentials "$watcher_dir/calendar-credentials.json" --preview
"$hermes_cli" -p long-horizon cron list
```

Preview reads the calendar without joining. Reuse **Long Horizon Calendar** if it is already present and points to `calendar-join.sh`. Resume it if you paused it for the update. If the profile has no watcher job, create one:

```bash
"$hermes_cli" -p long-horizon cron create 'every 1m'   --name 'Long Horizon Calendar' --script calendar-join.sh --no-agent --deliver local
```

## 5. Test the two providers

Use a test event on the watched calendar. Attach Google conferencing for a Google Meet test, or paste the full Soar conversation URL in **Location** for a Soar Meet test. Use a direct chat for a Soar outgoing-ring test, and start a channel call manually if the bot account has no Call control there. Enable transcription in Soar before testing a spoken wake question.

```bash
"$hermes_cli" -p long-horizon meet status
"$hermes_cli" -p long-horizon soar-meet status
```

Look for `inCall`, `realtimeReady` and `wakeEnabled`. Ask a read-only question such as “Hey Horizon, list my FlowMind projects.” Check that the reply is audible and that the Hermes chat in **Sessions** has the event's title and date. Job output is under `$profile_dir/cron/output/<job-id>/`. Use `meet stop` or `soar-meet stop` under the same profile to end a test bot run.

For a rollback, pause the watcher job and stop the bot, then restore the previous plugin and watcher code from the deployment backup or the previous reviewed release. Preserve the profile's credential and meeting-data directories.
