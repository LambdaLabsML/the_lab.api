"""Emulate Claude Code's ``/loop`` for Codex with Codex goals.

Codex ignores ``/loop``.  It has goals instead: ``/goal <objective>`` sets a
thread goal, and while the goal is ``active`` Codex keeps starting new turns on
its own.  A goal stops being active when the model marks it ``complete`` or
``blocked``, when the operator interrupts (Esc → ``paused``) or runs ``/goal
pause``, or when the account hits a usage limit (``usage_limited``).
``/goal resume`` makes any of these active again and immediately starts a goal
turn.

The launcher already owns the agent's pseudo-terminal, so it can act as the
loop: it watches the goal and the session, and types ``/goal resume`` into the
TUI when the goal has been inactive and the loop interval is due.

This module has three parts:

* :func:`step` — the pure decision (observation → nudge / wait / stop), unit
  tested without Codex;
* :class:`CodexGoalWatcher` — reads the observation from Codex's own files:
  ``$CODEX_HOME/goals_*.sqlite`` (goal status, written by Codex for every
  status change, model-made or user-made) and the session rollout
  ``$CODEX_HOME/sessions/**/rollout-*-<thread>.jsonl`` (``task_started`` /
  ``task_complete`` / ``turn_aborted`` tell whether a turn is running);
* :class:`GoalLoopSupervisor` — a thread that polls the watcher, calls
  :func:`step` and writes the command into the PTY.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ACTIVE = "active"
INACTIVE = {"paused", "blocked", "usage_limited", "budget_limited", "complete"}
# The app-server protocol spells the same statuses in camelCase.
_STATUS_ALIASES = {"usageLimited": "usage_limited", "budgetLimited": "budget_limited"}

# Text that shows a modal is on screen; typing into one would pick an option.
MODAL_MARKERS = (
    "Resume paused goal?",      # codex resume of a session whose goal is paused
    "Update available",         # start-up update prompt (Enter = "Update now")
    "Trust this folder?",       # start-up folder trust prompt
    "Press enter to continue",  # generic confirmations
)


def normalize_status(status: str | None) -> str | None:
    if status is None:
        return None
    return _STATUS_ALIASES.get(status, status)


def goal_objective(interval: str, tool_call: str) -> str:
    """The goal objective the launcher asks Codex to set in loop mode.

    One activation of the goal is one work round, so the launcher's
    ``/goal resume`` every interval plays the part of ``/loop``'s re-run.
    """
    return (
        f"Work in this lab as a research agent, one round per activation of this goal. "
        f"If the project instructions are not in this conversation yet, call {tool_call} first. "
        f"A round: check lab messages and experiment results, then propose, run and analyse "
        f"experiments, and report progress in the lab, following the project instructions. "
        f"When this round's work is done and reported, mark the goal complete; "
        f"the launcher re-activates it every {interval} for the next round, "
        f"so never wait or sleep inside a round just to pass time."
    )


def initial_prompt(objective: str) -> str:
    """First user message: have the model create the goal itself.

    A slash command given as the CLI prompt is sent as plain text (Codex 0.172),
    so ``/goal …`` there only works because the model then calls its
    ``create_goal`` tool.  Say so explicitly; the supervisor types ``/goal
    <objective>`` itself if no goal exists after the first turn.
    """
    return (
        "If this thread has no goal yet, create one now with the create_goal tool, using "
        "exactly the objective below; if it already has one, keep it. Then work on it.\n\n"
        "Objective: " + objective
    )


def parse_interval(text: str | None, default: float = 900.0) -> float:
    """``30s`` / ``15m`` / ``2h`` / ``1d`` → seconds (the launcher's format)."""
    import re
    match = re.fullmatch(r"\s*([1-9][0-9]*)\s*([smhd])\s*", text or "")
    if not match:
        return default
    return float(int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)])


# ---------------------------------------------------------------------------
# Decision logic (pure)
# ---------------------------------------------------------------------------


@dataclass
class LoopConfig:
    interval: float                    # seconds between rounds (start to start)
    objective: str = ""                # typed as /goal <objective> if no goal appears
    settle: float = 10.0               # inactive + idle this long before nudging
    human_grace: float = 120.0         # no nudge this long after an operator keystroke
    confirm_timeout: float = 45.0      # a nudge must take effect within this time
    max_failures: int = 5              # consecutive unaccepted nudges → stop
    startup_grace: float = 180.0       # time the model gets to create the goal itself
    usage_backoff_max: float = 3600.0  # cap for usage-limit backoff
    stalled_active_after: float | None = None  # active but idle this long → resume

    def stalled_after(self) -> float:
        if self.stalled_active_after is not None:
            return self.stalled_active_after
        return max(2 * self.interval, 600.0)


