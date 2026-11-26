"""Small terminal prompts with predictable cancellation and a plain fallback."""
from __future__ import annotations

import os
import sys
from typing import NoReturn
from types import ModuleType

# Python's input() only enables terminal line editing after readline is loaded.
# Otherwise Backspace depends on the terminal's single configured erase byte,
# which often differs between local terminals and SSH sessions (Ctrl-H vs DEL).
try:
    import readline  # noqa: F401
except ImportError:
    pass  # Keep plain input available on platforms without readline.

BACK = "__back__"


def interactive(no_input=False):
    return not no_input and sys.stdin.isatty() and sys.stderr.isatty()


def cancel() -> NoReturn:
    print("\nCancelled.", file=sys.stderr)
    raise SystemExit(130)


def _require_terminal():
    if not interactive():
        print("This choice needs a terminal. Supply explicit options or use --no-input with saved settings.", file=sys.stderr)
        raise SystemExit(2)


def choose(message, choices, *, default=None, search=False):
    """Choices are (title, value) pairs. Values never depend on display text."""
    _require_terminal()
    questionary_module: ModuleType | None
    try:
        import questionary
        questionary_module = questionary
    except ImportError:
        questionary_module = None
    try:
        if questionary_module is not None and os.environ.get("TERM") != "dumb":
            from prompt_toolkit.output import create_output
            from prompt_toolkit.styles import Style
            from .cli_output import color_enabled
            options = [questionary_module.Choice(title, value=value) for title, value in choices]
            accent = "fg:ansicyan" if color_enabled(sys.stderr) else ""
            kwargs = {"default": default, "output": create_output(stdout=sys.stderr),
                      "style": Style.from_dict({"qmark": accent, "question": "bold", "answer": "",
                          "pointer": accent, "highlighted": "bold", "selected": accent,
                          "instruction": "", "text": ""})}
            if search:
                kwargs.update(use_search_filter=True, use_jk_keys=False)
            value = questionary_module.select(message, options, **kwargs).unsafe_ask()
            if value is None:
                cancel()
            return value
        while True:
            print(f"\n{message}", file=sys.stderr)
            for index, (title, value) in enumerate(choices, 1):
                marker = " *" if value == default else ""
                print(f"  {index}. {title}{marker}", file=sys.stderr)
            print("Choice (number or search text): ", end="", file=sys.stderr, flush=True)
            answer = input().strip()
            if not answer and default is not None:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(choices):
                return choices[int(answer) - 1][1]
            matches = [(title, value) for title, value in choices if answer and answer.lower() in title.lower()]
            if len(matches) == 1:
                return matches[0][1]
            print("Choose a number or type enough of a name to identify one entry.", file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        cancel()


def text(message, *, default="", password=False, validate=None):
    _require_terminal()
    try:
        while True:
            if password:
                from getpass import getpass
                answer = getpass(message + ": ")
            else:
                suffix = f" [{default}]" if default else ""
                print(f"{message}{suffix}: ", end="", file=sys.stderr, flush=True)
                answer = input()
            value = answer.strip() or default
            if validate is not None:
                try:
                    validate(value)
                except ValueError as error:
                    print(str(error), file=sys.stderr)
                    continue
            return value
    except (KeyboardInterrupt, EOFError):
        cancel()


def confirm(message, *, default=False):
    return choose(message, [("Yes", True), ("No", False)], default=default)
