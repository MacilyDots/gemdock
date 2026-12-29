#!/usr/bin/env python3
"""Stdlib tests for GemDock v0.1 (no real Gemini messages are sent)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import gemdock as gd  # noqa: E402
from gemdock_uia import MaybeSent, OperationCancelled  # noqa: E402


class FakeBackend:
    def __init__(self, result_path: str | Path):
        self.result_path = Path(result_path)
        self.editor_value = ""
        self.busy = False
        self.new_chat_called = False
        self.task_mode = False
        self.folder = None
        self.sent_prompt = None
        self.send_attempts = 0
        self.card = None
        self.invoked = []
        self.stopping = False
        self.maybe_sent = False
        self.draft_after_new = ""
        self.auto_done = True
        self.partial_text = None

    def connect(self, warm=False, timeout=8.0):
        return self

    def editor_state(self):
        value = self.editor_value
        return {"blank": not value.strip(), "value": value}

    def is_busy(self):
        return self.busy

    def new_chat(self):
        self.new_chat_called = True
        self.editor_value = self.draft_after_new

    def ensure_task_mode(self):
        self.task_mode = True

    def attach_folder(self, mount_path):
        self.folder = mount_path

    def send_prompt(self, prompt, cancel_check=None):
        self.sent_prompt = prompt
        self.send_attempts += 1
        if self.maybe_sent:
            raise MaybeSent("发送后无法确认（MAYBE_SENT）")
        if cancel_check is not None and cancel_check():
            raise OperationCancelled("cancelled before send")
        if self.auto_done:
            self.result_path.write_text("completed\nDONE\n", encoding="utf-8")
        elif self.partial_text is not None:
            self.result_path.write_text(self.partial_text, encoding="utf-8")
        else:
            self.busy = True

    def stop_generation(self, timeout=10.0):
        self.stopping = True
        self.busy = False
        return True

    def confirmation_card(self):
        return self.card

    def approve(self, button):
        self.invoked.append(button)
        if self.card is None:
            return False
        self.card = None
        if button in ("允许", "允许一次", "始终允许", "Allow", "Allow once", "Always allow"):
            self.result_path.write_text("approved and done\nDONE\n", encoding="utf-8")
        return True


class GemDockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_env = os.environ.copy()
        os.environ["GEMDOCK_STATE_DIR"] = str(self.root / "state")
        os.environ["LOCALAPPDATA"] = str(self.root / "localappdata")
        os.environ["GEMDOCK_USER_ALIAS"] = "user1"
        self.mount = self.root / "mounted"
        self.project = self.mount / "project"
        self.project.mkdir(parents=True)
        self.local = Path(os.environ["LOCALAPPDATA"])
        (self.local / "Gemini").mkdir(parents=True)
        (self.local / "Gemini" / "connected_folders.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "accounts": {
                        "hash": {
                            "userAlias": "user1",
                            "allowFolderSearch": True,
                            "mounted": [str(self.mount)],
                            "byChat": {"c_x": [str(self.mount)]},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.local / "Google" / "Gemini" / "Config").mkdir(parents=True)
        (self.local / "Google" / "Gemini" / "Config" / "account_config").write_text("user1\x10\x02", encoding="utf-8")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def _task(self, text="Do the test thing", timeout_min=0.2):
        return gd.create_task(str(self.project), text, timeout_min=timeout_min)

    def test_resolve_mount_and_prompt(self):
        res = gd.resolve_mount(str(self.project))
        self.assertEqual(res["folder_mode"], "parent")
        self.assertEqual(Path(res["mount_dir"]), self.mount)
        self.assertEqual(res["active_user_alias"], "user1")
        t = self._task()
        prompt = Path(t["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("Do the test thing", prompt)
        self.assertIn(f"project/.gemini-task/{t['task_id']}/result.md", prompt)
        self.assertIn("brief.md 仅作存档，不要读取它", prompt)
        self.assertIn("DONE", prompt)
        self.assertEqual(Path(t["brief_path"]).read_text(encoding="utf-8").strip(), "Do the test thing")

    def test_prompt_inlines_multiline_brief_without_reading_file(self):
        brief = "第一行任务\n第二行任务 UNIQUE_INLINE_20261230"
        t = gd.create_task(str(self.project), brief, timeout_min=0.2)
        prompt = Path(t["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn(brief, prompt)
        self.assertNotIn(f"读 .gemini-task/{t['task_id']}/brief.md", prompt)
        self.assertIn(f".gemini-task/{t['task_id']}/result.md", prompt)
        self.assertIn("最后一行单独写 DONE", prompt)
        self.assertEqual(Path(t["brief_path"]).read_text(encoding="utf-8").strip(), brief)

    def test_prompt_outside_mount_fails(self):
        outside = self.root / "outside"
        outside.mkdir()
        with self.assertRaises(ValueError):
            gd.create_task(str(outside), "x")

    def test_resolve_mount_accepts_windows_short_path_alias(self):
        if os.name != "nt":
            self.skipTest("Windows short-path alias test")
        import ctypes

        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(self.mount), buf, len(buf))
        short_mount = buf.value if n else ""
        plain_short = os.path.normcase(os.path.normpath(os.path.abspath(short_mount or ".")))
        plain_long = os.path.normcase(os.path.normpath(os.path.abspath(str(self.mount))))
        if not short_mount or plain_short == plain_long:
            self.skipTest("8.3 short names are not enabled for this directory")
        cfg = self.local / "Gemini" / "connected_folders.json"
        data = json.loads(cfg.read_text(encoding="utf-8"))
        acc = next(iter(data["accounts"].values()))
        acc["mounted"] = [short_mount]
        acc["byChat"] = {"c_x": [short_mount]}
        cfg.write_text(json.dumps(data), encoding="utf-8")
        res = gd.resolve_mount(str(self.project))
        self.assertEqual(res["folder_mode"], "parent")
        self.assertEqual(gd._norm_path(res["mount_dir"]), gd._norm_path(str(self.mount)))

    def test_followup_prompt_references_origin_result(self):
        first = self._task("first")
        second = gd.create_task(str(self.project), "next", kind="followup", origin_task=first)
        prompt = Path(second["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn(first["task_id"], prompt)
        self.assertIn(f".gemini-task/{first['task_id']}/result.md", prompt)
        self.assertIn("next", prompt)

    def test_result_contract(self):
        p = self.root / "result.md"
        p.write_text("partial\n", encoding="utf-8")
        self.assertFalse(gd.result_is_done(p))
        p.write_text("partial\n```text\nDONE\n```\n", encoding="utf-8")
        self.assertFalse(gd.result_is_done(p))
        p.write_text("partial\n**DONE**\n\n", encoding="utf-8")
        self.assertTrue(gd.result_is_done(p))

    def test_valid_task_id(self):
        with self.assertRaises(ValueError):
            gd.load_task("..\\escape")
        with self.assertRaises(ValueError):
            gd.action_path("a/b")

    def test_timeout_must_be_finite_positive(self):
        for bad in (float("nan"), float("inf"), -1, 0):
            with self.assertRaises(ValueError):
                gd.create_task(str(self.project), "x", timeout_min=bad)
        with self.assertRaises(ValueError):
            gd.create_task(str(self.project), "x", idle_grace_sec=-1)

    def test_lock_serializes_and_releases(self):
        a = gd.FileLock("t-one")
        b = gd.FileLock("t-two")
        a.acquire(timeout=0.5)
        try:
            with self.assertRaises(TimeoutError):
                b.acquire(timeout=0.4)
        finally:
            a.release()
        b.acquire(timeout=0.5)
        b.release()
        self.assertFalse(a.path.exists())

    def test_stale_lock_is_reclaimed(self):
        f = gd.FileLock("stale")
        f.path.parent.mkdir(parents=True, exist_ok=True)
        f.path.write_text(json.dumps({"pid": 999999, "task_id": "dead", "started_at": "old"}), encoding="utf-8")
        f.acquire(timeout=0.5)
        f.release()

    def test_alive_owner_lock_never_expires_by_age(self):
        f = gd.FileLock("alive")
        f.path.parent.mkdir(parents=True, exist_ok=True)
        f.path.write_text(json.dumps({"pid": os.getpid(), "task_id": "alive", "started_at": "old"}), encoding="utf-8")
        old = time.time() - 7 * 3600
        os.utime(f.path, (old, old))
        other = gd.FileLock("other")
        try:
            with self.assertRaises(TimeoutError):
                other.acquire(timeout=0.3)
        finally:
            f.path.unlink(missing_ok=True)

    def test_worker_happy_path(self):
        task = self._task("write something")
        fake = FakeBackend(task["result_path"])
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["exit_code"], 0)
        self.assertTrue(fake.new_chat_called)
        self.assertTrue(fake.task_mode)
        self.assertEqual(Path(fake.folder), self.mount)
        self.assertIn("write something", fake.sent_prompt)
        self.assertIn("brief.md 仅作存档，不要读取它", fake.sent_prompt)
        self.assertFalse(gd.FileLock("x").path.exists())
        self.assertIn("DONE", Path(t["result_path"]).read_text(encoding="utf-8"))

    def test_draft_blocks_before_new_chat(self):
        task = self._task("should not touch")
        fake = FakeBackend(task["result_path"])
        fake.editor_value = "user draft"
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["exit_code"], 17)
        self.assertFalse(fake.new_chat_called)
        self.assertIsNone(fake.sent_prompt)

    def test_maybe_sent_is_not_retried(self):
        task = self._task("uncertain send")
        fake = FakeBackend(task["result_path"])
        fake.maybe_sent = True
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["exit_code"], 14)
        self.assertIn("MaybeSent", t["error"])
        self.assertEqual(fake.send_attempts, 1)

    def test_approval_pause_and_positive_click(self):
        task = self._task("needs approval")
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        fake.card = {"buttons": ["允许一次", "拒绝"], "positive": ["允许一次"], "negative": ["拒绝"], "excerpt": "要运行吗"}
        result = []

        def work():
            gd.run_task(task["task_id"], backend_factory=lambda: fake)
            result.append(True)

        th = threading.Thread(target=work, daemon=True)
        th.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            t = gd.load_task(task["task_id"])
            if t.get("status") == "needs_approval":
                break
            time.sleep(0.1)
        self.assertEqual(gd.load_task(task["task_id"]).get("status"), "needs_approval")
        gd.approve_task(task["task_id"], "允许一次")
        th.join(timeout=8)
        self.assertFalse(th.is_alive())
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "done")
        self.assertEqual(fake.invoked, ["允许一次"])

    def test_approval_negative_marks_failed(self):
        task = self._task("deny")
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        fake.card = {"buttons": ["允许一次", "拒绝"], "positive": ["允许一次"], "negative": ["拒绝"], "excerpt": "要运行吗"}
        th = threading.Thread(target=lambda: gd.run_task(task["task_id"], backend_factory=lambda: fake), daemon=True)
        th.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            if (gd.load_task(task["task_id"]) or {}).get("status") == "needs_approval":
                break
            time.sleep(0.1)
        gd.approve_task(task["task_id"], "拒绝")
        th.join(timeout=8)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["exit_code"], 19)
        self.assertEqual(fake.invoked, ["拒绝"])

    def test_approve_rejects_unknown_button(self):
        task = self._task("x")
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        fake.card = {"buttons": ["允许一次"], "positive": ["允许一次"], "negative": []}
        th = threading.Thread(target=lambda: gd.run_task(task["task_id"], backend_factory=lambda: fake), daemon=True)
        th.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            if (gd.load_task(task["task_id"]) or {}).get("status") == "needs_approval":
                break
            time.sleep(0.1)
        with self.assertRaises(ValueError):
            gd.approve_task(task["task_id"], "删除全部")
        gd.approve_task(task["task_id"], "允许一次")
        th.join(timeout=8)

    def test_cancel_running_task(self):
        task = self._task("cancel me", timeout_min=1)
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        th = threading.Thread(target=lambda: gd.run_task(task["task_id"], backend_factory=lambda: fake), daemon=True)
        th.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            if (gd.load_task(task["task_id"]) or {}).get("status") == "running":
                break
            time.sleep(0.1)
        gd.cancel_task(task["task_id"])
        th.join(timeout=8)
        self.assertFalse(th.is_alive())
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "cancelled")
        self.assertEqual(t["exit_code"], 130)
        self.assertTrue(fake.stopping)
        self.assertFalse(gd.cancel_path(task["task_id"]).exists())

    def test_idle_grace_marks_incomplete_without_DONE(self):
        task = gd.create_task(str(self.project), "partial", timeout_min=0.2, idle_grace_sec=0.5)
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        fake.partial_text = "partial work only\n"
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "incomplete")
        self.assertEqual(t["exit_code"], 16)
        self.assertEqual(t["result_path"], str(fake.result_path))
        self.assertIn("partial work", Path(t["result_path"]).read_text(encoding="utf-8"))
        self.assertFalse(gd.cancel_path(task["task_id"]).exists())

    def test_idle_grace_refreshes_instead_of_trusting_stale_background_busy(self):
        class StaleBusyBackend(FakeBackend):
            def __init__(self, result_path):
                super().__init__(result_path)
                self.after_send = False
                self.refreshes_after_send = 0

            def send_prompt(self, prompt, cancel_check=None):
                super().send_prompt(prompt, cancel_check=cancel_check)
                self.after_send = True

            def is_busy(self):
                # Simulate a stale background Stop button after generation ends.
                return self.after_send and self.refreshes_after_send == 0

            def refresh_foreground(self, settle=0.8):
                if self.after_send:
                    self.refreshes_after_send += 1

        task = gd.create_task(str(self.project), "partial", timeout_min=0.2, idle_grace_sec=0.4)
        fake = StaleBusyBackend(task["result_path"])
        fake.auto_done = False
        fake.partial_text = "partial work only\n"
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "incomplete")
        self.assertEqual(t["exit_code"], 16)
        self.assertGreaterEqual(fake.refreshes_after_send, 1)

    def test_dispatch_launch_sequence_uses_one_foreground_session(self):
        events = []

        class RecordingBackend(FakeBackend):
            @contextlib.contextmanager
            def foreground_session(self):
                events.append("foreground_enter")
                try:
                    yield
                finally:
                    events.append("foreground_exit")

            def refresh_foreground(self, settle=0.8):
                events.append("refresh")

            def new_chat(self):
                events.append("new_chat")
                super().new_chat()

            def ensure_task_mode(self):
                events.append("task_mode")
                super().ensure_task_mode()

            def attach_folder(self, mount_path):
                events.append("attach_folder")
                super().attach_folder(mount_path)

            def send_prompt(self, prompt, cancel_check=None):
                events.append("send_prompt")
                return super().send_prompt(prompt, cancel_check=cancel_check)

        task = self._task("recording order")
        fake = RecordingBackend(task["result_path"])
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        self.assertEqual(gd.load_task(task["task_id"])["status"], "done")
        self.assertEqual(
            events,
            ["foreground_enter", "refresh", "new_chat", "task_mode", "attach_folder", "send_prompt", "foreground_exit"],
        )

    def test_list_tasks_skips_action_and_cancel_markers(self):
        task = self._task("list filter")
        tid = task["task_id"]
        gd.action_path(tid).write_text(json.dumps({"task_id": "action-shadow"}), encoding="utf-8")
        (gd.tasks_dir() / f"{tid}.cancel.json").write_text(json.dumps({"task_id": "cancel-shadow"}), encoding="utf-8")
        gd.cancel_path(tid).write_text("{}", encoding="utf-8")
        self.assertEqual([t["task_id"] for t in gd.list_tasks()], [tid])

    def test_reconcile_dead_worker_marks_failed_and_persists(self):
        task = self._task("orphan running")
        tid = task["task_id"]
        gd.update_task(tid, status="running", pid=999999)
        loaded = gd.load_task(tid)
        self.assertEqual(loaded["status"], "failed")
        self.assertEqual(loaded["exit_code"], 137)
        self.assertIn("999999", loaded["error"])
        # Persisted on disk so raw read also reflects converged state.
        raw = json.loads(gd.task_path(tid).read_text(encoding="utf-8"))
        self.assertEqual(raw["status"], "failed")

    def test_reconcile_dead_worker_with_done_result_marks_done(self):
        task = self._task("orphan done")
        tid = task["task_id"]
        Path(task["result_path"]).write_text("finished work\nDONE\n", encoding="utf-8")
        gd.update_task(tid, status="running", pid=999999)
        listed = gd.list_tasks()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["status"], "done")
        self.assertEqual(listed[0]["exit_code"], 0)

    def test_timeout_captures_ui_diagnostics(self):
        diag_calls = []

        class DiagTimeoutBackend(FakeBackend):
            def capture_ui_diagnostics(self, max_chars=800, refresh=True):
                diag_calls.append((max_chars, refresh))
                return {
                    "model": "Helium",
                    "excerpt": "Neon 目前处于用量高峰期，提供此回答时使用了其他模型",
                }

        task = self._task("will timeout", timeout_min=0.01)
        fake = DiagTimeoutBackend(task["result_path"])
        fake.auto_done = False
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "timeout")
        self.assertEqual(t["exit_code"], 124)
        self.assertEqual(t["last_ui_model"], "Helium")
        self.assertIn("高峰期", t["last_ui_excerpt"])
        self.assertEqual(diag_calls, [(800, True)])
        desc = gd.describe_task(t)
        self.assertEqual(desc["last_ui_model"], "Helium")
        self.assertIn("高峰期", desc["last_ui_excerpt"])

    def test_idle_grace_captures_ui_diagnostics_without_extra_refresh(self):
        diag_calls = []

        class DiagIncompleteBackend(FakeBackend):
            def capture_ui_diagnostics(self, max_chars=800, refresh=True):
                diag_calls.append((max_chars, refresh))
                return {"model": "Helium", "excerpt": "受阻：策略拒绝读取 brief.md"}

        task = gd.create_task(str(self.project), "partial diag", timeout_min=0.2, idle_grace_sec=0.3)
        fake = DiagIncompleteBackend(task["result_path"])
        fake.auto_done = False
        fake.partial_text = "partial only\n"
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "incomplete")
        self.assertEqual(t["last_ui_model"], "Helium")
        self.assertIn("brief.md", t["last_ui_excerpt"])
        self.assertEqual(diag_calls, [(800, False)])

    def test_mcp_initialize_and_tools_list(self):
        env = os.environ.copy()
        env["GEMDOCK_STATE_DIR"] = str(self.root / "state-mcp")
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "status", "arguments": {}}}),
        ]
        proc = subprocess.run(
            [sys.executable, str(ROOT / "gemdock_mcp.py")],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        by_id = {r.get("id"): r for r in responses}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "gemdock")
        names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertEqual(names, {"dispatch", "followup", "status", "approve", "cancel"})
        self.assertFalse(by_id[3]["result"]["isError"])

    def test_mcp_clean_env_utf8_and_long_json(self):
        """Host may launch without PYTHONUTF8 and from another cwd; stdio must
        still be UTF-8/\\n and carry long Chinese status payloads losslessly."""
        task = self._task()
        long_text = ("中文长输出与符号「测试」；GemDock MCP。" * 2400) + "\nDONE\n"
        self.assertLess(len(long_text), 99_000)
        Path(task["result_path"]).write_text(long_text, encoding="utf-8", newline="\n")
        env = os.environ.copy()
        env.pop("PYTHONUTF8", None)
        env.pop("PYTHONIOENCODING", None)
        env["GEMDOCK_STATE_DIR"] = str(self.root / "state")
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "status", "arguments": {"task_id": task["task_id"]}}},
        ]
        data = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "gemdock_mcp.py")],
            input=data,
            capture_output=True,
            env=env,
            cwd=str(self.root),
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertNotIn(b"\r\n", proc.stdout)
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        by_id = {r.get("id"): r for r in responses}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2024-11-05")
        tools = by_id[2]["result"]["tools"]
        self.assertEqual(len(tools), 5)
        self.assertIn("通过 Windows UI Automation", tools[0]["description"])
        status = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertTrue(status["result_done"])
        self.assertEqual(status["result"], long_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