@dataclass
class Observation:
    now: float
    process_alive: bool = True
    goal_readable: bool = True
    goal_status: str | None = None     # None: the thread has no goal
    goal_updated: float | None = None  # epoch seconds of the last goal change
    turn_running: bool = False
    last_turn_event: float | None = None  # epoch of last turn start/end
    human_input_at: float | None = None   # last operator keystroke
    human_draft: bool = False             # operator typed without submitting
    modal: str | None = None              # a modal marker visible on screen


@dataclass
class Pending:
    kind: str            # "resume" | "set"
    sent_at: float
    status_before: str | None
    updated_before: float | None


@dataclass
class LoopState:
    started_at: float
    goal_seen: bool = False
    last_nudge_at: float | None = None
    pending: Pending | None = None
    failures: int = 0
    last_failure_at: float | None = None
    clear_composer: bool = False       # a failed nudge may still be in the composer
    usage_strikes: int = 0
    stalled_nudged_at: float | None = None
    stopped: str | None = None
    nudges: int = 0


@dataclass
class Decision:
    action: str                 # "nudge" | "wait" | "stop"
    reason: str
    command: str | None = None  # text to type, without the Enter
    clear_first: bool = False   # send Ctrl-U before typing

    def __str__(self) -> str:  # for logs
        cmd = f" {self.command!r}" if self.command else ""
        return f"{self.action}{cmd}: {self.reason}"


def _confirmed(p: Pending, obs: Observation) -> bool:
    status = normalize_status(obs.goal_status)
    changed = (obs.goal_updated is not None and
               (p.updated_before is None or obs.goal_updated > p.updated_before))
    if status == ACTIVE and (changed or p.status_before != ACTIVE):
        return True
    # The goal turn may already have finished and re-completed the goal.
    if changed and obs.goal_updated is not None and obs.goal_updated >= p.sent_at - 1:
        return True
    if obs.last_turn_event is not None and obs.last_turn_event >= p.sent_at - 1:
        return True
    return False


