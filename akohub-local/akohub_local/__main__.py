"""``python -m akohub_local --port 8787 --data ./akohub-data [--token-env AKOHUB_TOKEN] [--host 0.0.0.0]``"""
from __future__ import annotations

import argparse
import os
import signal
import sys

from . import __version__
from .server import make_server


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m akohub_local",
                                     description="Local AkôHub: stores workflow runs and SHA-256 data pointers.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to listen on (default 127.0.0.1; use 0.0.0.0 to accept other machines/containers)")
    parser.add_argument("--port", type=int, default=8787, help="TCP port (default 8787)")
    parser.add_argument("--data", default="./akohub-data", help="data directory for the SQLite file (default ./akohub-data)")
    parser.add_argument("--token-env", metavar="NAME",
                        help="require 'Authorization: Bearer <token>' on /api/v1, the token read from this environment variable")
    parser.add_argument("--quiet", action="store_true", help="do not log every request")
    parser.add_argument("--version", action="version", version=f"akohub-local {__version__}")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required")
    token = None
    if args.token_env:
        token = os.environ.get(args.token_env, "").strip()
        if not token:
            parser.error(f"--token-env {args.token_env}: that environment variable is not set or empty")

    try:
        server = make_server(args.host, args.port, args.data, token=token, quiet=args.quiet)
    except OSError as error:
        print(f"akohub-local: cannot listen on {args.host}:{args.port}: {error}", file=sys.stderr)
        return 2

    def _stop(signum, frame):  # docker stop sends SIGTERM
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, AttributeError):
        pass

    port = server.server_address[1]
    print(f"AkôHub local {__version__}", flush=True)
    print(f"  pages:     http://localhost:{port}/", flush=True)
    print(f"  API:       http://localhost:{port}/api/v1  (auth: {'bearer token from $' + args.token_env if token else 'off'})", flush=True)
    print(f"  listening: {args.host}:{port}", flush=True)
    print(f"  database:  {server.store.path}", flush=True)
    print("  stop with Ctrl+C", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
