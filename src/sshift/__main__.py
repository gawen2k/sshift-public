"""Start SSHIFT on a local loopback address."""

from __future__ import annotations

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the SSHIFT local web app")
    parser.add_argument("--port", type=int, default=8765, help="local HTTP port (default: 8765)")
    parser.add_argument("--mode", choices=("local", "hosted"), default="local")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.mode == "hosted":
        uvicorn.run(
            "sshift.web_app:hosted_app",
            factory=True,
            host="127.0.0.1",
            port=args.port,
            # Keep the socket peer for the app's explicit proxy trust boundary.
            proxy_headers=False,
            workers=1,
        )
    else:
        uvicorn.run("sshift.app:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
