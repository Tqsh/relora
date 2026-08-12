from __future__ import annotations

import argparse

import uvicorn

from .config import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="relora")
    parser.add_argument("command", nargs="?", choices=["dev", "serve"], default="serve")
    args = parser.parse_args()
    settings = get_settings()
    uvicorn.run(
        "relora.app:app",
        host=settings.host,
        port=settings.port,
        reload=args.command == "dev",
        workers=1,
    )


if __name__ == "__main__":
    main()

