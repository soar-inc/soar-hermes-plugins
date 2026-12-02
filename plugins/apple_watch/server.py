"""Loopback voice endpoint for the long-horizon Hermes plugin."""

from collections import OrderedDict
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
from threading import Lock
from uuid import UUID

from .exchange import VoiceExchange
from .hermes import PROFILE, answer

PORT = 18642
MAX_SESSIONS = 32


def answer_turn(question, session, *, previous_exchange=None):
    try:
        return answer({"question": question, "session": str(session), "previous_exchange": previous_exchange})
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
        return {"error": "Could not complete the long-horizon voice request."}


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, payload):
        data = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/health":
            self.respond(200, {"service": "hermes-apple-watch", "profile": "long-horizon"})
        else:
            self.respond(404, {"error": "Not found."})

    def do_POST(self):
        if self.path not in ("/voice", "/voice/reply"):
            self.respond(404, {"error": "Not found."})
            return
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), self.server.authorization):
            self.respond(401, {"error": "The Watch plugin token was rejected."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 4096 or self.headers.get_content_type() != "application/json":
                raise ValueError
            session = UUID(self.headers.get("X-Ask-Dev-Voice-Session", ""))
            payload = json.loads(self.rfile.read(length))
            if self.path == "/voice":
                transcript = payload["transcript"].strip()
                if not 0 < len(transcript) <= 500:
                    raise ValueError
            else:
                turn = UUID(payload["turn"])
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            self.respond(400, {"error": "Invalid voice request."})
            return

        with self.server.lock:
            if self.path == "/voice":
                if session not in self.server.sessions:
                    self.server.sessions[session] = VoiceExchange(session, answer_turn)
                    if len(self.server.sessions) > MAX_SESSIONS:
                        self.server.sessions.popitem(last=False)
                self.server.sessions.move_to_end(session)
                output = self.server.sessions[session].accept(transcript)
            else:
                exchange = self.server.sessions.get(session)
                output = exchange.reply(turn) if exchange else None
        if output is None:
            self.respond(409, {"error": "That voice request expired. Say Hey Dev to try again."})
        else:
            self.respond(502 if "error" in output else 200, output)


def setup(parser):
    parser.add_argument("action", choices=["serve"])
    parser.add_argument("--token-file", type=Path, required=True)


def serve(args):
    from hermes_constants import get_hermes_home

    if get_hermes_home().resolve() != PROFILE.resolve():
        raise SystemExit("The Apple Watch plugin runs only in long-horizon.")
    if args.token_file.stat().st_mode & 0o077:
        raise SystemExit("The Watch plugin token file must be private.")
    token = args.token_file.read_text().strip()
    if len(token) < 32:
        raise SystemExit("The Watch plugin token is too short.")
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
        server.authorization = ("Bearer " + token).encode()
        server.sessions = OrderedDict()
        server.lock = Lock()
        print(f"Apple Watch plugin ready on 127.0.0.1:{PORT}", flush=True)
        server.serve_forever()
