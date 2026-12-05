"""Decision logic and Codex file readers of the Codex goal loop (no Codex needed)."""

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from the_lab import codex_goal_loop as cgl
from the_lab.codex_goal_loop import Decision, LoopConfig, LoopState, Observation, step

T0 = 1_000_000.0


def cfg(**kw):
    base = dict(interval=600.0, objective="do one round", settle=10.0, human_grace=120.0,
                confirm_timeout=45.0, max_failures=3, startup_grace=180.0)
    base.update(kw)
    return LoopConfig(**base)


def obs(t, **kw):
    return Observation(now=T0 + t, **kw)


def run(state, config, t, **kw) -> Decision:
    return step(state, obs(t, **kw), config)


def at(t):
    return T0 + t


# --- waiting -------------------------------------------------------------------

def test_active_goal_is_left_alone():
    s, c = LoopState(started_at=T0), cfg()
    for t in (0, 30, 400, 900):
        d = run(s, c, t, goal_status="active", goal_updated=at(t - 1), last_turn_event=at(t - 1))
        assert d.action == "wait"
    assert s.nudges == 0


def test_running_turn_is_never_interrupted():
    s, c = LoopState(started_at=T0), cfg()
    d = run(s, c, 5000, goal_status="complete", goal_updated=at(10), turn_running=True)
    assert d == Decision("wait", "turn running")


def test_waits_for_settle_after_goal_goes_inactive():
    s, c = LoopState(started_at=T0), cfg()
    d = run(s, c, 700, goal_status="complete", goal_updated=at(695), last_turn_event=at(696))
    assert d.action == "wait" and "settling" in d.reason
    d = run(s, c, 707, goal_status="complete", goal_updated=at(695), last_turn_event=at(696))
    assert d.action == "nudge"


# --- nudging -------------------------------------------------------------------

def test_completed_round_is_resumed_when_interval_is_due():
    s, c = LoopState(started_at=T0), cfg(interval=600)
    d = run(s, c, 120, goal_status="complete", goal_updated=at(100), last_turn_event=at(101))
    assert d.action == "wait" and "next round" in d.reason
    d = run(s, c, 600, goal_status="complete", goal_updated=at(100), last_turn_event=at(101))
    assert d.action == "nudge" and d.command == "/goal resume"
    assert s.last_nudge_at == at(600)


def test_interval_is_start_to_start_like_loop():
    s, c = LoopState(started_at=T0), cfg(interval=600)
    assert run(s, c, 600, goal_status="complete", goal_updated=at(100)).action == "nudge"
    # accepted: goal active again
    assert run(s, c, 602, goal_status="active", goal_updated=at(601)).reason == "resume accepted"
    # the round takes 100 s and completes
    d = run(s, c, 720, goal_status="complete", goal_updated=at(700), last_turn_event=at(701))
    assert d.action == "wait"
    assert run(s, c, 1199, goal_status="complete", goal_updated=at(700)).action == "wait"
    assert run(s, c, 1200, goal_status="complete", goal_updated=at(700)).action == "nudge"


def test_long_round_is_followed_by_a_prompt_next_round():
    s, c = LoopState(started_at=T0), cfg(interval=600)
    # the first round lasted 30 minutes: the missed tick fires once it is idle
    d = run(s, c, 1815, goal_status="complete", goal_updated=at(1800), last_turn_event=at(1801))
    assert d.action == "nudge"


@pytest.mark.parametrize("status", ["blocked", "complete"])
def test_blocked_and_complete_are_resumed(status):
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 700, goal_status=status, goal_updated=at(100)).action == "nudge"


def test_operator_pause_restarts_the_clock():
    s, c = LoopState(started_at=T0), cfg(interval=600)
    # paused by Esc at t=550: not resumed at 600, but 600 s after the pause
    d = run(s, c, 700, goal_status="paused", goal_updated=at(550), human_input_at=at(549))
    assert d.action == "wait"
    assert run(s, c, 1149, goal_status="paused", goal_updated=at(550),
               human_input_at=at(549)).action == "wait"
    assert run(s, c, 1150, goal_status="paused", goal_updated=at(550),
               human_input_at=at(549)).action == "nudge"