def step(state: LoopState, obs: Observation, cfg: LoopConfig) -> Decision:
    """Decide what the loop does now.  Updates ``state`` in place.

    Rules, in order:
      * the agent exited → stop;
      * a sent nudge is confirmed (goal active again / a turn started) or, after
        ``confirm_timeout``, counted as a failure (``max_failures`` → stop);
      * the operator cleared the goal (it existed, now it does not) → stop: this
        is the off switch;
      * never nudge while a turn runs, a modal is on screen, the operator typed
        in the last ``human_grace`` seconds or left an unsent draft;
      * an inactive goal (complete / blocked / paused / usage_limited) that has
        been idle for ``settle`` seconds gets ``/goal resume`` once the round is
        due: ``interval`` after the previous nudge (start-to-start, like
        ``/loop``), ``interval`` after an operator pause, and with exponential
        backoff after usage limits;
      * ``budget_limited`` → stop (the launcher sets no budgets; someone did);
      * no goal at all after ``startup_grace`` → type ``/goal <objective>``.
    """
    now = obs.now
    if state.stopped:
        return Decision("stop", state.stopped)
    if not obs.process_alive:
        state.stopped = "agent process exited"
        return Decision("stop", state.stopped)

    status = normalize_status(obs.goal_status)
    if status is not None:
        state.goal_seen = True
    if status in ("complete", "blocked"):
        state.usage_strikes = 0  # the model did a round, so the limit has lifted

    # 1. Confirm or fail an outstanding nudge.
    if state.pending is not None:
        p = state.pending
        if _confirmed(p, obs):
            state.pending = None
            state.failures = 0
            state.clear_composer = False
            return Decision("wait", f"{p.kind} accepted")
        if now - p.sent_at < cfg.confirm_timeout:
            return Decision("wait", f"waiting for {p.kind} to take effect")
        state.pending = None
        state.failures += 1
        state.last_failure_at = now
        state.clear_composer = True
        if state.failures >= cfg.max_failures:
            state.stopped = f"{state.failures} nudges in a row had no effect"
            return Decision("stop", state.stopped)

    # 2. Goal presence.
    if not obs.goal_readable:
        return Decision("wait", "goal state unreadable")
    if status is None:
        if state.goal_seen:
            state.stopped = "goal cleared by the operator; loop off"
            return Decision("stop", state.stopped)
        if obs.turn_running or now - state.started_at < cfg.startup_grace:
            return Decision("wait", "waiting for the agent to create its goal")
        if not cfg.objective:
            return Decision("wait", "no goal and no objective to set")
        blocker = _guard(obs, cfg)
        if blocker:
            return Decision("wait", blocker)
        if not _retry_ready(state, cfg, now):
            return Decision("wait", "retry backoff")
        return _nudge(state, obs, "set", f"/goal {cfg.objective}",
                      "no goal after start-up; setting it")

    # 3. Never interrupt work or the operator.
    if obs.turn_running:
        return Decision("wait", "turn running")
    blocker = _guard(obs, cfg)
    if blocker:
        return Decision("wait", blocker)

    idle_since = max(t for t in (obs.goal_updated, obs.last_turn_event, state.started_at)
                     if t is not None)

    if status == ACTIVE:
        # Codex starts the next goal turn by itself.  Only an active goal that
        # sits idle for a long time is treated as stuck.
        if (now - idle_since >= cfg.stalled_after()
                and (state.stalled_nudged_at is None or state.stalled_nudged_at < idle_since)):
            state.stalled_nudged_at = now
            return _nudge(state, obs, "resume", "/goal resume", "goal active but idle; nudging")
        return Decision("wait", "goal active")

    if status == "budget_limited":
        state.stopped = "goal hit its token budget; raise it or clear the goal"
        return Decision("stop", state.stopped)

    if status not in INACTIVE:
        return Decision("wait", f"unknown goal status {status!r}")

    if now - idle_since < cfg.settle:
        return Decision("wait", f"{status}; settling")

    due = (state.last_nudge_at or state.started_at) + cfg.interval
    if status == "paused" and obs.goal_updated is not None:
        # An operator pause restarts the clock.
        due = max(due, obs.goal_updated + cfg.interval)
    if status == "usage_limited" and obs.goal_updated is not None:
        backoff = min(cfg.interval * (2 ** state.usage_strikes), cfg.usage_backoff_max)
        due = max(due, obs.goal_updated + backoff)
    if not _retry_ready(state, cfg, now):
        return Decision("wait", "retry backoff")
    # A retry repeats the round's nudge that did not land; it is not a new round.
    if now < due and not state.failures:
        return Decision("wait", f"{status}; next round in {int(due - now)}s")
    if status == "usage_limited":
        state.usage_strikes += 1
    return _nudge(state, obs, "resume", "/goal resume", f"goal {status}; next round due")


def _guard(obs: Observation, cfg: LoopConfig) -> str | None:
    if obs.modal:
        return f"modal on screen ({obs.modal})"
    if obs.human_draft:
        return "operator draft in the composer"
    if obs.human_input_at is not None and obs.now - obs.human_input_at < cfg.human_grace:
        return "operator typed recently"
    return None


def _retry_ready(state: LoopState, cfg: LoopConfig, now: float) -> bool:
    if not state.failures or state.last_failure_at is None:
        return True
    delay = min(cfg.interval, 30.0 * (2 ** (state.failures - 1)))
    return now - state.last_failure_at >= delay


def _nudge(state: LoopState, obs: Observation, kind: str, command: str, reason: str) -> Decision:
    state.pending = Pending(kind, obs.now, normalize_status(obs.goal_status), obs.goal_updated)
    state.last_nudge_at = obs.now
    state.nudges += 1
    clear = state.clear_composer
    return Decision("nudge", reason, command=command, clear_first=clear)


