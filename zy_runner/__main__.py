"""Entry point for the Zylora function runner.

Usage:
    python -m zy_runner --entry main:embed --port 8080
"""

from __future__ import annotations

import argparse
import sys

from zy_runner.server import create_app, load_user_function


def main() -> None:
    parser = argparse.ArgumentParser(description="Zylora function runner")
    parser.add_argument(
        "--entry",
        required=True,
        help="User function entry point in module:function format (e.g. main:embed)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to listen on (default: 8080)",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Host to bind to (default: 0.0.0.0)",
    )
    args = parser.parse_args()

    # Validate entry point format
    if ":" not in args.entry:
        print(f"ERROR: --entry must be module:function, got '{args.entry}'", file=sys.stderr)
        sys.exit(1)

    module_name, func_name = args.entry.rsplit(":", 1)

    # Add /app to sys.path so user code is importable
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")

    user_fn = load_user_function(module_name, func_name)

    import uvicorn  # noqa: E402

    app = create_app(user_fn)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