def test_usage_limit_backs_off_exponentially():
    s, c = LoopState(started_at=T0), cfg(interval=600, usage_backoff_max=3600)
    assert run(s, c, 700, goal_status="usage_limited", goal_updated=at(650)).action == "wait"
    assert run(s, c, 1250, goal_status="usage_limited", goal_updated=at(650)).action == "nudge"
    # accepted, then limited again right away
    assert run(s, c, 1252, goal_status="active", goal_updated=at(1251)).action == "wait"
    # second strike: backoff 1200 s from the new limit
    assert run(s, c, 2200, goal_status="usage_limited", goal_updated=at(1260)).action == "wait"
    assert run(s, c, 2460, goal_status="usage_limited", goal_updated=at(1260)).action == "nudge"


def test_app_server_status_spelling_is_accepted():
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 700, goal_status="usageLimited", goal_updated=at(100)).action == "nudge"


def test_sets_goal_when_model_did_not_create_one():
    s, c = LoopState(started_at=T0), cfg(startup_grace=180)
    assert run(s, c, 60, goal_status=None).reason.startswith("waiting for the agent")
    assert run(s, c, 200, goal_status=None, turn_running=True).action == "wait"
    d = run(s, c, 210, goal_status=None, last_turn_event=at(205))
    assert d.action == "nudge" and d.command == "/goal do one round"
    assert run(s, c, 215, goal_status="active", goal_updated=at(212)).reason == "set accepted"


def test_stalled_active_goal_is_nudged_once():
    s, c = LoopState(started_at=T0), cfg(interval=60, stalled_active_after=600)
    assert run(s, c, 500, goal_status="active", goal_updated=at(10), last_turn_event=at(10)).action == "wait"
    d = run(s, c, 700, goal_status="active", goal_updated=at(10), last_turn_event=at(10))
    assert d.action == "nudge" and d.command == "/goal resume"
    # no effect (still idle, nothing changed) → failure, but not a second stalled nudge
    assert run(s, c, 760, goal_status="active", goal_updated=at(10), last_turn_event=at(10)).action == "wait"
    assert s.failures == 1


# --- guards --------------------------------------------------------------------

def test_operator_typing_defers_the_nudge():
    s, c = LoopState(started_at=T0), cfg(human_grace=120)
    d = run(s, c, 700, goal_status="complete", goal_updated=at(100), human_input_at=at(650))
    assert d == Decision("wait", "operator typed recently")
    assert run(s, c, 771, goal_status="complete", goal_updated=at(100),
               human_input_at=at(650)).action == "nudge"


def test_operator_draft_defers_the_nudge():
    s, c = LoopState(started_at=T0), cfg()
    d = run(s, c, 7000, goal_status="complete", goal_updated=at(100), human_input_at=at(10),
            human_draft=True)
    assert d.reason == "operator draft in the composer"


def test_modal_defers_the_nudge():
    s, c = LoopState(started_at=T0), cfg()
    d = run(s, c, 7000, goal_status="paused", goal_updated=at(100), modal="Resume paused goal?")
    assert d.action == "wait" and "modal" in d.reason


# --- stopping ------------------------------------------------------------------

def test_cleared_goal_stops_the_loop():
    s, c = LoopState(started_at=T0), cfg()
    run(s, c, 10, goal_status="active", goal_updated=at(5))
    d = run(s, c, 20, goal_status=None)
    assert d.action == "stop" and "cleared" in d.reason
    assert run(s, c, 2000, goal_status="complete", goal_updated=at(100)).action == "stop"


def test_agent_exit_stops_the_loop():
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 10, process_alive=False).action == "stop"


def test_budget_limited_stops_the_loop():
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 700, goal_status="budget_limited", goal_updated=at(100)).action == "stop"


def test_unaccepted_nudges_retry_with_ctrl_u_then_stop():
    s, c = LoopState(started_at=T0), cfg(interval=600, max_failures=3, confirm_timeout=45)
    same = dict(goal_status="complete", goal_updated=at(100), last_turn_event=at(100))
    assert run(s, c, 600, **same).action == "nudge"
    assert run(s, c, 620, **same).reason == "waiting for resume to take effect"
    assert run(s, c, 646, **same).reason == "retry backoff"   # failure 1, 30 s backoff
    d = run(s, c, 677, **same)
    assert d.action == "nudge" and d.clear_first            # stale text may be in the composer
    run(s, c, 723, **same)                                   # failure 2, 60 s backoff
    assert run(s, c, 760, **same).reason == "retry backoff"
    assert run(s, c, 784, **same).action == "nudge"
    d = run(s, c, 830, **same)                               # failure 3 → stop
    assert d.action == "stop" and "no effect" in d.reason


