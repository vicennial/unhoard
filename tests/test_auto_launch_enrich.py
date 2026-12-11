"""Tests for pending-first error retries and opt-in auto-launch after enrichment."""
from __future__ import annotations

import contextlib
import helpers
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from unhoard import cli, config, enrich, queue, store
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

    def test_cli_auto_launch_requires_explicit_opt_in(self):
        for value, flags, launches in (
            ('"false"', [], 0), ('"true"', [], 0), ("1", [], 0), ("false", [], 0),
            ("true", [], 1), ("false", ["--auto-launch"], 1), ("true", ["--no-auto-launch"], 0),
        ):
            with self.subTest(value=value, flags=flags), tempfile.TemporaryDirectory() as td:
                paths = config.Paths(Path(td) / "data", Path(td) / "config.toml")
                paths.config_file.write_text(f"[launch]\nauto_launch = {value}\n", encoding="utf-8")
                launcher = _FakeLauncher()
                db = store.connect(paths)
                try:
                    helpers.seed_basic(db)
                    query = "SELECT * FROM actions ORDER BY action_id"
                    before = db.execute(query).fetchall()
                    with mock.patch.object(config, "resolve_paths", return_value=paths), \
                            mock.patch.object(cli, "make_launcher", return_value=launcher), \
                            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                        self.assertEqual(cli.main(["enrich", *flags]), 0)
                        self.assertEqual(json.loads(stdout.getvalue())["enriched"], 0)
                        self.assertEqual(len(launcher.calls), launches)
                        if not launches:
                            self.assertEqual(db.execute(query).fetchall(), before)
                        stdout.seek(0)
                        stdout.truncate()
                        self.assertEqual(cli.main(["status"]), 0)
                        self.assertIs(json.loads(stdout.getvalue())["auto_launch"], value == "true")
                finally:
                    db.close()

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


class OmnigentCapacityUnavailableTests(unittest.TestCase):
    """A positive running cap must hold when Omnigent cannot say how many sessions are running."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        td = Path(self._td.name)
        self.db = store.connect(config.Paths(td / "data", td / "config.toml"))
        for n in (1, 2):
            tid = f"t{n}"
            self.db.execute(
                "INSERT INTO bookmarks(tweet_id, text, author_username, source_url, first_seen_at, last_seen_at, "
                "raw_json, state) VALUES(?, 'body', 'ada.example', ?, '2026-12-01T00:00:00Z', "
                "'2026-12-01T00:00:00Z', '{}', 'enriched')", (tid, f"https://x.com/ada.example/status/{n}"))
            self.db.execute(
                "INSERT INTO enrichments(tweet_id, summary, link_summary, why_saved, confidence, enriched_at) "
                "VALUES(?, 'sum', '', 'why', 0.9, '2026-12-01T00:00:00Z')", (tid,))
            self.db.execute(
                "INSERT INTO actions(action_id, tweet_id, title, brief, label, priority, created_at) "
                f"VALUES('BMK-CCCC000{n}', ?, 'Task {n}', 'Brief {n}', 'work', 'high', '2026-12-01T00:00:00Z')",
                (tid,))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self._td.cleanup()

    def _run(self, list_reply, timeout=5):
        def responder(handler, _body):
            path = handler.path
            if handler.command == "GET" and path.startswith("/v1/sessions"):
                return list_reply()
            if handler.command == "POST" and path == "/v1/sessions":
                return 200, {"session_id": f"sess-{time.monotonic_ns()}"}
            if handler.command == "POST" and path.endswith("/events"):
                return 200, {}
            return 404, {"error": "not here"}

        with helpers.fake_http(responder) as (base, reqs):
            launcher = OmnigentLauncher({"api": base, "agent_id": "a1", "host_id": "h1", "workspace": "/home/me/w"},
                                        timeout=timeout)
            out = queue.auto_launch_open(self.db, priorities=["high"], max_per_run=2, max_running=1,
                                         launcher=launcher)
        creates = [r for r in reqs if r["method"] == "POST" and r["path"] == "/v1/sessions"]
        return out, creates

    def _statuses(self):
        return [r[0] for r in self.db.execute("SELECT status FROM actions ORDER BY action_id")]

    def _assert_blocked(self, out, creates):
        self.assertEqual(creates, [])
        self.assertEqual(out["launched"], [])
        self.assertEqual(out["skipped"], "capacity_unavailable")
        self.assertTrue(out["errors"] and "count running Omnigent sessions" in out["errors"][0]["error"])
        self.assertEqual(self._statuses(), ["proposed", "proposed"])

    def test_http_503_blocks_launch(self):
        self._assert_blocked(*self._run(lambda: (503, {"error": "unavailable"})))

    def test_timeout_blocks_launch(self):
        def slow():
            time.sleep(1.0)
            return 200, {"data": []}
        self._assert_blocked(*self._run(slow, timeout=0.2))

    def test_malformed_reply_blocks_launch(self):
        for reply in ({"data": {"running": 0}}, {"sessions": []}, ["running"]):
            with self.subTest(reply=reply):
                self._assert_blocked(*self._run(lambda: (200, reply)))

    def test_zero_running_launches_only_up_to_cap(self):
        out, creates = self._run(lambda: (200, {"data": []}))
        self.assertIsNone(out["skipped"])
        self.assertEqual(len(out["launched"]), 1)
        self.assertEqual(len(creates), 1)
        self.assertEqual(sorted(self._statuses()), ["accepted", "proposed"])

    def test_unlimited_mode_does_not_need_a_count(self):
        def responder(handler, _body):
            if handler.command == "GET":
                return 503, {"error": "unavailable"}
            if handler.path == "/v1/sessions":
                return 200, {"session_id": f"sess-{time.monotonic_ns()}"}
            return 200, {}

        with helpers.fake_http(responder) as (base, _reqs):
            launcher = OmnigentLauncher({"api": base, "agent_id": "a1", "host_id": "h1", "workspace": "/home/me/w"})
            out = queue.auto_launch_open(self.db, priorities=["high"], max_per_run=2, max_running=0,
                                         launcher=launcher)
        self.assertEqual(len(out["launched"]), 2)


if __name__ == "__main__":
    unittest.main()
