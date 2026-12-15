"""Entry point for the Zylora function runner.

Usage:
    python -m zy_runner --entry main:embed --port 8080
    ZY_ENTRY=main:embed ZY_BUNDLE_URL=https://... python -m zy_runner      # Function mode

The HTTP server starts immediately; the function is loaded in a background thread so the
engine can see ``/healthz`` report ``loading`` / ``failed`` instead of a dead port.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading

from zy_runner.bootstrap import run_bootstrap
from zy_runner.server import RunnerState, create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Zylora function runner")
    parser.add_argument(
        "--entry",
        default=os.environ.get("ZY_ENTRY"),
        help="User function entry point, module:function (default: $ZY_ENTRY)",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("ZY_PORT", "8080")), help="Port (default 8080)"
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind to")  # noqa: S104
    args = parser.parse_args()

    if not args.entry or ":" not in args.entry:
        print("ERROR: --entry (or ZY_ENTRY) must be module:function", file=sys.stderr)
        sys.exit(2)

    state = RunnerState()
    threading.Thread(target=run_bootstrap, args=(state, args.entry), daemon=True).start()

    import uvicorn

    uvicorn.run(create_app(state), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
