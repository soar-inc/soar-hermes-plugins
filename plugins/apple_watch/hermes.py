"""Send one Ask Dev turn to the VM's native Hermes API."""

import json
from pathlib import Path
import re
import shlex
import subprocess
import os
import sys
import urllib.error
import urllib.request
from uuid import UUID

PROFILE = Path.home() / ".hermes/profiles/long-horizon"
API_URL = "http://127.0.0.1:8642/p/long-horizon/v1/chat/completions"
INSTRUCTIONS = (
    "You are Dev in a private Apple Watch conversation. Answer aloud in one short sentence "
    "unless the user asks for more detail. Use FlowMind tools to verify FlowMind facts "
    "and report changes only after the tool confirms success."
)


def read_api_key():
    setting = re.compile(r"^\s*(?:export\s+)?API_SERVER_KEY\s*=\s*(.*)$")
    for line in reversed((PROFILE / ".env").read_text(encoding="utf-8").splitlines()):
        match = setting.match(line)
        if match:
            values = shlex.split(match[1], comments=True)
            if len(values) == 1 and values[0]:
                return values[0]
            break
    raise ValueError("Long-horizon API key is missing.")


def classify_follow_up(question, previous_exchange):
    env = {**os.environ, "HERMES_HOME": str(PROFILE)}
    hermes = Path.home() / ".local/bin/hermes"
    command = json.loads(subprocess.check_output(
        [hermes, "--print-runtime-command"], env=env, timeout=10,
    ))
    index = command.index("-c") + 1
    bootstrap, marker, _ = command[index].rpartition("; runpy.run_module(")
    if not marker:
        raise ValueError("Could not resolve the Hermes follow-up classifier.")
    command[index] = bootstrap + """
import json, sys
from plugins.google_meet.follow_ups import FollowUp, _is_follow_up
question, previous_question, previous_reply = json.load(sys.stdin)
candidate = FollowUp("watch user", question, previous_question, previous_reply, 0, 0)
print("ASK_DEV_FOLLOW_UP " + ("yes" if _is_follow_up(candidate) else "no"))
"""
    result = subprocess.run(
        command, input=json.dumps([question, *previous_exchange]), text=True, env=env,
        capture_output=True, timeout=25, check=True,
    )
    return {"accepted": "ASK_DEV_FOLLOW_UP yes" in result.stdout.splitlines()}


def answer(payload):
    if previous_exchange := payload.get("previous_exchange"):
        return classify_follow_up(payload["question"], previous_exchange)
    session = "ask-dev-watch-" + UUID(payload["session"]).hex
    body = {"messages": [
        {"role": "system", "content": INSTRUCTIONS},
        {"role": "user", "content": payload["question"]},
    ]}
    request = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + read_api_key(),
            "Content-Type": "application/json",
            "X-Hermes-Session-Id": session,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=55) as response:
            if response.headers.get("X-Hermes-Session-Id") != session:
                return {"error": "Hermes did not confirm the Watch session."}
            data = json.load(response)
    except urllib.error.HTTPError as error:
        return {"error": f"Long-horizon returned HTTP {error.code}."}
    except (TimeoutError, urllib.error.URLError):
        return {"error": "Could not reach the private long-horizon API."}
    reply = " ".join(str(data["choices"][0]["message"]["content"] or "").split())
    if not reply:
        return {"error": "Dev returned an empty reply."}
    return {"reply": reply}


def main():
    try:
        result = answer(json.load(sys.stdin))
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError) as error:
        result = {"error": f"Hermes request could not be completed ({type(error).__name__})."}
    print("ASK_DEV_RESULT " + json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
