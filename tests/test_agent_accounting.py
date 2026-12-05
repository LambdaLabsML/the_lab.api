"""Per-agent cost accounting: sandboxed Codex ledgers, prices, Claude transcripts."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from the_lab.app_services import bindings
from the_lab import codex_usage as usage
from the_lab.routes import agents as routes


def _codex_counter(inp, cached, out, reasoning=0):
    return {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_output_tokens": reasoning, "cache_write_input_tokens": 0, "total_tokens": inp + out}


class SandboxCodexLedgerTests(unittest.TestCase):
    """The launcher copies a sandboxed Codex's counters; the server prices them."""

    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.host_home = root / "host-codex"; self.host_home.mkdir()  # empty: nothing visible on the host
        self.sandbox_home = root / "sandbox" / ".codex"
        self.worktree = root / "lab" / ".the_lab" / "agents" / "crisp_falcon"; self.worktree.mkdir(parents=True)
        self.ledger = self.worktree / ".the_lab" / "agents" / "crisp_falcon" / usage.LEDGER_NAME
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.host_home)}); env.start(); self.addCleanup(env.stop)
        usage._files.clear(); usage._discovery.clear(); usage._meta_cache.clear()

    def rollout(self, sid, cwd, events, model="gpt-6.2-sol", mtime=None, last_prompt=50_000):
        day = self.sandbox_home / "sessions" / "2026" / "12" / "05"; day.mkdir(parents=True, exist_ok=True)
        path = day / f"rollout-2026-12-05T07-17-40-{sid}.jsonl"
        # A real session_meta line carries the base instructions: far over 64 KiB.
        meta = {"type": "session_meta", "timestamp": "2026-12-05T07:17:40Z",
                "payload": {"id": sid, "cwd": str(cwd), "base_instructions": {"text": "x" * 200_000}}}
        lines = [meta, {"type": "turn_context", "payload": {"model": model, "effort": "high"}}]
        lines += [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": c,
                   "last_token_usage": {"input_tokens": last_prompt}}}} for c in events]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_server_prices_a_sandboxed_codex_from_the_launcher_ledger(self):
        launched = time.time() - 60
        self.rollout("s-1", self.worktree, [_codex_counter(1_000_000, 900_000, 10_000, 4_000)])
        self.rollout("old", self.worktree, [_codex_counter(5, 0, 5)], mtime=launched - 3600)  # copied, older
        self.rollout("other", self.worktree.parent / "someone_else", [_codex_counter(7, 0, 7)])
        self.assertIsNone(usage._sample(str(self.worktree))["cost_usd"], "nothing visible on the host side")

        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), launched, self.ledger)
        saved = json.loads(self.ledger.read_text())
        self.assertEqual(list(saved["sessions"]), ["s-1"])
        self.assertNotIn("x" * 100, self.ledger.read_text(), "only numbers and model names are copied")

        result = usage._sample(str(self.worktree))
        self.assertEqual(result["input_tokens"], 1_000_000)
        self.assertEqual(result["cached_input_tokens"], 900_000)
        self.assertEqual(result["reasoning_output_tokens"], 4_000)
        # gpt-6.2-sol: $2 input, $0.10 cached input, $10 output per million.
        self.assertAlmostEqual(result["cost_usd"], (100_000 * 2 + 900_000 * .1 + 10_000 * 10) / 1e6)
        self.assertEqual(result["cost_status"], "ready")
        self.assertEqual(result["sources"], {"host": 0, "sandbox": 1})
        self.assertTrue(result["cost_estimated"])

    def test_totals_survive_the_sandbox_ending_a_restart_and_a_resumed_launch(self):
        first = time.time() - 600
        self.rollout("s-1", self.worktree, [_codex_counter(1000, 800, 100)])
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), first, self.ledger)
        # Sandbox gone (tmpfs), lab server restarted (no in-memory state).
        for path in self.sandbox_home.rglob("*.jsonl"):
            path.unlink()
        usage._files.clear(); usage._samples.clear()
        self.assertEqual(usage._sample(str(self.worktree))["input_tokens"], 1000)
        # The agent is resumed: a new sandbox, a new Codex session, same ledger.
        self.rollout("s-2", self.worktree, [_codex_counter(3000, 2000, 300)])
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), time.time() - 5, self.ledger)
        result = usage._sample(str(self.worktree))
        self.assertEqual(result["input_tokens"], 4000)
        self.assertEqual(result["sessions"], 2)

    def test_a_reading_never_goes_backwards(self):
        self.rollout("s-1", self.worktree, [_codex_counter(5000, 0, 50)])
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), None, self.ledger)
        usage._files.clear()
        self.rollout("s-1", self.worktree, [_codex_counter(10, 0, 1)])  # e.g. a truncated copy
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), None, self.ledger)
        self.assertEqual(usage._sample(str(self.worktree))["input_tokens"], 5000)

    def test_unknown_model_counts_tokens_and_says_price_unknown(self):
        self.rollout("s-1", self.worktree, [_codex_counter(1000, 0, 10)], model="gpt-9-future")
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), None, self.ledger)
        result = usage._sample(str(self.worktree))
        self.assertEqual(result["input_tokens"], 1000)
        self.assertIsNone(result["cost_usd"])
        self.assertEqual(result["cost_status"], "price_unknown")
        self.assertEqual(result["unpriced_models"], ["gpt-9-future"])

    def test_long_context_uplift_is_decided_when_pricing(self):
        self.rollout("s-1", self.worktree, [_codex_counter(300_000, 0, 1000)], last_prompt=300_000)
        usage.record_sandbox_usage(self.sandbox_home, str(self.worktree), None, self.ledger)
        bucket = json.loads(self.ledger.read_text())["sessions"]["s-1"]["by_model"][0]
        self.assertTrue(bucket["long_context"])
        # gpt-6.2-sol above 272K: $4 input, $15 output.
        self.assertAlmostEqual(usage._sample(str(self.worktree))["cost_usd"], (300_000 * 4 + 1000 * 15) / 1e6)

    def test_recorder_thread_logs_once_and_takes_a_last_reading_on_stop(self):
        self.rollout("s-1", self.worktree, [_codex_counter(1000, 0, 10)])
        homes = [None, self.sandbox_home]
        logs = []
        recorder = usage.SandboxUsageRecorder(locate=lambda: homes[-1], worktree=str(self.worktree),
                                              since=time.time() - 60, ledger=self.ledger, interval=60, log=logs.append)
        self.assertTrue(recorder.record_once())
        self.assertTrue(recorder.record_once())
        self.assertEqual(len(logs), 1)
        self.assertIn("recording Codex token counts", logs[0])
        homes.append(None)  # sandbox gone: stop() must not fail
        recorder.stop()
        self.assertEqual(json.loads(self.ledger.read_text())["sessions"]["s-1"]["totals"]["input_tokens"], 1000)

    def test_recorder_survives_errors(self):
        def broken():
            raise PermissionError("no /proc access")
        logs = []
        recorder = usage.SandboxUsageRecorder(locate=broken, worktree=str(self.worktree), since=0,
                                              ledger=self.ledger, log=logs.append)
        self.assertFalse(recorder.record_once()); self.assertFalse(recorder.record_once())
        self.assertEqual(len(logs), 1)
        self.assertIn("PermissionError", logs[0])

    def test_proc_style_home_path_is_found_by_the_existing_locator(self):
        """The recorder takes the goal loop's SandboxCodexHome unchanged."""
        from the_lab import codex_goal_loop as cgl
        proc = Path(self.tmp.name) / "proc"
        inner = proc / "20" / "root" / "tmp" / "_lab_agent_home_x" / ".codex" / "sessions"
        inner.mkdir(parents=True)
        for pid, ppid in (("10", "1"), ("20", "10")):
            (proc / pid).mkdir(exist_ok=True)
            (proc / pid / "stat").write_text(f"{pid} (x) S {ppid} 0 0")
        (proc / "20" / "environ").write_bytes(b"HOME=/tmp/_lab_agent_home_x\0")
        locate = cgl.SandboxCodexHome(10, proc=proc)
        self.assertEqual(locate(), inner.parent)

    def test_recorder_never_opens_or_follows_login_files(self):
        """With the login fix the private home's auth.json is a link to the real
        file; the recorder must not open, copy or follow it (nor .credentials.json)."""
        import sys
        real = Path(self.tmp.name) / "real-home"; (real / ".codex").mkdir(parents=True); (real / ".claude").mkdir()
        (real / ".codex" / "auth.json").write_text("{}"); (real / ".claude" / ".credentials.json").write_text("{}")
        self.rollout("s-1", self.worktree, [_codex_counter(1000, 0, 10)])
        (self.sandbox_home / "auth.json").symlink_to(real / ".codex" / "auth.json")
        (self.sandbox_home.parent / ".claude").mkdir()
        (self.sandbox_home.parent / ".claude" / ".credentials.json").symlink_to(real / ".claude" / ".credentials.json")
        opened = []
        watching = [True]
        def hook(event, args):
            if watching[0] and event in ("open", "os.symlink", "shutil.copyfile") and args:
                opened.append(str(args[0]))
        sys.addaudithook(hook)  # cannot be removed; switched off below
        try:
            recorder = usage.SandboxUsageRecorder(locate=lambda: self.sandbox_home, worktree=str(self.worktree),
                                                  since=0, ledger=self.ledger)
            self.assertTrue(recorder.record_once())
            usage._sample(str(self.worktree))
        finally:
            watching[0] = False
        self.assertTrue(any(name.endswith(".jsonl") for name in opened), "the hook saw the rollout reads")
        self.assertEqual([name for name in opened if "auth" in name or "credentials" in name], [])
        self.assertTrue((self.sandbox_home / "auth.json").is_symlink())

    def test_locator_never_takes_the_launchers_own_home_from_an_outer_process(self):
        """Seen live: asked before the guest was up, the locator returned
        /proc/<rootlesskit>/root/home/<user>/.codex (the real home) and kept it."""
        from the_lab import codex_goal_loop as cgl
        proc = Path(self.tmp.name) / "proc"
        (proc / "10").mkdir(parents=True)
        (proc / "10" / "stat").write_text("10 (rootlesskit) S 1 0 0")
        (proc / "10" / "environ").write_bytes(b"HOME=/home/ubuntu\0")
        (proc / "10" / "root" / "home" / "ubuntu" / ".codex" / "sessions").mkdir(parents=True)
        locate = cgl.SandboxCodexHome(1, proc=proc, host_home="/home/ubuntu")
        self.assertIsNone(locate())
        # The guest comes up with its private home: that one is taken.
        (proc / "11").mkdir()
        (proc / "11" / "stat").write_text("11 (python) S 10 0 0")
        (proc / "11" / "environ").write_bytes(b"HOME=/tmp/_lab_agent_home_y\0")
        inner = proc / "11" / "root" / "tmp" / "_lab_agent_home_y" / ".codex"
        (inner / "sessions").mkdir(parents=True)
        self.assertEqual(locate(), inner)


class ClaudeTranscriptCostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        routes._session_parse_cache.clear()

    def message(self, mid, model="claude-opus-5-5", **usage_fields):
        return {"type": "assistant", "timestamp": "2026-12-05T00:00:00Z",
                "message": {"id": mid, "model": model, "usage": usage_fields}}

    def write(self, name, entries):
        path = self.dir / name; path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))

    def test_one_hour_cache_writes_bill_at_twice_input(self):
        self.write("s.jsonl", [self.message("m1", cache_creation_input_tokens=1_000_000,
                                            cache_creation={"ephemeral_1h_input_tokens": 600_000,
                                                            "ephemeral_5m_input_tokens": 400_000})])
        totals = routes._parse_jsonl_dir(self.dir)["totals"]
        # Opus 5.5 input $4: 1h writes $8, 5m writes $5 per million.
        self.assertAlmostEqual(totals["cost_usd"], .6 * 8 + .4 * 5)
        self.assertEqual(totals["cache_creation_1h_tokens"], 600_000)

    def test_subagent_transcripts_count_with_their_own_model(self):
        self.write("abc.jsonl", [self.message("m1", output_tokens=1_000_000)])
        self.write("abc/subagents/agent-1.jsonl", [self.message("h1", model="claude-haiku-5-5", output_tokens=1_000_000)])
        result = routes._parse_jsonl_dir(self.dir)
        self.assertAlmostEqual(result["totals"]["cost_usd"], 20 + .5)
        self.assertEqual([s["session_id"] for s in result["sessions"]], ["abc"])
        self.assertEqual(result["totals"]["models"], ["claude-haiku-5-5", "claude-opus-5-5"])

    def test_haiku_long_prompt_card(self):
        self.write("s.jsonl", [self.message("m1", model="claude-haiku-5-5", input_tokens=50_000,
                                            cache_read_input_tokens=100_000, output_tokens=1000)])
        # Prompt 150K > 100K: $0.50 input, $0.05 cache read, $2.50 output.
        self.assertAlmostEqual(routes._parse_jsonl_dir(self.dir)["totals"]["cost_usd"],
                               (50_000 * .5 + 100_000 * .05 + 1000 * 2.5) / 1e6, places=6)

    def test_unknown_model_is_counted_but_not_priced_as_another_model(self):
        self.write("s.jsonl", [self.message("m1", output_tokens=1000),
                               self.message("m2", model="claude-new-9", output_tokens=1000),
                               self.message("syn", model="<synthetic>")])
        totals = routes._parse_jsonl_dir(self.dir)["totals"]
        self.assertEqual(totals["output_tokens"], 2000)
        self.assertIsNone(totals["cost_usd"])
        self.assertFalse(totals["cost_complete"])
        self.assertEqual(totals["unpriced_models"], ["claude-new-9"])

    def test_message_copied_into_a_second_session_file_counts_once(self):
        shared = self.message("m1", output_tokens=1_000_000)
        self.write("old.jsonl", [shared])
        self.write("fork.jsonl", [shared, self.message("m2", output_tokens=1_000_000)])
        totals = routes._parse_jsonl_dir(self.dir)["totals"]
        self.assertEqual(totals["output_tokens"], 2_000_000)
        self.assertAlmostEqual(totals["cost_usd"], 40.0)

    def test_usage_iterations_are_summed(self):
        self.write("s.jsonl", [self.message("m1", output_tokens=100, iterations=[
            {"type": "compaction", "input_tokens": 1_000_000, "output_tokens": 0},
            {"type": "message", "input_tokens": 0, "output_tokens": 100}])])
        totals = routes._parse_jsonl_dir(self.dir)["totals"]
        self.assertEqual(totals["input_tokens"], 1_000_000)
        self.assertAlmostEqual(totals["cost_usd"], 4 + 100 * 20 / 1e6)

    def test_fast_mode_doubles_supported_models(self):
        self.write("s.jsonl", [self.message("m1", output_tokens=1_000_000, speed="fast")])
        self.assertAlmostEqual(routes._parse_jsonl_dir(self.dir)["totals"]["cost_usd"], 40.0)