def test_nudge_counts_as_accepted_when_round_already_finished():
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 600, goal_status="complete", goal_updated=at(100)).action == "nudge"
    # By the next poll the quick round already re-completed the goal.
    d = run(s, c, 640, goal_status="complete", goal_updated=at(630), last_turn_event=at(631))
    assert d.reason == "resume accepted" and s.failures == 0


def test_unreadable_goal_state_waits():
    s, c = LoopState(started_at=T0), cfg()
    assert run(s, c, 9000, goal_readable=False).reason == "goal state unreadable"


# --- helpers -------------------------------------------------------------------

@pytest.mark.parametrize("text,seconds", [("30s", 30), ("15m", 900), ("2h", 7200), ("1d", 86400),
                                          ("bogus", 900), (None, 900)])
def test_parse_interval(text, seconds):
    assert cgl.parse_interval(text) == seconds


def test_input_tracker_draft_heuristic():
    it = cgl.InputTracker()
    it.saw(b"hel", now=1)
    assert it.draft and it.last_at == 1
    it.saw(b"\x1b[A", now=2)        # arrow key: still a draft
    assert it.draft
    it.saw(b"lo\r", now=3)
    assert not it.draft
    it.saw(b"\x1b[B", now=4)        # arrows alone do not create a draft
    assert not it.draft
    it.saw(b"x", now=5)
    it.saw(b"\x15", now=6)          # Ctrl-U clears the line
    assert not it.draft and it.last_at == 6


