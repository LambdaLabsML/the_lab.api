"""Bounded, live setup-agent output without exposing provider event envelopes."""
from __future__ import annotations

import codecs
from collections import deque
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
import unicodedata


_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.")


def _clean(text):
    text = _ESCAPES.sub("", str(text)).replace("\r", "\n")
    return "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C"))


class AgentEvents:
    """Translate Claude stream-json and Codex JSONL into small readable updates."""

    def __init__(self):
        self.partial_text = False

    def parse(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return [("line", line)] if line.strip() else []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "stream_event":
            inner = event.get("event") or {}
            delta = inner.get("delta") or {}
            if delta.get("type") == "text_delta":
                self.partial_text = True
                return [("text", delta.get("text", ""))]
        elif kind == "assistant":
            updates = []
            for block in (event.get("message") or {}).get("content", []):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and not self.partial_text:
                    updates.append(("line", block.get("text", "")))
                elif block.get("type") == "tool_use":
                    args = block.get("input") or {}
                    detail = next((args[key] for key in ("command", "file_path", "path", "pattern", "description") if args.get(key)), "")
                    updates.append(("line", f'{block.get("name", "Tool")}: {detail}'))
            self.partial_text = False
            return updates
        elif kind in {"item.started", "item.completed"}:
            item = event.get("item") or {}
            item_type = item.get("type")
            if item_type == "command_execution":
                if kind == "item.started":
                    return [("line", "$ " + str(item.get("command", "Running command")))]
                output = item.get("aggregated_output") or ""
                code = item.get("exit_code")
                return ([("line", output)] if output else []) + ([("line", f"Command exited with code {code}")] if code else [])
            if kind == "item.completed":
                if item_type == "agent_message":
                    return [("line", item.get("text", ""))]
                if item_type == "file_change":
                    return [("line", f'{change.get("kind", "Updated")}: {change.get("path", "")}') for change in item.get("changes", [])]
                if item_type in {"mcp_tool_call", "web_search"}:
                    return [("line", f'{item.get("tool", item_type)}: {item.get("query", item.get("server", ""))}')]
        elif kind in {"error", "turn.failed"}:
            error = event.get("error") or event
            return [("line", "Error: " + str(error.get("message", error)))]
        elif kind == "result" and event.get("is_error"):
            return [("line", "Error: " + str(event.get("result") or "; ".join(event.get("errors") or [event.get("subtype", "Agent failed")])))]
        return []


class LiveTail:
    """Redraw a small terminal region; redirected output stays append-only."""

    def __init__(self, label, *, stream=None, lines=6):
        self.stream = stream if stream is not None else sys.stderr
        self.label = label
        self.lines: deque[str] = deque(maxlen=lines)
        self.pending = ""
        self.started = time.monotonic()
        self.last_draw = 0.0
        self.drawn = 0
        self.line_open = False
        self.terminal = self.stream.isatty() and os.environ.get("TERM") != "dumb"

    def add(self, mode, text):
        text = _clean(text).replace("\t", "    ")
        if not text:
            return
        if not self.terminal:
            if mode == "line" and self.line_open:
                self.stream.write("\n")
            self.stream.write(text + ("\n" if mode == "line" and not text.endswith("\n") else ""))
            self.line_open = mode == "text" and not text.endswith("\n")
            self.stream.flush()
            return
        if mode == "line" and self.pending:
            self.lines.append(self.pending)
            self.pending = ""
        parts = (self.pending + text).split("\n")
        self.lines.extend(part[-2000:] for part in parts[:-1])
        self.pending = parts[-1][-2000:]
        if mode == "line" and self.pending:
            self.lines.append(self.pending)
            self.pending = ""

    def render(self, *, final=None):
        if not self.terminal:
            if not self.drawn or final:
                if self.line_open:
                    self.stream.write("\n")
                    self.line_open = False
                print(f"  {self.label} · {final or 'working'} · {int(time.monotonic() - self.started)}s", file=self.stream, flush=True)
                self.drawn = 1
            return
        now = time.monotonic()
        if not final and now - self.last_draw < .1:
            return
        self.last_draw = now
        size = shutil.get_terminal_size((80, 24))
        count = min(self.lines.maxlen or len(self.lines), max(1, size.lines - 3))
        rows = list(self.lines) + ([self.pending] if self.pending else [])
        rows = rows[-count:]
        header = f"{self.label} · {final or 'working (Ctrl-C to cancel)'} · {int(now - self.started)}s"
        rows = [header] + rows
        if self.drawn:
            self.stream.write(f"\x1b[{self.drawn}A")
        for index in range(max(self.drawn, len(rows))):
            text = "  " + rows[index] if index < len(rows) else ""
            # Count wide glyphs so output never wraps into an untracked row.
            clipped = ""
            width = 0
            for char in text:
                width += 0 if unicodedata.combining(char) else (2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1)
                if width > max(1, size.columns - 1):
                    break
                clipped += char
            self.stream.write("\r\x1b[2K" + clipped + "\n")
        self.drawn = max(self.drawn, len(rows))
        self.stream.flush()


def _stop(process):
    """Stop the setup agent and any commands it started, including on Ctrl-C."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def run_agent(command, repo, label):
    """Consume both output streams continuously, keeping memory and display bounded."""
    display = LiveTail(label)
    parser = AgentEvents()
    process = subprocess.Popen(command, cwd=repo, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    output = process.stdout
    assert output is not None  # Popen was configured with stdout=PIPE.
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    oversized = False

    def consume(text):
        nonlocal pending, oversized
        for piece in text.splitlines(keepends=True):
            end = piece.endswith(("\n", "\r"))
            if not oversized:
                pending += piece
                if len(pending) > 1024 * 1024:
                    pending = ""
                    oversized = True
                    display.add("line", "[Large output event omitted]")
            if end:
                if not oversized:
                    for mode, value in parser.parse(pending.rstrip("\r\n")):
                        display.add(mode, value)
                pending = ""
                oversized = False

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(output, selectors.EVENT_READ)
            while True:
                display.render()
                ready = selector.select(.1)
                if not ready:
                    if process.poll() is not None:
                        break
                    continue
                chunk = os.read(output.fileno(), 65536)
                if not chunk:
                    break
                consume(decoder.decode(chunk))
            consume(decoder.decode(b"", final=True))
            if pending and not oversized:
                for mode, value in parser.parse(pending):
                    display.add(mode, value)
            # A provider may close its output before finishing. Keep cancellation
            # and elapsed time responsive until the process actually exits.
            while process.poll() is None:
                display.render()
                time.sleep(.1)
            code = process.wait()
        display.render(final="finished" if code == 0 else f"exited with code {code}")
        return code
    except BaseException:
        _stop(process)
        display.render(final="cancelled")
        raise
    finally:
        output.close()
