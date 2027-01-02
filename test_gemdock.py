#!/usr/bin/env python3
"""Stdlib tests for GemDock v0.2.0 (no real Gemini messages are sent)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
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
        self.new_chat_count = 0
        self.task_mode = False
        self.folder = None
        self.attach_count = 0
        self.doc_text_value = ""
        self.sent_prompt = None
        self.send_attempts = 0
        self.card = None
        self.invoked = []
        self.stopping = False
        self.maybe_sent = False
        self.draft_after_new = ""
        self.auto_done = True
        self.partial_text = None
        self.known_docs = {}
        self.open_conversation_calls = []
        self.new_chat_allow_busy = []

    def connect(self, warm=False, timeout=8.0):
        return self

    def editor_state(self):
        value = self.editor_value
        return {"blank": not value.strip(), "value": value}

    def is_busy(self):
        return self.busy

    def new_chat(self, allow_busy=False):
        self.new_chat_called = True
        self.new_chat_count += 1
        self.new_chat_allow_busy.append(allow_busy)
        self.editor_value = self.draft_after_new
        self.busy = False
        self.task_mode = False
        self.folder = None
        self.doc_text_value = ""

    def ensure_task_mode(self):
        self.task_mode = True

    def attach_folder(self, mount_path):
        self.folder = mount_path
        self.attach_count += 1

    def ensure_folder_attached(self, mount_path):
        if self.folder == mount_path:
            return
        self.attach_folder(mount_path)

    def conversation_contains(self, marker):
        return bool(marker) and str(marker) in self.doc_text_value

    def open_conversation(self, marker, fallback_query=None, expected_text=None):
        self.open_conversation_calls.append((marker, fallback_query))
        if marker in self.doc_text_value:
            return True
        doc = self.known_docs.get(marker)
        if doc is None:
            return False
        self.doc_text_value = doc
        return True

    def _remember_conversation(self):
        for marker in set(re.findall(r"GDOCK-[A-Za-z0-9._-]+", self.doc_text_value or "")):
            self.known_docs[marker] = self.doc_text_value

    def send_prompt(self, prompt, cancel_check=None):
        self.sent_prompt = prompt
        self.doc_text_value += "\n" + prompt
        self._remember_conversation()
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
        self.assertIn(f"GDOCK-{t['task_id']}", prompt)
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
        self.assertIn("同一任务线程", prompt)
        self.assertNotIn("忽略本对话此前所有历史消息", prompt)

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

    def test_max_concurrent_env_default_and_clamp(self):
        old = os.environ.pop(gd.MAX_CONCURRENT_ENV, None)
        try:
            self.assertEqual(gd.max_concurrent_tasks(), 3)
            for raw, expected in (
                ("1", 1),
                ("3", 3),
                ("5", 5),
                ("8", 5),
                ("0", 1),
                ("-2", 1),
                ("not-a-number", 3),
            ):
                os.environ[gd.MAX_CONCURRENT_ENV] = raw
                self.assertEqual(gd.max_concurrent_tasks(), expected, raw)
        finally:
            if old is None:
                os.environ.pop(gd.MAX_CONCURRENT_ENV, None)
            else:
                os.environ[gd.MAX_CONCURRENT_ENV] = old

    def test_three_concurrent_workers_and_fourth_queued(self):
        os.environ[gd.MAX_CONCURRENT_ENV] = "3"
        tasks = []
        fakes = []
        threads = []
        for i in range(4):
            task = self._task(f"parallel {i}", timeout_min=1)
            fake = FakeBackend(task["result_path"])
            fake.auto_done = False
            tasks.append(task)
            fakes.append(fake)

        def run(index):
            gd.run_task(
                tasks[index]["task_id"],
                backend_factory=lambda fake=fakes[index]: fake,
            )

        try:
            for i in range(3):
                th = threading.Thread(target=run, args=(i,), daemon=True)
                th.start()
                threads.append(th)
            deadline = time.time() + 8
            while time.time() < deadline:
                statuses = [gd.load_task(t["task_id"])["status"] for t in tasks[:3]]
                if statuses == ["running", "running", "running"]:
                    break
                time.sleep(0.1)
            self.assertEqual([gd.load_task(t["task_id"])["status"] for t in tasks[:3]], ["running"] * 3)
            self.assertTrue(all(f.sent_prompt for f in fakes[:3]))

            th4 = threading.Thread(target=run, args=(3,), daemon=True)
            th4.start()
            threads.append(th4)
            time.sleep(0.7)
            self.assertEqual(gd.load_task(tasks[3]["task_id"])["status"], "queued")
            self.assertFalse(fakes[3].new_chat_called)

            Path(tasks[0]["result_path"]).write_text("done\nDONE\n", encoding="utf-8")
            deadline = time.time() + 8
            while time.time() < deadline:
                status0 = gd.load_task(tasks[0]["task_id"])["status"]
                status3 = gd.load_task(tasks[3]["task_id"])["status"]
                if status0 == "done" and status3 == "running" and fakes[3].sent_prompt:
                    break
                time.sleep(0.1)
            self.assertEqual(gd.load_task(tasks[0]["task_id"])["status"], "done")
            self.assertEqual(gd.load_task(tasks[3]["task_id"])["status"], "running")
            self.assertTrue(fakes[3].sent_prompt)

            for i in (1, 2, 3):
                Path(tasks[i]["result_path"]).write_text("done\nDONE\n", encoding="utf-8")
            for th in threads:
                th.join(timeout=8)
            self.assertFalse(any(th.is_alive() for th in threads))
            for t in tasks:
                self.assertEqual(gd.load_task(t["task_id"])["status"], "done")
        finally:
            for t in tasks:
                if not Path(t["result_path"]).is_file():
                    Path(t["result_path"]).write_text("cleanup\nDONE\n", encoding="utf-8")
            for th in threads:
                th.join(timeout=8)

    def test_worker_waits_out_legacy_single_slot_worker(self):
        task = self._task("behind legacy")
        fake = FakeBackend(task["result_path"])
        legacy = gd.state_root() / "dispatch.lock"
        legacy.write_text(
            json.dumps({"pid": os.getpid(), "task_id": "legacy", "started_at": "old"}),
            encoding="utf-8",
        )
        th = threading.Thread(
            target=lambda: gd.run_task(task["task_id"], backend_factory=lambda: fake),
            daemon=True,
        )
        try:
            th.start()
            time.sleep(0.6)
            self.assertEqual(gd.load_task(task["task_id"])["status"], "queued")
            self.assertFalse(fake.new_chat_called)
            legacy.unlink()
            th.join(timeout=8)
            self.assertFalse(th.is_alive())
            self.assertEqual(gd.load_task(task["task_id"])["status"], "done")
        finally:
            legacy.unlink(missing_ok=True)
            th.join(timeout=8)

    def test_five_slots_configuration_queues_sixth_attempt(self):
        os.environ[gd.MAX_CONCURRENT_ENV] = "5"
        locks = []
        for i in range(5):
            lock = gd._slot_lock("holder", i)
            lock.acquire(timeout=0.1)
            locks.append(lock)
        result = []
        th = threading.Thread(
            target=lambda: result.append(gd._acquire_slot("sixth", lambda: False)),
            daemon=True,
        )
        try:
            th.start()
            time.sleep(0.5)
            self.assertTrue(th.is_alive())
            locks.pop(0).release()
            th.join(timeout=3)
            self.assertFalse(th.is_alive())
            self.assertTrue(result)
            slot, index, limit = result[0]
            self.assertEqual(limit, 5)
            self.assertEqual(index, 0)
            slot.release()
        finally:
            for lock in locks:
                lock.release()
            th.join(timeout=3)

    def test_write_json_retries_transient_permission_error(self):
        target = self.root / "retry.json"
        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("file is being read")
            return real_replace(src, dst)

        with mock.patch("gemdock.os.replace", side_effect=flaky):
            gd._write_json(target, {"ok": True})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual(calls["n"], 3)

    def test_dispatch_opens_new_chat_even_when_another_conversation_busy(self):
        # Concurrency: the shared window may be showing another generating Task.
        task = self._task("busy other")
        fake = FakeBackend(task["result_path"])
        fake.busy = True
        fake.doc_text_value = "another task is generating"
        gd.run_task(task["task_id"], backend_factory=lambda: fake)
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "done")
        self.assertTrue(fake.new_chat_called)
        self.assertEqual(fake.new_chat_allow_busy, [True])

    def test_reused_conversation_waits_out_transient_busy(self):
        class BusyOnReuse(FakeBackend):
            def __init__(self, result_path):
                super().__init__(result_path)
                self.busy_checks = 0

            def is_busy(self):
                if self.busy_checks > 0:
                    self.busy_checks -= 1
                    return True
                return super().is_busy()

        first = self._task("first")
        fake = BusyOnReuse(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        second = gd.create_task(
            str(self.project), "wait for idle", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        fake.doc_text_value = ""  # user switched to another conversation
        fake.busy_checks = 2
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertTrue(second["reused_conversation"])
        log = (gd.tasks_dir() / f"{second['task_id']}.log").read_text(encoding="utf-8")
        self.assertIn("busy on target conversation", log)
        self.assertIn("Gemini idle after busy wait", log)

    def test_reused_conversation_busy_wait_timeout_still_fails(self):
        class BusyOnReuse(FakeBackend):
            def __init__(self, result_path):
                super().__init__(result_path)
                self.always_busy = False

            def open_conversation(self, marker, fallback_query=None, expected_text=None):
                ok = super().open_conversation(
                    marker, fallback_query=fallback_query, expected_text=expected_text
                )
                if ok:
                    self.always_busy = True
                return ok

            def is_busy(self):
                return self.always_busy or super().is_busy()

        first = self._task("first")
        fake = BusyOnReuse(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        second = gd.create_task(
            str(self.project), "still busy", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        fake.doc_text_value = ""
        fake.sent_prompt = None
        old_wait = gd.BUSY_WAIT_SECONDS
        gd.BUSY_WAIT_SECONDS = 0.05
        try:
            gd.run_task(second["task_id"], backend_factory=lambda: fake)
        finally:
            gd.BUSY_WAIT_SECONDS = old_wait
        t = gd.load_task(second["task_id"])
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["exit_code"], 18)
        self.assertEqual(fake.new_chat_count, 1)
        self.assertIsNone(fake.sent_prompt)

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

    def test_followup_reuses_conversation_within_ttl(self):
        first = self._task("first")
        fake = FakeBackend(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        self.assertEqual(first["status"], "done")
        self.assertEqual(first["conversation_id"], first["task_id"])
        self.assertIsNotNone(first["conversation_started_at"])
        second = gd.create_task(
            str(self.project), "continue", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertTrue(second["reused_conversation"])
        self.assertEqual(second["conversation_id"], first["conversation_id"])
        self.assertEqual(second["conversation_started_at"], first["conversation_started_at"])
        desc = gd.describe_task(second)
        self.assertTrue(desc["reused_conversation"])
        self.assertEqual(desc["conversation_id"], first["task_id"])
        self.assertEqual(fake.new_chat_count, 1)
        self.assertEqual(fake.attach_count, 1)
        self.assertNotIn("忽略本对话此前所有历史消息", fake.sent_prompt)
        self.assertIn("同一任务", fake.sent_prompt)

    def test_followup_starts_new_chat_after_ttl(self):
        first = self._task("first")
        fake = FakeBackend(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        old_started = time.time() - 24 * 3600 - 1
        gd.update_task(first["task_id"], conversation_started_at=old_started)
        first = gd.load_task(first["task_id"])
        second = gd.create_task(
            str(self.project), "after ttl", kind="followup", origin_task=first, timeout_min=0.2
        )
        self.assertEqual(second["conversation_started_at"], old_started)
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertFalse(second["reused_conversation"])
        self.assertEqual(second["conversation_id"], second["task_id"])
        self.assertGreater(second["conversation_started_at"], old_started)
        self.assertEqual(fake.new_chat_count, 2)
        self.assertEqual(fake.attach_count, 2)

    def test_followup_switches_back_to_origin_conversation_when_available(self):
        first = self._task("first")
        fake = FakeBackend(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        fake.doc_text_value = ""  # user switched Gemini to another conversation
        second = gd.create_task(
            str(self.project), "different chat", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertTrue(second["reused_conversation"])
        self.assertEqual(second["conversation_id"], first["task_id"])
        self.assertEqual(fake.new_chat_count, 1)
        self.assertTrue(fake.open_conversation_calls)

    def test_followup_falls_back_to_new_chat_when_origin_cannot_be_opened(self):
        class CannotOpenOrigin(FakeBackend):
            def open_conversation(self, marker, fallback_query=None, expected_text=None):
                self.open_conversation_calls.append((marker, fallback_query))
                return False

        first = self._task("first")
        fake = CannotOpenOrigin(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        fake.doc_text_value = ""
        second = gd.create_task(
            str(self.project), "cannot open", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertFalse(second["reused_conversation"])
        self.assertEqual(second["conversation_id"], second["task_id"])
        self.assertEqual(fake.new_chat_count, 2)

    def test_dispatch_always_starts_new_conversation(self):
        first = self._task("first")
        fake = FakeBackend(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        second = self._task("second")
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertFalse(second["reused_conversation"])
        self.assertEqual(second["conversation_id"], second["task_id"])
        self.assertEqual(fake.new_chat_count, 2)

    def test_reused_conversation_restores_folder_scope(self):
        first = self._task("first")
        fake = FakeBackend(first["result_path"])
        gd.run_task(first["task_id"], backend_factory=lambda: fake)
        first = gd.load_task(first["task_id"])
        fake.folder = str(self.root / "other-folder")
        second = gd.create_task(
            str(self.project), "scope check", kind="followup", origin_task=first, timeout_min=0.2
        )
        fake.result_path = Path(second["result_path"])
        gd.run_task(second["task_id"], backend_factory=lambda: fake)
        second = gd.load_task(second["task_id"])
        self.assertEqual(second["status"], "done")
        self.assertTrue(second["reused_conversation"])
        self.assertEqual(fake.new_chat_count, 1)
        self.assertEqual(fake.attach_count, 2)
        self.assertEqual(Path(fake.folder), self.mount)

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

    def test_cancel_background_task_switches_to_its_conversation(self):
        task = self._task("cancel background", timeout_min=1)
        fake = FakeBackend(task["result_path"])
        fake.auto_done = False
        th = threading.Thread(
            target=lambda: gd.run_task(task["task_id"], backend_factory=lambda: fake),
            daemon=True,
        )
        th.start()
        deadline = time.time() + 8
        while time.time() < deadline:
            if (gd.load_task(task["task_id"]) or {}).get("status") == "running":
                break
            time.sleep(0.1)
        self.assertEqual(gd.load_task(task["task_id"])["status"], "running")
        fake.doc_text_value = "another task conversation is visible"
        gd.cancel_task(task["task_id"])
        th.join(timeout=8)
        self.assertFalse(th.is_alive())
        t = gd.load_task(task["task_id"])
        self.assertEqual(t["status"], "cancelled")
        self.assertTrue(fake.stopping)
        self.assertEqual(
            fake.open_conversation_calls,
            [(f"GDOCK-{task['task_id']}", task["task_id"])],
        )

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

            def new_chat(self, allow_busy=False):
                events.append(
                    "new_chat_ui_locked" if gd._ui_lock("probe").path.exists() else "new_chat_ui_unlocked"
                )
                super().new_chat(allow_busy=allow_busy)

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
            [
                "foreground_enter",
                "refresh",
                "new_chat_ui_locked",
                "task_mode",
                "attach_folder",
                "send_prompt",
                "foreground_exit",
            ],
        )
        self.assertFalse(gd._ui_lock("probe").path.exists())
        for i in range(gd.max_concurrent_tasks()):
            self.assertFalse(gd._slot_lock("probe", i).path.exists())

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
        self.assertIn("Gemini", by_id[1]["result"].get("instructions", ""))
        names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertEqual(names, {"dispatch", "followup", "status", "approve", "cancel"})
        tools_by_name = {t["name"]: t for t in by_id[2]["result"]["tools"]}
        self.assertIn("24 小时", tools_by_name["followup"]["description"])
        self.assertIn("新开对话", tools_by_name["dispatch"]["description"])
        self.assertIn("默认 3 个并发槽", tools_by_name["dispatch"]["description"])
        self.assertIn("GEMDOCK_MAX_CONCURRENT", tools_by_name["dispatch"]["description"])
        self.assertIn("默认 3 路", by_id[1]["result"]["instructions"])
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