class AgentCostRecordTests(unittest.TestCase):
    def run_costs(self, repo, agent, codex=None, claude_dir=None):
        with bindings.override(repo_dir=repo), \
             patch.object(routes.agents_mod, "list_agents", return_value=[agent]), \
             patch.object(routes.agents_mod, "list_past_agents", return_value=[]), \
             patch.object(routes, "_find_agent_project_dir", return_value=claude_dir), \
             patch.object(routes.codex_usage, "usage_snapshot", return_value=codex):
            return routes.get_agent_costs().get(agent["agent_id"])

    def test_claude_record_counts_all_prompt_tokens_and_is_flagged_as_estimate(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp); project = repo / "proj"; project.mkdir()
            routes._session_parse_cache.clear()
            (project / "s.jsonl").write_text(json.dumps({"type": "assistant", "message": {
                "id": "m1", "model": "claude-opus-5-5", "usage": {
                    "input_tokens": 10, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 1000}, "output_tokens": 500}}}) + "\n")
            agent = {"agent_id": "spry_mole", "worktree": str(repo / "wt"), "created_at": "2026-12-01T00:00:00Z"}
            record = self.run_costs(repo, agent, claude_dir=project)
            reading = record["readings"][-1]
            self.assertEqual(reading["inTok"], 10 + 1_000_000 + 1000)
            self.assertEqual(record["cachedInTok"], 1_000_000)
            self.assertEqual(record["provider"], "claude")
            self.assertTrue(record["cost_estimated"])
            self.assertEqual(record["cost_status"], "ready")
            self.assertAlmostEqual(reading["cost"], (10 * 4 + 1_000_000 * .2 + 1000 * 8 + 500 * 20) / 1e6)

    def test_codex_entry_leaves_loading_when_no_session_is_found(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            agent = {"agent_id": "misty_swan", "worktree": str(repo / "wt"), "created_at": "2026-12-05T00:00:00Z"}
            loading = {"provider": "codex", "cost_status": "loading", "cost_usd": None,
                       "input_tokens": 0, "output_tokens": 0, "cost_estimated": True}
            self.assertEqual(self.run_costs(repo, agent, codex=loading)["cost_status"], "loading")
            self.assertEqual(self.run_costs(repo, agent, codex=None)["cost_status"], "no_usage")

    def test_codex_price_unknown_is_reported_with_tokens(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            agent = {"agent_id": "crisp_falcon", "worktree": str(repo / "wt"), "created_at": "2026-12-05T00:00:00Z"}
            sample = {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 10, "cost_usd": None,
                      "cost_complete": False, "models": ["gpt-9"], "unpriced_models": ["gpt-9"], "sessions": 1}
            record = self.run_costs(repo, agent, codex=sample)
            self.assertEqual(record["cost_status"], "price_unknown")
            self.assertIsNone(record["readings"][-1]["cost"])
            self.assertEqual(record["readings"][-1]["inTok"], 1000)
            self.assertEqual(record["unpriced_models"], ["gpt-9"])


class StoppedCodexAgentFinalCostTests(unittest.TestCase):
    """A stopped Codex agent's final record comes from a sample taken at the stop."""

    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "lab"; self.repo.mkdir()
        self.worktree = root / "wt" / "quiet_otter"; self.worktree.mkdir(parents=True)
        self.home = root / "codex"  # no state DB: sessions are found by their recorded cwd
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.home)}); env.start(); self.addCleanup(env.stop)
        usage._files.clear(); usage._discovery.clear(); usage._meta_cache.clear(); usage._samples.clear()
        self.agent = {"agent_id": "quiet_otter", "worktree": str(self.worktree), "created_at": "2026-12-05T19:00:00Z"}

    def rollout(self, *counters):
        day = self.home / "sessions" / "2026" / "12" / "05"; day.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "session_meta", "timestamp": "2026-12-05T19:00:00Z",
                  "payload": {"id": "s-1", "cwd": str(self.worktree)}},
                 {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}]
        lines += [{"type": "event_msg", "payload": {"type": "token_count", "info": {
                   "total_token_usage": c, "last_token_usage": {"input_tokens": 50_000}}}} for c in counters]
        (day / "rollout-2026-12-05T19-00-00-s-1.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))

    def poll(self, live):
        with bindings.override(repo_dir=self.repo), \
             patch.object(routes.agents_mod, "list_agents", return_value=[self.agent] if live else []), \
             patch.object(routes.agents_mod, "list_past_agents",
                          return_value=[] if live else [{**self.agent, "completed_at": "2026-12-05T21:12:00Z"}]), \
             patch.object(routes, "_find_agent_project_dir", return_value=None):
            return routes.get_agent_costs()["quiet_otter"]

    def test_final_record_counts_usage_after_the_last_live_poll(self):
        self.rollout(_codex_counter(1_000_000, 0, 10_000))
        self.assertEqual(self.poll(live=True)["cost_status"], "loading")  # first poll queues a background sample
        usage._samples[str(self.worktree.resolve())]["future"].result(timeout=10)
        live = self.poll(live=True)
        self.assertTrue(live["live"])
        self.assertEqual(live["readings"][-1]["inTok"], 1_000_000)
        # The agent keeps working after that poll, then stops (within the 20 s refresh interval).
        self.rollout(_codex_counter(1_000_000, 0, 10_000), _codex_counter(3_000_000, 0, 30_000))
        final = self.poll(live=False)
        self.assertFalse(final["live"])
        self.assertNotIn("readings", final)
        self.assertEqual(final["inTok"], 3_000_000)
        self.assertEqual(final["outTok"], 30_000)
        self.assertAlmostEqual(final["cost"], (3_000_000 * 2 + 30_000 * 10) / 1e6)  # gpt-6.2-sol
        self.assertEqual(self.poll(live=False), final, "finalised once; later polls keep the record")

    def test_sample_now_is_cached_and_no_session_means_no_codex_usage(self):
        self.assertIsNone(usage.sample_now(str(self.worktree)))
        self.rollout(_codex_counter(1000, 0, 10))
        self.assertEqual(usage.sample_now(str(self.worktree))["input_tokens"], 1000)
        self.assertEqual(usage.usage_snapshot(str(self.worktree))["input_tokens"], 1000, "stored as the cached sample")


if __name__ == "__main__":
    unittest.main()
