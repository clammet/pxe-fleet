"""Run the local PXE Fleet dashboard."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import yaml

from .config import Config, Conflict
from .demo import example
from .snapshot import Fleet, read_state

STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css"), "/art.svg": ("art.svg", "image/svg+xml")}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, mime="application/json"):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        return (host in (f"localhost:{port}", f"127.0.0.1:{port}")
                and self.headers.get("Origin", f"http://{host}") == f"http://{host}")

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self.allowed():
            self.reply(403, {"error": "Use the local dashboard address."})
        elif path in FILES:
            name, mime = FILES[path]
            self.reply(200, (STATIC / name).read_bytes(), mime)
        elif path == "/api/fleet":
            self.api()
        else:
            self.reply(404, {"error": "Unknown path."})

    def do_POST(self):
        if not self.allowed() or self.headers.get("X-PXE-Dashboard") != "1":
            self.reply(403, {"error": "Use the local dashboard to edit clients."})
            return
        if self.path != "/api/fleet" or self.headers.get_content_type() != "application/json":
            self.reply(400, {"error": "Invalid request."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError
        except ValueError:
            self.reply(400, {"error": "Invalid or oversized request."})
            return
        self.api(request)

    def api(self, request=None):
        try:
            result = self.server.fleet.snapshot(request)
        except Conflict as exc:
            self.reply(409, {"error": str(exc)})
        except OSError:
            self.reply(503, {"error": "Cannot access Fleet files. Check paths and permissions."})
        except (yaml.YAMLError, KeyError, TypeError, json.JSONDecodeError, AttributeError):
            self.reply(400, {"error": "Invalid Fleet file or client fields. Check your input."})
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        else:
            self.reply(200, result)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="Use simulated reports and in-memory configuration")
    source.add_argument("--config", type=Path, help="Fleet YAML or JSON configuration")
    parser.add_argument("--state", type=Path, help="Controller state.json for live monitoring")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if args.demo and args.state:
        parser.error("--demo cannot use controller files")
    if args.demo:
        fleet = Fleet(*example(time.time()))
    else:
        fleet = Fleet(Config(args.config), (lambda _: read_state(args.state)) if args.state else None)
    try:
        fleet.snapshot()
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, AttributeError):
        parser.error("Cannot read Fleet configuration or state. Check file paths, format and permissions.")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.fleet = fleet
        print(f"PXE Fleet dashboard at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