def test_terminal_replies_are_not_operator_input():
    it = cgl.InputTracker()
    # cursor position report, device attributes, OSC colour reply (BEL and ST), focus in
    for reply in (b"\x1b[12;1R", b"\x1b[?62;22c", b"\x1b]11;rgb:0000/0000/0000\x07",
                  b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\", b"\x1b[I", b"\x1bP>|tmux 3.4\x1b\\"):
        it.saw(reply, now=1)
    assert it.last_at is None and not it.draft
    it.saw(b"\x1b", now=2)          # a lone Esc is the operator interrupting
    assert it.last_at == 2 and not it.draft


def test_prompts_mention_create_goal_and_interval():
    objective = cgl.goal_objective("15m", "get_instructions()")
    assert "15m" in objective and "get_instructions()" in objective
    assert "create_goal" in cgl.initial_prompt(objective)


# --- Codex files ---------------------------------------------------------------

def _make_goals_db(home: Path, rows):
    db = home / "goals_1.sqlite"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY, goal_id TEXT,
        objective TEXT, status TEXT, token_budget INTEGER, tokens_used INTEGER,
        time_used_seconds INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)""")
    for tid, status, updated_ms in rows:
        con.execute("INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?,?)",
                    (tid, "g", "obj", status, None, 0, 0, 0, updated_ms))
    con.commit()
    con.close()


def test_read_goal(tmp_path):
    _make_goals_db(tmp_path, [("t1", "paused", 1_796_424_680_887)])
    assert cgl.read_goal("t1", tmp_path) == (True, "paused", 1_796_424_680.887)
    assert cgl.read_goal("t2", tmp_path) == (True, None, None)
    assert cgl.read_goal("t1", tmp_path / "missing")[0] is False


def test_newest_goals_db_generation_wins(tmp_path):
    _make_goals_db(tmp_path, [("t1", "paused", 1000)])
    (tmp_path / "goals_2.sqlite").write_bytes((tmp_path / "goals_1.sqlite").read_bytes())
    con = sqlite3.connect(tmp_path / "goals_2.sqlite")
    con.execute("UPDATE thread_goals SET status='complete'")
    con.commit()
    con.close()
    assert cgl.read_goal("t1", tmp_path)[1] == "complete"


def _event(ts, payload):
    return json.dumps({"timestamp": ts, "type": "event_msg", "payload": payload})


def _write_rollout(home, tid, cwd, lines):
    d = home / "sessions" / "2026" / "12" / "04"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"rollout-2026-12-04T22-49-09-{tid}.jsonl"
    meta = json.dumps({"timestamp": "2026-12-04T22:49:10.226Z", "type": "session_meta",
                       "payload": {"id": tid, "cwd": str(cwd)}})
    path.write_text("\n".join([meta, *lines]) + "\n")
    return path


def test_rollout_turn_tracking(tmp_path):
    path = _write_rollout(tmp_path, "t1", tmp_path, [
        _event("2026-12-04T22:49:10.227Z", {"type": "task_started", "turn_id": "a"}),
    ])
    turns = cgl.RolloutTurns(path)
    turns.poll()
    assert turns.turn_running
    with path.open("a") as fh:
        fh.write(_event("2026-12-04T22:49:23.817Z", {"type": "task_complete", "turn_id": "a"}) + "\n")
        fh.write(_event("2026-12-04T22:49:40.157Z", {"type": "thread_goal_updated",
                                                       "goal": {"status": "active"}}) + "\n")
        fh.write('{"timestamp": "2026-12-04T22:49:40.234Z", "type": "event_msg", "payl')  # partial
    turns.poll()
    assert not turns.turn_running
    assert turns.last_goal_event == {"status": "active"}
    with path.open("a") as fh:
        fh.write('oad": {"type": "task_started", "turn_id": "b"}}\n')
    turns.poll()
    assert turns.turn_running
    with path.open("a") as fh:
        fh.write(_event("2026-12-04T22:50:46.188Z", {"type": "turn_aborted", "reason": "interrupted"}) + "\n")
    turns.poll()
    assert not turns.turn_running


def test_watcher_finds_new_thread_by_cwd(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _write_rollout(tmp_path, "other", tmp_path, [])
    _write_rollout(tmp_path, "mine", wt, [
        _event("2026-12-04T22:49:10.227Z", {"type": "task_started"}),
        _event("2026-12-04T22:49:23.817Z", {"type": "task_complete"}),
    ])
    _make_goals_db(tmp_path, [("mine", "complete", 1_796_424_561_067)])
    w = cgl.CodexGoalWatcher(cwd=wt, started_at=time.time() - 60, home=tmp_path)
    o = w.observe(time.time())
    assert w.thread_id == "mine"
    assert o.goal_status == "complete" and not o.turn_running
    assert o.last_turn_event == pytest.approx(cgl._parse_ts("2026-12-04T22:49:23.817Z"))


def test_watcher_returns_none_until_session_exists(tmp_path):
    w = cgl.CodexGoalWatcher(cwd=tmp_path, started_at=time.time(), home=tmp_path)
    assert w.observe(time.time()) is None


# --- supervisor thread with a fake terminal ------------------------------------

class FakeWatcher:
    def __init__(self):
        self.started_at = time.time() - 1000
        self.status = "complete"
        self.updated = time.time() - 500

    def observe(self, now):
        return Observation(now=now, goal_status=self.status, goal_updated=self.updated,
                           last_turn_event=self.updated)


def test_supervisor_types_resume_then_enter():
    written, logs = [], []
    watcher = FakeWatcher()

    def write(data):
        written.append(data)
        if data == b"\r":
            watcher.status, watcher.updated = "active", time.time()

    sup = cgl.GoalLoopSupervisor(
        watcher=watcher, config=LoopConfig(interval=1, settle=0, human_grace=0),
        write=write, alive=lambda: True, inputs=cgl.InputTracker(), log=logs.append, poll=0.05)
    sup.type_command = lambda cmd, clear: (write(cmd.encode()), write(b"\r"))
    sup.start()
    deadline = time.time() + 5
    while time.time() < deadline and b"\r" not in written:
        time.sleep(0.05)
    sup.stop()
    sup.join(2)
    assert written[:2] == [b"/goal resume", b"\r"]
    assert any("nudge #1" in line for line in logs)


def test_supervisor_does_not_type_into_a_modal():
    written = []
    sup = cgl.GoalLoopSupervisor(
        watcher=FakeWatcher(), config=LoopConfig(interval=1, settle=0, human_grace=0),
        write=written.append, alive=lambda: True, inputs=cgl.InputTracker(),
        screen=lambda: "  Resume paused goal?\n  1. Resume goal", poll=0.05)
    sup.start()
    time.sleep(0.4)
    sup.stop()
    sup.join(2)
    assert written == []


# --- sandboxed Codex: private home reached through /proc -------------------------

def _fake_proc(tmp_path, tree, homes):
    """Build a fake /proc: tree = {pid: ppid}, homes = {pid: in-sandbox HOME}."""
    proc = tmp_path / "proc"
    for pid, ppid in tree.items():
        d = proc / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(f"{pid} (x y) S {ppid} 1 1 0\n")
        env = b"PATH=/usr/bin\0"
        if pid in homes:
            env += b"HOME=" + homes[pid].encode() + b"\0"
        (d / "environ").write_bytes(env)
    return proc


def test_descendants_deepest_first(tmp_path):
    proc = _fake_proc(tmp_path, {10: 1, 11: 10, 12: 11, 13: 10, 99: 1}, {})
    order = cgl.descendants(10, proc)
    assert set(order) == {11, 12, 13} and order[0] == 12


def test_sandbox_home_found_through_proc_root(tmp_path):
    proc = _fake_proc(tmp_path, {10: 1, 11: 10, 12: 11}, {12: "/tmp/_lab_agent_home_x"})
    root = proc / "12" / "root"           # stands in for the magic link into the sandbox
    (root / "tmp/_lab_agent_home_x/.codex/sessions").mkdir(parents=True)
    loc = cgl.SandboxCodexHome(10, proc=proc)
    assert loc() == root / "tmp/_lab_agent_home_x/.codex"
    assert loc.note is None
    assert loc() == root / "tmp/_lab_agent_home_x/.codex"   # cached


def test_sandbox_home_prefers_breadcrumb_but_survives_a_stale_one(tmp_path):
    proc = _fake_proc(tmp_path, {10: 1, 12: 10}, {12: "/tmp/_lab_agent_home_new"})
    (proc / "12/root/tmp/_lab_agent_home_new/.codex/sessions").mkdir(parents=True)
    crumb = tmp_path / "claude_home"
    crumb.write_text("/tmp/_lab_agent_home_old\n")   # from an earlier launch of the agent
    loc = cgl.SandboxCodexHome(10, breadcrumb=crumb, proc=proc)
    assert loc() == proc / "12/root/tmp/_lab_agent_home_new/.codex"


def test_sandbox_home_waits_until_codex_is_up(tmp_path):
    proc = _fake_proc(tmp_path, {10: 1}, {})
    loc = cgl.SandboxCodexHome(10, proc=proc)
    assert loc() is None and "waiting" in loc.note


def test_watcher_follows_a_home_locator(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    home = tmp_path / "inner" / ".codex"
    found = {"home": None}
    w = cgl.CodexGoalWatcher(cwd=wt, started_at=time.time() - 60, home=lambda: found["home"])
    assert w.observe(time.time()) is None
    _write_rollout(home, "t9", wt, [_event("2026-12-05T01:23:00.000Z", {"type": "task_started"})])
    _make_goals_db(home, [("t9", "active", 1_796_433_785_556)])
    found["home"] = home
    o = w.observe(time.time())
    assert w.thread_id == "t9" and o.goal_status == "active" and o.turn_running


def test_read_goal_snapshot_reads_wal_database(tmp_path, monkeypatch):
    """A WAL-mode database (Codex 0.174) behind a /proc path is read from a copy."""
    db = tmp_path / "goals_1.sqlite"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY, status TEXT, updated_at_ms INTEGER)")
    con.execute("INSERT INTO thread_goals VALUES ('t1', 'complete', 5000)")
    con.commit()                      # stays in the WAL while this connection is open
    assert (tmp_path / "goals_1.sqlite-wal").exists()
    seen = []
    real = cgl._query_goal_snapshot

    def spy(path, tid):
        seen.append(path)
        return real(path, tid)

    monkeypatch.setattr(cgl, "_query_goal_snapshot", spy)
    monkeypatch.setattr(cgl, "_goals_db", lambda home: db)
    assert cgl._needs_snapshot(Path("/proc/42/root/tmp/h/.codex/goals_1.sqlite"))
    assert not cgl._needs_snapshot(db)
    monkeypatch.setattr(cgl, "_needs_snapshot", lambda path: True)  # the real trigger is /proc/…
    assert cgl.read_goal("t1", tmp_path) == (True, "complete", 5.0)
    assert seen == [db]
    con.close()
