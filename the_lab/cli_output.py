"""Shared terminal language: one accent, quiet details, explicit problems."""
from __future__ import annotations

import argparse
import os
import shutil
import sys


def color_enabled(stream=None):
    stream = sys.stdout if stream is None else stream
    return stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def styled(text, tone="accent", *, stream=None):
    codes = {"accent": "36", "bold": "1", "muted": "2", "warning": "33", "error": "31"}
    return f"\033[{codes[tone]}m{text}\033[0m" if color_enabled(stream) else str(text)


def heading(text, *, stream=None):
    stream = sys.stdout if stream is None else stream
    print(f"\n{styled(text, 'bold', stream=stream)}", file=stream)


def detail(label, value, *, stream=None):
    stream = sys.stdout if stream is None else stream
    if str(value).startswith(("https://", "http://")):
        value = styled(value, "accent", stream=stream)
    print(f"  {styled(label.ljust(11), 'muted', stream=stream)}{value}", file=stream)


def summary(title, rows, *, stream=None):
    stream = sys.stderr if stream is None else stream
    heading(title, stream=stream)
    for label, value in rows:
        detail(label, value, stream=stream)
    print(file=stream, flush=True)


def notice(text, *, tone="muted", stream=None):
    stream = sys.stderr if stream is None else stream
    print(f"  {styled(text, tone, stream=stream)}", file=stream, flush=True)


def table(headers, rows, *, stream=None):
    stream = sys.stdout if stream is None else stream
    rows = [[str(value) for value in row] for row in rows]
    widths = [max([len(str(label)), *(len(row[i]) for row in rows)]) for i, label in enumerate(headers)]
    if stream.isatty():
        available = max(20, shutil.get_terminal_size((88, 24)).columns - 2)
        while sum(widths) + 2 * (len(widths) - 1) > available and max(widths) > 5:
            i = widths.index(max(widths))
            widths[i] -= 1
    def format_row(row):
        cells = [((str(value)[:width - 1] + "…") if len(str(value)) > width else str(value)).ljust(width)
                 for value, width in zip(row, widths)]
        return "  " + "  ".join(cells).rstrip()
    print(styled(format_row(headers), "muted", stream=stream), file=stream)
    for row in rows:
        print(format_row(row), file=stream)


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog):
        super().__init__(prog, width=min(100, shutil.get_terminal_size((88, 24)).columns), max_help_position=29)

    def _format_action_invocation(self, action):
        # Hidden compatibility aliases still parse, but don't crowd the help.
        if action.option_strings:
            hidden = {
                "--agent", "--duration", "--isolated", "--no-isolated",
                "--skip-permissions", "--no-skip-permissions",
            } | set(getattr(action, "hidden_aliases", ()))
            names = [name for name in action.option_strings if name not in hidden]
            names = [name for name in names if not name.startswith("--")] + [name for name in names if name.startswith("--")]
            if names:
                if action.nargs == 0:
                    return ", ".join(names)
                return ", ".join(names) + " " + self._format_args(action, action.metavar or action.dest.upper())
        return super()._format_action_invocation(action)


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", HelpFormatter)
        # Especially important when unknown options are forwarded to a provider.
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def print_help(self, file=None):
        stream = sys.stdout if file is None else file
        text = self.format_help()
        for line in text.splitlines(keepends=True):
            if line.rstrip().endswith(":") and not line.startswith(" "):
                line = styled(line.rstrip(), "bold", stream=stream) + "\n"
            stream.write(line)

    def error(self, message):
        print(f"{styled('error', 'error', stream=sys.stderr)}: {message}", file=sys.stderr)
        print(f"Try '{self.prog} --help'.", file=sys.stderr)
        raise SystemExit(2)


def positive_int(value):
    try:
        result = int(value)
        if result > 0:
            return result
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def port_number(value):
    port = positive_int(value)
    if port > 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def permissions(value):
    if value not in {"automatic", "ask"}:
        raise argparse.ArgumentTypeError("choose 'automatic' or 'ask'")
    return value == "ask"


def connection_options(parser):
    group = parser.add_argument_group("Connection")
    group.add_argument("--url", metavar="URL", help="Lab API URL; overrides --port and --https")
    group.add_argument("--port", type=port_number, metavar="PORT", help="Lab port (auto-detected locally)")
    group.add_argument("--https", action=argparse.BooleanOptionalAction, default=None,
                       help="Use HTTPS or HTTP (auto-detected locally)")
    return group


def interaction_options(parser, *, dry_run=None):
    group = parser.add_argument_group("Interaction")
    group.add_argument("--interactive", action="store_true", help="Open the guided launcher")
    group.add_argument("--no-input", action="store_true", help="Use flags and saved defaults without prompts")
    if dry_run:
        group.add_argument("--dry-run", action="store_true", help=dry_run)
    return group


def resolve_repo(parser, positional=None, option=None):
    if positional and option:
        from pathlib import Path
        if Path(positional).resolve() != Path(option).resolve():
            parser.error("The positional project path and --repo point to different projects; use one.")
    return option or positional
