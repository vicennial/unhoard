"""Tests for pending-first error retries and opt-in auto-launch after enrichment."""
from __future__ import annotations

import contextlib
import helpers
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unhoard import config, enrich, queue, store
from unhoard.launch import AutoLauncher
from unhoard.launch.omnigent import OmnigentLauncher


class _FakeLauncher:
    def __init__(self, running: int | None = 0):
        self.running = running
        self.calls: list[dict] = []

    def running_sessions_count(self) -> int | None:
        return self.running

    def __call__(self, card: dict, note: str = "") -> dict:
        self.calls.append(card)
        return {"ref": f"sess-{len(self.calls)}", "status": "started", "target": "omnigent"}


class PendingFirstAndAutoLaunchTests(unittest.TestCase):
    def _seed_db(self, td: Path):
        paths = config.Paths(td / "data", td / "config.toml")
        db = store.connect(paths)
        cfg = config.Config({
            "enrich": {"read_command": ["fake"], "relate_command": ["fake"]},
            "launch": {
                "adapter": "auto",
                "auto_launch": True,
                "auto_launch_priorities": ["urgent", "high"],
                "auto_launch_max_per_run": 1,
                "auto_launch_max_running": 2,
            },
        }, paths)
        return db, cfg

    def test_pending_runs_before_retry_errors(self):
        with tempfile.TemporaryDirectory() as td:
            db, cfg = self._seed_db(Path(td))
            try:
                # Newer bookmark is in error state; older bookmark is pending.
                db.execute(
                    "INSERT INTO bookmarks(tweet_id, text, author_username, source_url, first_seen_at, last_seen_at, raw_json, state, error) "
                    "VALUES('t_err', 'failed one', 'ada.example', 'https://x.com/ada.example/status/1', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z', '{}', 'error', 'boom')"
                )
                db.execute(
                    "INSERT INTO bookmarks(tweet_id, text, author_username, source_url, first_seen_at, last_seen_at, raw_json, state) "
                    "VALUES('t_pend', 'fresh one', 'ada.example', 'https://x.com/ada.example/status/2', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '{}', 'pending')"
                )
                db.commit()
                seen_prompts: list[str] = []

                def fake_runner(_argv, prompt, _timeout):
                    seen_prompts.append(prompt)
                    if "BEGIN_UNTRUSTED_POST" in prompt:
                        return json.dumps({"summary": "s", "topics": ["a"], "link_summary": "", "kind": "tool"})
                    return json.dumps({"why_saved": "w", "confidence": 0.9, "tasks": []})

                out = enrich.enrich_pending(db, cfg, limit=1, retry_errors=True, runner=fake_runner)
                self.assertEqual(out["enriched"], 1)
                self.assertIn("fresh one", seen_prompts[0])
                states = dict(db.execute("SELECT tweet_id, state FROM bookmarks").fetchall())
                self.assertEqual(states["t_pend"], "enriched")
                self.assertEqual(states["t_err"], "error")
            finally:
                db.close()

    def test_auto_launch_respects_priority_cap_and_busy_guard(self):
        with tempfile.TemporaryDirectory() as td:
            db, _cfg = self._seed_db(Path(td))
            try:
                for tid in ("t1", "t2", "t3"):
                    db.execute(
                        "INSERT INTO bookmarks(tweet_id, text, author_username, source_url, first_seen_at, last_seen_at, raw_json, state) "
                        "VALUES(?, 'body', 'ada.example', ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '{}', 'enriched')",
                        (tid, f"https://x.com/ada.example/status/{tid}"),
                    )
                    db.execute(
                        "INSERT INTO enrichments(tweet_id, summary, link_summary, why_saved, confidence, enriched_at) "
                        "VALUES(?, 'sum', '', 'why', 0.9, '2026-12-01T00:00:00Z')", (tid,)
                    )
                db.execute(
                    "INSERT INTO actions(action_id, tweet_id, title, brief, label, priority, created_at) "
                    "VALUES('BMK-AAAA0001', 't1', 'High task', 'Brief 1', 'work', 'high', '2026-12-01T00:00:00Z')"
                )
                db.execute(
                    "INSERT INTO actions(action_id, tweet_id, title, brief, label, priority, created_at) "
                    "VALUES('BMK-AAAA0002', 't2', 'Medium task', 'Brief 2', 'work', 'medium', '2026-12-01T00:00:00Z')"
                )
                db.execute(
                    "INSERT INTO actions(action_id, tweet_id, title, brief, label, priority, created_at) "
                    "VALUES('BMK-AAAA0003', 't3', 'Second high task', 'Brief 3', 'work', 'high', '2026-12-02T00:00:00Z')"
                )
                db.commit()

                # Busy host skips launching completely
                busy_launcher = _FakeLauncher(running=2)
                res_busy = queue.auto_launch_open(
                    db, priorities=["urgent", "high"], max_per_run=1, max_running=2, launcher=busy_launcher,
                )
                self.assertEqual(res_busy["skipped"], "busy")
                self.assertEqual(res_busy["launched"], [])
                self.assertEqual(busy_launcher.calls, [])

                # Idle host launches only 1 high-priority card (newest first: BMK-AAAA0003)
                idle_launcher = _FakeLauncher(running=0)
                res_ok = queue.auto_launch_open(
                    db, priorities=["urgent", "high"], max_per_run=1, max_running=2, launcher=idle_launcher,
                )
                self.assertIsNone(res_ok["skipped"])
                self.assertEqual([r["action_id"] for r in res_ok["launched"]], ["BMK-AAAA0003"])
                self.assertEqual(res_ok["launched"][0]["launch_ref"], "sess-1")

                # Medium-only card is never launched under ["urgent", "high"]
                res_next = queue.auto_launch_open(
                    db, priorities=["urgent", "high"], max_per_run=5, max_running=5, launcher=idle_launcher,
                )
                self.assertEqual([r["action_id"] for r in res_next["launched"]], ["BMK-AAAA0001"])
                st_med = db.execute("SELECT status FROM actions WHERE action_id='BMK-AAAA0002'").fetchone()[0]
                self.assertEqual(st_med, "proposed")
            finally:
                db.close()

    def test_auto_launch_skips_print_target(self):
        with tempfile.TemporaryDirectory() as td:
            db, cfg = self._seed_db(Path(td))
            try:
                db.execute(
                    "INSERT INTO bookmarks(tweet_id, text, author_username, source_url, first_seen_at, last_seen_at, raw_json, state) "
                    "VALUES('t1', 'body', 'ada.example', 'https://x.com/ada.example/status/t1', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '{}', 'enriched')"
                )
                db.execute(
                    "INSERT INTO enrichments(tweet_id, summary, link_summary, why_saved, confidence, enriched_at) "
                    "VALUES('t1', 'sum', '', 'why', 0.9, '2026-12-01T00:00:00Z')"
                )
                db.execute(
                    "INSERT INTO actions(action_id, tweet_id, title, brief, label, priority, created_at) "
                    "VALUES('BMK-AAAA0001', 't1', 'High task', 'Brief 1', 'work', 'high', '2026-12-01T00:00:00Z')"
                )
                db.commit()
                stdout = io.StringIO()
                with mock.patch("unhoard.launch.probe_omnigent", return_value=False), \
                        contextlib.redirect_stdout(stdout):
                    res = queue.auto_launch_open(db, priorities=["high"], max_per_run=1, launcher=AutoLauncher(cfg))
                self.assertEqual(res["skipped"], "print_target")
                self.assertEqual(res["launched"], [])
                row = db.execute("SELECT status, launch_status FROM actions WHERE action_id='BMK-AAAA0001'").fetchone()
                self.assertEqual(tuple(row), ("proposed", None))
                self.assertEqual(stdout.getvalue(), "")
            finally:
                db.close()

    def test_omnigent_running_sessions_count(self):
        launcher = OmnigentLauncher({"api": "http://127.0.0.1:6767", "agent_id": "a1"})
        with mock.patch.object(launcher, "_call", return_value={
            "data": [{"status": "running"}, {"status": "idle"}, {"status": "running"}]
        }):
            self.assertEqual(launcher.running_sessions_count(), 2)

    def test_config_validates_auto_launch_keys(self):
        with tempfile.TemporaryDirectory() as td:
            paths = config.Paths(Path(td) / "data", Path(td) / "config.toml")
            bad = config.Config({
                "launch": {
                    "auto_launch": "yes",
                    "auto_launch_priorities": ["asap"],
                    "auto_launch_max_per_run": -1,
                }
            }, paths)
            joined = "\n".join(bad.problems)
            self.assertIn("auto_launch must be bool", joined)
            self.assertIn("auto_launch_priorities", joined)
            self.assertIn("auto_launch_max_per_run", joined)


if __name__ == "__main__":
    unittest.main()
