"""Command line: serve (MCP over stdio), check (is Chrome signed in), tools (what the server offers, offline)."""
import argparse
import asyncio
import logging
import os
import sys

from . import chrome_http
from .guard import ROOTS_ENV
from .server import build, chrome_url


def check():
    url = chrome_url()
    try:
        ok = asyncio.run(chrome_http.signed_in(url))
    except chrome_http.ChromeError as e:
        print(f"cannot tell: {e}", file=sys.stderr)
        return 2
    print(f"{url}: signed in, NotebookLM answers" if ok
          else f"{url}: Chrome is running but not signed in to Google; sign in there and repeat")
    return 0 if ok else 1


def tools():
    names = sorted(t.name for t in asyncio.run(build().list_tools()))
    print(f"{len(names)} tools; Chrome: {chrome_url()}; files: {os.environ[ROOTS_ENV]}")
    print(" ".join(names))
    return 0


def serve():
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    build().run(transport="stdio", show_banner=False)
    return 0


def main():
    commands = {"serve": serve, "check": check, "tools": tools}
    p = argparse.ArgumentParser(prog="notebooklm-chrome-mcp", description=__doc__)
    p.add_argument("command", choices=commands, nargs="?", default="serve")
    try:
        return commands[p.parse_args().command]()
    except ValueError as e:
        print(f"notebooklm-chrome-mcp: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
