"""Run the local PXE Fleet dashboard."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import json
import logging
import os
from pathlib import Path
import re
from socketserver import ThreadingMixIn, UnixStreamServer
import time
from urllib.parse import urlsplit

import yaml

from .config import Config, Conflict
from .demo import example
from .snapshot import Fleet

STATIC = Path(__file__).with_name("static")
CONTAINER_PORT = 8110
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css"), "/art.svg": ("art.svg", "image/svg+xml")}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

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

    def allowed(self, *, writing=False):
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        expected = self.server.origins.get(host)
        return expected is not None and (origin == expected or (origin is None and not writing))

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self.allowed():
            self.reply(403, {"error": "Use the configured dashboard address."})
        elif path in FILES:
            name, mime = FILES[path]
            self.reply(200, (STATIC / name).read_bytes(), mime)
        elif path == "/api/fleet":
            self.api()
        else:
            self.reply(404, {"error": "Unknown path."})

    def do_POST(self):
        if not self.allowed(writing=True) or self.headers.get("X-PXE-Dashboard") != "1":
            self.reply(403, {"error": "Use the configured dashboard address to edit clients."})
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


class Monitor:
    """Observe journal changes while the browser is closed, on either listener."""
    last_change = None
    next_check = 0

    def service_actions(self):
        super().service_actions()
        now = time.monotonic()
        if now < self.next_check or not self.fleet.state_path:
            return
        self.next_check = now + 1
        if self.fleet.controller and self.fleet.controller.status[0] != "running":
            return
        try:
            info = self.fleet.state_path.stat()
            change = (info.st_ino, info.st_mtime_ns)
            if change != self.last_change:
                snapshot = self.fleet.snapshot()
                if snapshot["monitoring"]:
                    self.last_change = change
        except FileNotFoundError:
            pass  # The controller may still be starting.
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            logging.warning("Cannot sample Fleet activity. Check configuration and state.")


class DashboardHTTP(Monitor, ThreadingHTTPServer):
    pass


def make_server(fleet, bind, port, origin=None):
    bind = IPv4Address(bind)
    if not bind.is_loopback:
        raise ValueError("Use a Unix socket behind an authenticated gateway for network access.")
    if origin is not None:
        if not re.fullmatch(r"https?://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?", origin):
            raise ValueError("Use an HTTP or HTTPS dashboard origin without a path.")
        parsed = urlsplit(origin)
        default_port = 443 if parsed.scheme == "https" else 80
        host = parsed.hostname if parsed.port == default_port else parsed.netloc
        origins = {host: f"{parsed.scheme}://{host}"}
    else:
        hosts = [str(bind), "localhost"]
        origins = {}
    server = DashboardHTTP((str(bind), port), Handler)
    if not origins:
        hosts = [f"{host}:{server.server_port}" if server.server_port != 80 else host for host in hosts]
        origins = {host: f"http://{host}" for host in hosts}
    server.origins = origins
    server.fleet = fleet
    print(f"PXE Fleet dashboard listening on {bind}:{server.server_port}", flush=True)
    return server


class DashboardSocket(Monitor, ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    origins = {"localhost": "http://localhost"}

    def server_bind(self):
        path = Path(self.server_address)
        if path.is_socket():
            path.unlink()
        super().server_bind()
        self.bound_path = path
        path.chmod(0o660)

    def server_close(self):
        super().server_close()
        if hasattr(self, "bound_path"):
            self.bound_path.unlink(missing_ok=True)


def container_server(config, storage, controller):
    socket_path = os.environ.get("PXE_FLEET_DASHBOARD_SOCKET")
    bind = os.environ.get("PXE_FLEET_DASHBOARD_BIND", "127.0.0.1")
    if not socket_path and bind == "off":
        return None
    fleet = Fleet(Config(config), controller=controller, storage=storage, state_path=storage / "state.json")
    if socket_path:
        server = DashboardSocket(socket_path, Handler)
        server.fleet = fleet
        print("PXE Fleet dashboard listening on its Unix socket", flush=True)
        return server
    port = int(os.environ.get("PXE_FLEET_DASHBOARD_PORT", CONTAINER_PORT))
    if not 1 <= port <= 65535:
        raise ValueError("PXE_FLEET_DASHBOARD_PORT must be between 1 and 65535.")
    return make_server(fleet, bind, port, os.environ.get("PXE_FLEET_DASHBOARD_ORIGIN"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="Use simulated reports and in-memory configuration")
    source.add_argument("--config", type=Path, help="Fleet YAML or JSON configuration")
    parser.add_argument("--state", type=Path, help="Controller state.json for live monitoring")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--bind", default="127.0.0.1", help="IPv4 address to listen on")
    parser.add_argument("--origin", help="Browser origin if the dashboard is forwarded")
    args = parser.parse_args()
    if args.demo and args.state:
        parser.error("--demo cannot use controller files")
    if args.demo:
        fleet = Fleet(*example(time.time()))
    else:
        fleet = Fleet(Config(args.config), state_path=args.state,
                      storage=args.state.parent if args.state else None)
    try:
        fleet.snapshot()
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, AttributeError):
        parser.error("Cannot read Fleet configuration or state. Check file paths, format and permissions.")
    with make_server(fleet, args.bind, args.port, args.origin) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
