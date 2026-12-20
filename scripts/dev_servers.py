#!/usr/bin/env python3
"""Run Fildah frontend dev servers and stop every descendant on exit.

Usage (the Makefile supplies each app's environment):
  dev_servers.py --host localhost --app site-web KEY=VALUE ... [--app ...]
"""

import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


# The workspace root: dev/deploy/scripts/ -> dev/.
ROOT = Path(__file__).resolve().parents[2]
APPS = {
    "site-web": 5170,
    "stock-web": 5176,
    "care-web": 5174,
    "index-web": 5175,
    "account-web": 5172,
    "console-web": 5171,
}
# Apps that live inside a product repo rather than at the workspace root.
DIRS = {"site-web": "fildah/web", "account-web": "account/web", "stock-web": "stock/web", "care-web": "care/web", "index-web": "index/web", "console-web": "console/web"}
LOCK_DIR = ROOT / ".local" / "dev-servers"


def check_port(host, port):
    """Check every resolved address; --strictPort remains the final guard."""
    for family, kind, proto, _, address in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        with socket.socket(family, kind, proto) as probe:
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(address)
            except OSError as error:
                raise RuntimeError(
                    f"{host}:{port} is in use ({error.strerror}). "
                    "Run `make down-all` or stop that server, then retry."
                ) from error


def take_lock(stack, app):
    # Lock files stay on disk: unlinking races with waiting handles.
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lock = stack.enter_context((LOCK_DIR / f"{app}.lock").open("a"))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(
            f"{app} is already running from another make. Stop it there or run `make down-all`."
        ) from None


def send_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def group_exists(process):
    try:
        os.killpg(process.pid, 0)
        return True
    except ProcessLookupError:
        return False


def supervise(commands, grace=5):
    """Own sessions keep Ctrl+C here, so npm/restart descendants stop in order."""
    children = []
    received = None

    def interrupted(sig, _frame):
        nonlocal received
        received = sig

    handlers = {
        sig: signal.signal(sig, interrupted)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    try:
        for name, command, cwd, env in commands:
            if received:
                return 0
            children.append((name, subprocess.Popen(
                command, cwd=cwd, env=env, start_new_session=True,
            )))
        while not received:
            for name, child in children:
                code = child.poll()
                if code is not None:
                    print(f"{name} exited ({code}); stopping the others.",
                          file=sys.stderr, flush=True)
                    return code if code > 0 else 1
            time.sleep(0.05)
        # A requested stop is a clean exit, so Make adds no error lines.
        return 0
    finally:
        # Signal groups even when their leaders have already exited.
        for _, child in children:
            send_group(child, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            for _, child in children:
                child.poll()
            if not any(group_exists(child) for _, child in children):
                break
            time.sleep(0.05)
        for _, child in children:
            send_group(child, signal.SIGKILL)
            child.wait()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def parse_env(pairs):
    env = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise RuntimeError(f"Expected KEY=VALUE, got {pair!r}")
        env[key] = value
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", required=True)
    parser.add_argument("--app", nargs="+", action="append", required=True,
                        metavar=("NAME", "KEY=VALUE"))
    parser.add_argument("--npm", default="npm", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        apps = []
        for name, *pairs in args.app:
            if name not in APPS:
                raise RuntimeError(f"Unknown app {name!r}; expected one of {', '.join(APPS)}")
            apps.append((name, parse_env(pairs)))
        with ExitStack() as stack:
            for name, _ in apps:
                take_lock(stack, name)
            for name, _ in apps:
                check_port(args.host, APPS[name])
            for name, _ in apps:
                print(f"Starting {name} at http://{args.host}:{APPS[name]}", flush=True)
            return supervise([
                (name,
                 [args.npm, "run", "dev", "--", "--host", args.host,
                  "--port", str(APPS[name]), "--strictPort"],
                 ROOT / DIRS.get(name, name),
                 {**os.environ, **env})
                for name, env in apps
            ])
    except (OSError, RuntimeError) as error:
        print(f"Dev servers: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
