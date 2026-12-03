"""``kibitz`` command-line entry point.

Subcommands register on the subparsers created in ``build_parser`` and set a ``handler``
default: a callable taking the parsed arguments and returning the exit status.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from importlib.metadata import version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kibitz", description="Self-hosted issue triage bot.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('kibitzbot')}")
    parser.add_subparsers(dest="command", metavar="<command>")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args)