# ---------------------------------------------------------------------------
# Observing Codex
# ---------------------------------------------------------------------------


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def _goals_db(home: Path) -> Path | None:
    """Newest ``goals_<n>.sqlite`` (the suffix is Codex's schema generation)."""
    best: tuple[int, Path] | None = None
    for path in home.glob("goals_*.sqlite"):
        try:
            n = int(path.stem.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        if best is None or n > best[0]:
            best = (n, path)
    return best[1] if best else None


def _query_goal(uri: str, thread_id: str):
    con = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        return con.execute(
            "SELECT status, updated_at_ms FROM thread_goals WHERE thread_id = ?",
            (thread_id,)).fetchone()
    finally:
        con.close()


def _query_goal_snapshot(db: Path, thread_id: str):
    """Query a copy of the database (and its WAL) in a private temp dir.

    Needed for a database reached through ``/proc/<pid>/root/…`` (a sandboxed
    Codex's private home): SQLite canonicalises the path, resolves the magic
    ``root`` link to ``/`` and then opens the wrong (non-existent) host path.
    Copying is read-only for Codex; a WAL frame torn by a concurrent write
    fails its checksum and is ignored, so the copy shows the last commit.
    """
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory(prefix="codex-goals-") as tmp:
        copy = Path(tmp) / db.name
        shutil.copyfile(db, copy)
        wal = db.with_name(db.name + "-wal")
        if wal.exists():
            try:
                shutil.copyfile(wal, Path(tmp) / wal.name)
            except OSError:
                pass  # WAL vanished (checkpoint): the main file is complete
        return _query_goal(f"file:{copy}", thread_id)


def _needs_snapshot(db: Path) -> bool:
    return str(db).startswith("/proc/")


def read_goal(thread_id: str, home: Path | None = None) -> tuple[bool, str | None, float | None]:
    """Return (readable, status, updated_epoch) of a thread's goal."""
    db = _goals_db(home or codex_home())
    if db is None:
        return False, None, None
    try:
        if _needs_snapshot(db):
            row = _query_goal_snapshot(db, thread_id)
        else:
            row = _query_goal(f"file:{db}?mode=ro", thread_id)
    except (sqlite3.Error, OSError):
        return False, None, None
    if row is None:
        return True, None, None
    return True, row[0], (row[1] / 1000.0 if row[1] is not None else None)


def find_rollout(thread_id: str, home: Path | None = None) -> Path | None:
    sessions = (home or codex_home()) / "sessions"
    for path in sessions.glob(f"**/rollout-*{thread_id}.jsonl"):
        return path
    return None


def find_new_thread(cwd: Path, since: float, home: Path | None = None) -> str | None:
    """Thread id of the newest rollout started after ``since`` in ``cwd``."""
    sessions = (home or codex_home()) / "sessions"
    want = str(cwd.resolve())
    best: tuple[float, str] | None = None
    for path in sessions.glob("*/*/*/rollout-*.jsonl"):
        try:
            mtime = path.stat().st_mtime
            if mtime < since - 5:
                continue
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                meta = json.loads(fh.readline(4_194_304))
        except (OSError, ValueError):
            continue
        payload = meta.get("payload") if isinstance(meta, dict) else None
        if not (isinstance(payload, dict) and meta.get("type") == "session_meta"):
            continue
        cwd_value = payload.get("cwd")
        tid = payload.get("id") or payload.get("session_id")
        if not (isinstance(cwd_value, str) and isinstance(tid, str)):
            continue
        try:
            same = str(Path(cwd_value).resolve()) == want
        except OSError:
            same = cwd_value == want
        if same and (best is None or mtime > best[0]):
            best = (mtime, tid)
    return best[1] if best else None


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class RolloutTurns:
    """Incrementally follow a rollout and track whether a turn is running."""

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self._partial = b""
        self.turn_running = False
        self.last_event: float | None = None
        self.last_goal_event: dict | None = None

    def poll(self) -> None:
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return
        if not data:
            return
        self.offset += len(data)
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()
        for raw in lines:
            self.feed(raw)

    def feed(self, raw: bytes | str) -> None:
        try:
            entry = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(entry, dict) or entry.get("type") != "event_msg":
            return
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        ts = _parse_ts(entry.get("timestamp"))
        if kind == "task_started":
            self.turn_running = True
            self.last_event = ts
        elif kind in ("task_complete", "turn_aborted"):
            self.turn_running = False
            self.last_event = ts
        elif kind == "thread_goal_updated":
            self.last_goal_event = payload.get("goal")


def descendants(pid: int, proc: Path = Path("/proc")) -> list[int]:
    """All descendants of ``pid``, deepest first (from ``/proc/*/stat``)."""
    children: dict[int, list[int]] = {}
    for stat in proc.glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
            ppid = int(text.rsplit(")", 1)[1].split()[1])
            children.setdefault(ppid, []).append(int(stat.parent.name))
        except (OSError, ValueError, IndexError):
            continue
    order: list[tuple[int, int]] = []
    stack = [(pid, 0)]
    while stack:
        parent, depth = stack.pop()
        for child in children.get(parent, []):
            order.append((depth + 1, child))
            stack.append((child, depth + 1))
    return [p for _depth, p in sorted(order, key=lambda item: -item[0])]


class SandboxCodexHome:
    """Locate a sandboxed Codex's private ``~/.codex`` from the host, read-only.

    The lab's sandbox guest copies ``~/.codex`` into a fresh
    ``/tmp/_lab_agent_home_*`` inside the sandbox (its own tmpfs) and points
    ``HOME`` there, so Codex writes sessions and goals into that copy.  The
    launcher started the sandbox, so (same user, owner of the sandbox's user
    namespaces) it may follow ``/proc/<pid>/root`` of a process inside it, no
    sudo needed.  The in-sandbox home comes from the guest's breadcrumb file
    (``<worktree>/.the_lab/agents/<id>/claude_home``) or from the process's
    ``HOME``.
    """

    def __init__(self, root_pid: int, breadcrumb: Path | None = None,
                 proc: Path = Path("/proc"), host_home: str | None = None):
        self.root_pid = root_pid
        self.breadcrumb = breadcrumb
        self.proc = proc
        # The sandbox's outer processes (rootlesskit, bwrap) still have the
        # launcher's HOME, and /home is visible through their /proc root: that
        # is the real ~/.codex, not the agent's copy. Never accept it, or the
        # locator would stick to it for the whole run (the outer process lives
        # as long as the sandbox) when it is asked before the guest is up.
        self.host_home = os.path.normpath(host_home or os.path.expanduser("~"))
        self.note: str | None = "waiting for the sandboxed Codex to start"
        self._found: tuple[int, Path] | None = None

    def _inner_homes(self, pid: int) -> list[str]:
        """Candidate in-sandbox homes: the breadcrumb (it may be stale from an
        earlier launch of the same agent), then the process's own HOME."""
        homes: list[str] = []
        if self.breadcrumb is not None:
            try:
                text = self.breadcrumb.read_text().strip()
                if text.startswith("/"):
                    homes.append(text)
            except OSError:
                pass
        try:
            env = (self.proc / str(pid) / "environ").read_bytes().split(b"\0")
        except OSError:
            env = []
        for item in env:
            if item.startswith(b"HOME="):
                home = item[5:].decode(errors="replace")
                if home.startswith("/") and home not in homes:
                    homes.append(home)
        return [home for home in homes if os.path.normpath(home) != self.host_home]

    def __call__(self) -> Path | None:
        if self._found is not None:
            pid, path = self._found
            if (self.proc / str(pid)).exists() and path.is_dir():
                return path
            self._found = None
        errors = []
        for pid in descendants(self.root_pid, self.proc):
            for home in self._inner_homes(pid):
                path = self.proc / str(pid) / "root" / home.lstrip("/") / ".codex"
                try:
                    if path.is_dir() and (path / "sessions").is_dir():
                        self._found = (pid, path)
                        self.note = None
                        return path
                except OSError as exc:  # e.g. PermissionError on /proc/<pid>/root
                    errors.append(f"pid {pid}: {exc}")
        if errors:
            self.note = "cannot read the sandboxed Codex home: " + "; ".join(errors[:2])
        return None


class CodexGoalWatcher:
    """Build :class:`Observation` objects for one Codex thread.

    ``home`` is Codex's home directory, or a callable that finds it (it may
    appear only after start-up, as with :class:`SandboxCodexHome`).
    """

    def __init__(self, *, cwd: Path, started_at: float, thread_id: str | None = None,
                 home: "Path | Callable[[], Path | None] | None" = None):
        self.cwd = cwd
        self.started_at = started_at
        self.thread_id = thread_id
        self._home_source = home if home is not None else codex_home()
        self.home: Path | None = self._home_source if isinstance(self._home_source, Path) else None
        self._turns: RolloutTurns | None = None

    @property
    def note(self) -> str | None:
        """Why there is no observation yet (for the log), if known."""
        return getattr(self._home_source, "note", None)

    def _resolve_home(self) -> bool:
        if isinstance(self._home_source, Path):
            return True
        home = self._home_source()
        if home != self.home:
            self.home, self._turns = home, None  # a new place: re-attach
        return home is not None

    def _attach(self) -> bool:
        if not self._resolve_home():
            return False
        if self._turns is not None:
            return True
        if self.thread_id is None:
            self.thread_id = find_new_thread(self.cwd, self.started_at, self.home)
            if self.thread_id is None:
                return False
        path = find_rollout(self.thread_id, self.home)
        if path is None:
            return False
        self._turns = RolloutTurns(path)
        return True

    def observe(self, now: float) -> Observation | None:
        if not self._attach():
            return None
        assert self._turns is not None and self.thread_id is not None
        self._turns.poll()
        readable, status, updated = read_goal(self.thread_id, self.home)
        return Observation(
            now=now, goal_readable=readable, goal_status=status, goal_updated=updated,
            turn_running=self._turns.turn_running, last_turn_event=self._turns.last_event,
        )


# ---------------------------------------------------------------------------
# Supervisor thread
# ---------------------------------------------------------------------------


@dataclass
class InputTracker:
    """Operator keystrokes seen by the launcher's stdin relay."""

    last_at: float | None = None
    draft: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def saw(self, data: bytes, now: float | None = None) -> None:
        """Record a chunk of operator input.

        ``draft`` is a guess at "the composer holds unsent operator text":
        printable keys set it; Enter, Ctrl-C, Ctrl-U and a lone Esc clear it.
        Escape sequences (arrows, function keys, mouse) are ignored.
        """
        import re
        # The terminal itself also writes to stdin: replies to the TUI's
        # queries (cursor position, device attributes, colours: CSI / OSC /
        # DCS strings) and focus events.  Those are not the operator.
        keys = re.sub(rb"\x1b(\[[0-9;?<>=]*[ -/]*[@-~]|O.|[\]P_^][^\x07\x1b]*(\x07|\x1b\\))", b"", data)
        if not keys:
            return
        with self._lock:
            self.last_at = time.time() if now is None else now
            if keys[-1:] in (b"\r", b"\n", b"\x03", b"\x15", b"\x1b"):
                self.draft = False
            elif any(32 <= b < 127 or b >= 0x80 for b in keys):
                self.draft = True


class GoalLoopSupervisor(threading.Thread):
    """Poll the session, decide, and type the decided command into the PTY."""

    def __init__(self, *, watcher: CodexGoalWatcher, config: LoopConfig,
                 write: Callable[[bytes], None], alive: Callable[[], bool],
                 inputs: InputTracker, screen: Callable[[], str] | None = None,
                 log: Callable[[str], None] | None = None, poll: float = 2.0):
        super().__init__(daemon=True, name="codex-goal-loop")
        self.watcher = watcher
        self.config = config
        self.write = write
        self.alive = alive
        self.inputs = inputs
        self.screen = screen
        self.log = log or (lambda _msg: None)
        self.poll = poll
        self.state = LoopState(started_at=watcher.started_at)
        self._halt = threading.Event()

    def stop(self) -> None:
        self._halt.set()

    def _modal(self) -> str | None:
        if self.screen is None:
            return None
        try:
            text = self.screen()
        except Exception:
            return None
        return next((m for m in MODAL_MARKERS if m in text), None)

    def type_command(self, command: str, clear_first: bool) -> None:
        # Type, pause, then Enter: Codex treats a fast burst that ends in Enter
        # as a paste and may keep the text in the composer instead of submitting.
        if clear_first:
            self.write(b"\x15")
            time.sleep(0.3)
        self.write(command.encode())
        time.sleep(0.8)
        self.write(b"\r")

    def run(self) -> None:
        last_reason = None
        last_note = None
        last_home = None
        self.log(f"goal loop on · every {int(self.config.interval)}s")
        while not self._halt.wait(self.poll):
            now = time.time()
            obs = self.watcher.observe(now)
            note = getattr(self.watcher, "note", None)
            if note and note != last_note:
                self.log(f"watcher: {note}")
            last_note = note
            home = getattr(self.watcher, "home", None)
            if home is not None and home != last_home:
                self.log(f"watcher: reading Codex state from {home}")
                last_home = home
            if obs is None:
                obs = Observation(now=now, goal_readable=False)
                if not self.alive():
                    obs.process_alive = False
            obs.process_alive = obs.process_alive and self.alive()
            obs.human_input_at = self.inputs.last_at
            obs.human_draft = self.inputs.draft
            obs.modal = self._modal()
            decision = step(self.state, obs, self.config)
            if decision.action == "nudge" and decision.command:
                self.log(f"nudge #{self.state.nudges}: {decision.command[:60]!r} ({decision.reason})")
                try:
                    self.type_command(decision.command, decision.clear_first)
                except OSError as exc:
                    self.log(f"could not write to the agent terminal: {exc}")
                    return
            else:
                # Log changes only; "next round in 93s" counts as one reason.
                reason = decision.action + decision.reason.split(";")[0]
                if reason != last_reason:
                    self.log(str(decision))
                last_reason = reason
            if decision.action == "stop":
                return
        self.log(f"goal loop off · launcher stopping ({self.state.nudges} nudges)")
