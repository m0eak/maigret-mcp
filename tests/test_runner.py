"""Unit tests for maigret_mcp.runner."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from maigret_mcp import runner


class RunnerValidationTests(unittest.TestCase):
    def test_rejects_flag_like_username(self) -> None:
        with self.assertRaises(ValueError):
            runner.validate_username("--proxy=http://127.0.0.1:8080")
        with self.assertRaises(ValueError):
            runner.validate_username("-H")

    def test_accepts_normal_username(self) -> None:
        self.assertEqual(runner.validate_username("  alice_01  "), "alice_01")

    def test_rejects_flag_like_site_and_tags(self) -> None:
        with self.assertRaises(ValueError):
            runner.validate_site("--all-sites")
        with self.assertRaises(ValueError):
            runner.validate_tags("coding,-badtag")
        with self.assertRaises(ValueError):
            runner.validate_tags("coding,")
        self.assertEqual(runner.validate_tags("coding,photo"), "coding,photo")

    def test_rejects_invalid_proxy(self) -> None:
        with self.assertRaises(ValueError):
            runner.validate_proxy("ftp://example.com:21")
        with self.assertRaises(ValueError):
            runner.validate_proxy("http://example.com\n--all-sites")
        self.assertEqual(runner.validate_proxy("socks5://127.0.0.1:1080"), "socks5://127.0.0.1:1080")

    def test_get_max_sites_count_reads_vendored_meta(self) -> None:
        runner.get_max_sites_count.cache_clear()
        count = runner.get_max_sites_count()
        self.assertGreaterEqual(count, 10000)

    def test_build_command_places_usernames_after_double_dash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = runner.build_maigret_command(
                ["alice", "bob"],
                report_formats=["txt", "json"],
                reports_dir=Path(tmp),
                top_sites=100,
                tags="coding,photo",
                sites=["GitHub"],
            )
            sep_idx = cmd.index("--")
            self.assertEqual(cmd[sep_idx + 1 :], ["alice", "bob"])
            self.assertIn("--tags", cmd)
            self.assertIn("--site", cmd)
            self.assertIn("-T", cmd)
            self.assertIn("-J", cmd)


class RunnerIsolationAndReportsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reports_dir = Path(self._tmp.name).resolve()
        self._env_patch = mock.patch.dict(os.environ, {"MAIGRET_MCP_REPORTS_DIR": str(self.reports_dir)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_repeated_runs_are_isolated_and_do_not_leak_history(self) -> None:
        def fake_subprocess_run(cmd, cwd, **kwargs):
            run_dir = Path(cwd)
            username = cmd[-1]
            (run_dir / f"report_{username}.txt").write_text(
                f"https://example.com/{username}\n",
                encoding="utf-8",
            )
            (run_dir / f"report_{username}_simple.json").write_text(
                json.dumps(
                    {
                        "ExampleSite": {
                            "url_user": f"https://example.com/{username}",
                            "status": {"status": "Claimed", "tags": ["coding"], "ids": {"user_id": "42"}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(subprocess, "run", side_effect=fake_subprocess_run):
            first = runner.run_maigret(["alice"])
            second = runner.run_maigret(["alice"])

        self.assertNotEqual(first.run_id, second.run_id)
        self.assertEqual(len(first.reports), 2)
        self.assertEqual(len(second.reports), 2)
        self.assertEqual(first.parsed_results, {"alice": ["https://example.com/alice"]})
        self.assertEqual(second.parsed_results, {"alice": ["https://example.com/alice"]})
        self.assertEqual(second.parsed_accounts["alice"][0]["site"], "ExampleSite")
        self.assertEqual(second.parsed_accounts["alice"][0]["extracted_ids"], {"user_id": "42"})

    def test_json_only_format_populates_parsed_results(self) -> None:
        run_id, run_dir = runner.create_run_dir(self.reports_dir)
        (run_dir / "report_bob_simple.json").write_text(
            json.dumps(
                {
                    "GitHub": {
                        "url_user": "https://github.com/bob",
                        "status": {"status": "Claimed", "tags": ["coding"]},
                    },
                    "MissedSite": {
                        "url_user": "https://missed.example/bob",
                        "status": {"status": "Available"},
                    },
                }
            ),
            encoding="utf-8",
        )
        accounts, urls = runner.parse_json_reports(run_dir)
        self.assertEqual(urls, {"bob": ["https://github.com/bob"]})
        self.assertEqual(len(accounts["bob"]), 1)
        self.assertEqual(accounts["bob"][0]["site"], "GitHub")
        self.assertTrue(run_id)

    def test_read_and_delete_report_enforce_directory_boundary(self) -> None:
        _, run_dir = runner.create_run_dir(self.reports_dir)
        report = run_dir / "report_alice.txt"
        report.write_text("https://github.com/alice\n" * 10, encoding="utf-8")

        rel = report.relative_to(self.reports_dir).as_posix()
        data = runner.read_report_file(rel, max_bytes=20)
        self.assertFalse(data["binary"])
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["content"].encode("utf-8")), 20)

        with self.assertRaises(ValueError):
            runner.read_report_file("../etc/passwd")

        deleted = runner.delete_report_file(rel)
        self.assertTrue(deleted["deleted"])
        self.assertFalse(report.exists())
        self.assertFalse(run_dir.exists())

    def test_timeout_returns_graceful_result(self) -> None:
        def fake_timeout(cmd, cwd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1, output="partial out", stderr="partial err")

        with mock.patch.object(subprocess, "run", side_effect=fake_timeout):
            res = runner.run_maigret(["alice"], process_timeout=1)

        self.assertTrue(res.timed_out)
        self.assertEqual(res.return_code, -1)
        self.assertEqual(res.stdout, "partial out")
        self.assertEqual(res.stderr, "partial err")

    def test_async_timeout_terminates_process_gracefully(self) -> None:
        class FakeProc:
            returncode = None

            def __init__(self) -> None:
                self.terminated = False
                self.killed = False
                self.calls = 0

            async def communicate(self):
                self.calls += 1
                if self.calls == 1:
                    await asyncio.sleep(5)
                return b"partial async out", b""

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.killed = True

        fake_proc = FakeProc()

        async def _run():
            with mock.patch.object(asyncio, "create_subprocess_exec", return_value=fake_proc):
                return await runner.run_maigret_async(["alice"], process_timeout=0.05)

        res = asyncio.run(_run())
        self.assertTrue(res.timed_out)
        self.assertTrue(fake_proc.terminated)
        self.assertEqual(res.return_code, -1)
        self.assertEqual(res.stdout, "partial async out")
        self.assertIn("timed out", res.stderr)


if __name__ == "__main__":
    unittest.main()