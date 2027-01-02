#!/usr/bin/env python3
"""GemDock v0.2.0: native Windows Gemini desktop MCP/CLI sub-agent.

Native-only MVP. One Gemini window hosts several Task conversations in parallel.
Workers take one of N cross-process concurrency slots (default 3, max 5); a
separate short UI-operation lock serializes foreground-sensitive actions.
The worker and CLI share JSON state files under GEMDOCK_STATE_DIR or %LOCALAPPDATA%/GemDock.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

VERSION = "0.2.0"
DEFAULT_TIMEOUT_MIN = 15.0
CONVERSATION_TTL_HOURS = 24
CONVERSATION_TTL_SECONDS = CONVERSATION_TTL_HOURS * 3600
BUSY_WAIT_SECONDS = 60.0
DEFAULT_MAX_CONCURRENT = 3
MAX_CONCURRENT_LIMIT = 5
MAX_CONCURRENT_ENV = "GEMDOCK_MAX_CONCURRENT"
TASK_DIR_NAME = ".gemini-task"
TERMINAL_STATUSES = ("done", "failed", "timeout", "cancelled", "incomplete")
ACTIVE_STATUSES = ("connecting", "running", "cancelling", "needs_approval")


class TaskCancelled(Exception):
    pass


def conversation_marker(task_id: str) -> str:
    """Unique token stored in a task's own prompt for conversation navigation."""
    return f"GDOCK-{task_id}"


def max_concurrent_tasks() -> int:
    raw = (os.environ.get(MAX_CONCURRENT_ENV) or "").strip()
    if not raw:
        return DEFAULT_MAX_CONCURRENT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT
    return max(1, min(value, MAX_CONCURRENT_LIMIT))


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def state_root() -> Path:
    raw = (os.environ.get("GEMDOCK_STATE_DIR") or "").strip()
    p = Path(raw).expanduser() if raw else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GemDock"
    p.mkdir(parents=True, exist_ok=True)
    return p


def tasks_dir() -> Path:
    p = state_root() / "tasks"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _norm_path(p: str) -> str:
    # realpath resolves Windows 8.3 short names and junctions so a connected
    # folder path from Gemini matches the resolved target directory.
    return os.path.normcase(os.path.normpath(os.path.realpath(os.path.abspath(str(p)))))


def _is_root_like(p: str) -> bool:
    n = _norm_path(p)
    drive, tail = os.path.splitdrive(n)
    stripped = n.rstrip("\\/")
    if not tail or not stripped or stripped == drive or stripped == drive + os.sep:
        return True
    try:
        if n == _norm_path(str(Path.home())):
            return True
    except Exception:
        pass
    return False


# --------------------------------------------------------------------------- #
# Connected folders and active account
# --------------------------------------------------------------------------- #

def account_alias() -> str:
    base = os.environ.get("LOCALAPPDATA") or ""
    p = Path(base) / "Google" / "Gemini" / "Config" / "account_config"
    try:
        txt = p.read_text(encoding="utf-8", errors="replace").strip().strip('"')
        lines = [ln.strip() for ln in txt.replace("\\n", "\n").splitlines() if ln.strip()]
        if not lines:
            return ""
        raw = lines[-1]
        return re.sub(r"[^A-Za-z0-9_.-]", "", raw)
    except OSError:
        return ""


def user_alias() -> str:
    for name in ("GEMDOCK_USER_ALIAS", "GEMINI_APP_RUN_USER_ALIAS"):
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    return account_alias()


def connected_folders_info() -> dict:
    base = os.environ.get("LOCALAPPDATA") or ""
    p = Path(base) / "Gemini" / "connected_folders.json"
    out = {"accounts": [], "active_alias": user_alias()}
    if not p.is_file():
        return out
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return out
    for _key, acc in (data.get("accounts") or {}).items():
        out["accounts"].append(
            {
                "alias": acc.get("userAlias", ""),
                "mounted": acc.get("mounted") or [],
                "chats": list((acc.get("byChat") or {}).keys()),
            }
        )
    return out


def connected_mounts() -> list[str]:
    info = connected_folders_info()
    accounts = info.get("accounts") or []
    active = (info.get("active_alias") or "").strip()
    mounts: list[str] = []
    if active:
        matched = [a for a in accounts if (a.get("alias") or "").strip() == active]
        for a in matched:
            mounts.extend(str(m) for m in (a.get("mounted") or []) if m)
    else:
        for a in accounts:
            mounts.extend(str(m) for m in (a.get("mounted") or []) if m)
    seen: set[str] = set()
    uniq: list[str] = []
    for m in mounts:
        key = _norm_path(m)
        if key in seen or _is_root_like(m):
            continue
        seen.add(key)
        uniq.append(str(Path(m)))
    return uniq


def resolve_mount(project_dir: str) -> dict:
    target = os.path.realpath(os.path.abspath(os.path.expanduser(str(project_dir))))
    mounts = connected_mounts()
    exact = ""
    parent = ""
    parent_len = -1
    pn = _norm_path(target)
    for m in mounts:
        mn = _norm_path(m)
        if pn == mn:
            exact = m
            break
        if pn.startswith(mn.rstrip("\\/") + os.sep) and len(mn) > parent_len:
            parent = m
            parent_len = len(mn)
    if exact:
        mode, mount = "exact", exact
    elif parent:
        mode, mount = "parent", parent
    else:
        mode, mount = "unconnected", ""
    return {
        "ok": True,
        "target_dir": target,
        "folder_mode": mode,
        "mount_dir": str(Path(mount)) if mount else "",
        "active_user_alias": user_alias(),
        "connected_folders": mounts,
    }


# --------------------------------------------------------------------------- #
# Atomic JSON state and cross-process lock
# --------------------------------------------------------------------------- #

def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{secrets.token_hex(3)}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    last_exc = None
    # Status readers may briefly hold the target file open on Windows; an
    # atomic replace then raises PermissionError. Retry briefly instead of
    # letting a status poll kill the worker.
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt == 19:
                break
            time.sleep(min(0.05 * (attempt + 1), 0.25))
        except Exception:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
    with contextlib.suppress(OSError):
        tmp.unlink()
    if last_exc is not None:
        raise last_exc


def _valid_task_id(task_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,80}", task_id or "")) and ".." not in task_id


def task_path(task_id: str) -> Path:
    if not _valid_task_id(task_id):
        raise ValueError(f"非法 task_id：{task_id!r}")
    return tasks_dir() / f"{task_id}.json"


def action_path(task_id: str) -> Path:
    return task_path(task_id).with_suffix(".action.json")


def cancel_path(task_id: str) -> Path:
    return task_path(task_id).with_suffix(".cancel")


def reconcile_task(task: dict | None, *, persist: bool = True) -> dict | None:
    """Converge orphaned active tasks whose worker PID is no longer alive."""
    if not task or not isinstance(task, dict):
        return task
    if task.get("status") not in ACTIVE_STATUSES:
        return task
    pid = task.get("pid")
    try:
        pid_int = int(pid) if pid is not None else 0
    except (TypeError, ValueError):
        pid_int = 0
    if pid_int <= 0 or _pid_alive(pid_int):
        return task
    now = time.time()
    tid = str(task.get("task_id") or "")
    rp = str(task.get("result_path") or "")
    if rp and result_is_done(rp):
        content = read_result(rp)
        task["status"] = "done"
        task["exit_code"] = 0
        task["error"] = ""
        task["approval"] = None
        task["completed_at"] = now
        task["result_chars"] = len(content)
        note = f"reconciled dead worker pid={pid_int} -> done (result.md already had DONE)"
    else:
        task["status"] = "failed"
        task["exit_code"] = 137
        task["error"] = f"worker 进程（PID {pid_int}）已异常退出，状态已自动收敛"
        task["approval"] = None
        task["completed_at"] = now
        note = f"reconciled dead worker pid={pid_int} -> failed"
    task["updated_at"] = _utc_now()
    if persist and tid and _valid_task_id(tid):
        try:
            _write_json(task_path(tid), task)
            _log(tid, note)
        except Exception:
            pass
    return task


def load_task(task_id: str, *, reconcile: bool = True) -> dict | None:
    p = task_path(task_id)
    if not p.is_file():
        return None
    data = _read_json(p)
    return reconcile_task(data) if reconcile else data


def update_task(task_id: str, **fields) -> dict:
    t = load_task(task_id, reconcile=False) or {}
    t.update(fields)
    t["updated_at"] = _utc_now()
    _write_json(task_path(task_id), t)
    return t


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        k32.GetExitCodeProcess.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            # Access denied means the process exists at another protection level;
            # do not steal its lock. ERROR_INVALID_PARAMETER means no such process.
            return ctypes.get_last_error() == 5
        try:
            code = wt.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


class FileLock:
    """Exclusive cross-process lock for one named state file."""

    def __init__(self, task_id: str, name: str = "dispatch.lock"):
        self.path = state_root() / name
        self.task_id = task_id
        self.held = False

    def _stale(self) -> tuple[bool, str]:
        info = _read_json(self.path)
        pid = info.get("pid")
        if pid:
            if not _pid_alive(int(pid)):
                return True, "owner process is not alive"
            return False, ""
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False, ""
        if age > 6 * 3600:
            return True, "lock older than 6h"
        return False, ""

    def acquire(self, timeout: float | None = None, cancelled=None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if cancelled is not None and cancelled():
                raise TaskCancelled("任务在排队等待 Gemini 派发锁时被取消")
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "pid": os.getpid(),
                            "task_id": self.task_id,
                            "started_at": _utc_now(),
                        },
                        f,
                        ensure_ascii=False,
                    )
                self.held = True
                return
            except FileExistsError:
                stale, _reason = self._stale()
                if stale:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("等待 Gemini 派发锁超时")
                time.sleep(0.25)

    def release(self) -> None:
        if not self.held:
            return
        try:
            info = _read_json(self.path)
            if int(info.get("pid") or 0) == os.getpid():
                self.path.unlink()
        except Exception:
            pass
        self.held = False


def _slot_lock(task_id: str, index: int) -> FileLock:
    return FileLock(task_id, name=f"slots/slot-{index}.lock")


def _wait_for_legacy_dispatch(task_id: str, cancel_check) -> None:
    """Wait out a task started by the old single-slot version before upgrading.

    Old workers hold dispatch.lock for their whole task and do not know about
    per-task markers or the UI lock. Letting them finish first avoids two
    different schedulers operating the same Gemini window simultaneously.
    """
    legacy = state_root() / "dispatch.lock"
    logged = False
    while legacy.exists():
        cancel_check()
        info = _read_json(legacy)
        try:
            pid = int(info.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if not pid or not _pid_alive(pid):
            return
        if not logged:
            _log(task_id, f"legacy single-slot worker pid={pid} active; waiting before taking a concurrency slot")
            logged = True
        time.sleep(0.25)


def _acquire_slot(task_id: str, cancel_check):
    """Wait for one of N concurrency slots and return (lock, index, limit)."""
    while True:
        cancel_check()
        limit = max_concurrent_tasks()
        for index in range(limit):
            lock = _slot_lock(task_id, index)
            try:
                lock.acquire(timeout=0, cancelled=cancel_check)
                return lock, index, limit
            except TimeoutError:
                continue
        time.sleep(0.2)


def _ui_lock(task_id: str) -> FileLock:
    return FileLock(task_id, name="ui.lock")


@contextlib.contextmanager
def _ui_section(task_id: str, timeout: float | None = None, cancelled=None):
    """Hold the short global UI lock; yield False when a timed acquire fails."""
    lock = _ui_lock(task_id)
    try:
        lock.acquire(timeout=timeout, cancelled=cancelled)
    except TimeoutError:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def _task_conversation_visible(backend, task_id: str) -> bool:
    marker = conversation_marker(task_id)
    checker = getattr(backend, "conversation_contains", None)
    if not callable(checker):
        return False
    try:
        return bool(checker(marker))
    except Exception:
        return False


def _task_expected_text(task: dict) -> str:
    """Brief excerpt shown in Gemini's search result for this task."""
    try:
        p = Path(str(task.get("brief_path") or ""))
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    text = re.sub(r"\s+", " ", raw).strip()
    return text[:48]


def _navigate_to_task(backend, task_id: str) -> bool:
    """Switch the shared Gemini window to this task's conversation if needed."""
    if _task_conversation_visible(backend, task_id):
        return True
    opener = getattr(backend, "open_conversation", None)
    if not callable(opener):
        return False
    marker = conversation_marker(task_id)
    task = load_task(task_id, reconcile=False) or {}
    expected = _task_expected_text(task)
    try:
        opened = bool(
            opener(marker, fallback_query=task_id, expected_text=expected)
        )
    except Exception:
        opened = False
    return opened and _task_conversation_visible(backend, task_id)


# --------------------------------------------------------------------------- #
# Task creation and prompts
# --------------------------------------------------------------------------- #

def new_task_id() -> str:
    while True:
        tid = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        if not task_path(tid).exists():
            return tid


def _rel_to_mount(path: str, mount: str) -> str:
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(mount))
    return rel.replace("\\", "/")


def _conversation_started_at(task: dict | None) -> float | None:
    """Start time of the Gemini conversation that a task belongs to."""
    if not task:
        return None
    raw = task.get("conversation_started_at")
    if raw is None:
        # Tasks created before conversation reuse tracking used sent_at.
        raw = task.get("sent_at")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def build_task_prompt(
    project_dir: Path,
    mount_dir: str,
    task_id: str,
    origin_task: dict | None = None,
    brief_text: str = "",
) -> str:
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    same = _norm_path(mount_canon) == _norm_path(proj_canon)
    rel_dir = "" if same else _rel_to_mount(proj_canon, mount_canon)
    if rel_dir in ("", "."):
        rel_dir = ""
    head = ""
    if origin_task:
        origin_id = origin_task.get("task_id", "")
        prev = f"{rel_dir}/.gemini-task/{origin_id}/result.md" if rel_dir else f".gemini-task/{origin_id}/result.md"
        prev = prev.replace("//", "/")
        head = (
            f"【任务续办·后续指令】这是同一任务线程（原任务 ID：{origin_id}）的后续指令。"
            f"上一轮结果在 {prev}，需要时可读取它补充上下文；"
            "若当前对话已有上一轮内容，请直接沿用对话上下文，不要重复已完成的工作；"
            "若当前是新对话，请依据上一轮结果文件和本轮说明继续。\n"
        )
    brief = (brief_text or "").strip()
    if brief:
        brief_block = (
            "下面是本轮任务的完整说明，请直接据此执行。brief.md 仅作存档，不要读取它。\n\n"
            f"{brief}\n\n"
        )
    else:
        brief_block = f"请读取 {rel_dir + '/' if rel_dir else ''}.gemini-task/{task_id}/brief.md 并照做。\n\n"
    continuation = (
        "（同一任务的后续指令：沿用当前对话中已有的上下文，不要重复已完成的工作；"
        "本轮结果写入本轮新的 result.md。）"
        if origin_task
        else "（独立新任务：忽略本对话此前所有历史消息，仅按本轮任务说明执行）"
    )
    marker_line = f"\n\n【GemDock 会话标记：{conversation_marker(task_id)}】"
    if same:
        result_ref = f".gemini-task/{task_id}/result.md"
        return (
            f"{head}{brief_block}工作目录是 {proj_canon}。"
            f"请分批把进度写入 {result_ref}，每做完一项追加，"
            f"全部做完最后一行单独写 DONE；回合结束前先写当前进度，未全部完成不要写 DONE。"
            f"{continuation}{marker_line}"
        )
    rel_task = f"{rel_dir}/.gemini-task/{task_id}" if rel_dir else f".gemini-task/{task_id}"
    result_ref = f"{rel_task}/result.md"
    return (
        f"{head}{brief_block}项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"请分批把进度写入 {result_ref}，"
        f"每做完一项追加，全部做完最后一行单独写 DONE；回合结束前先写当前进度，"
        f"未全部完成不要写 DONE。{continuation}{marker_line}"
    )


def _can_reuse_conversation(
    task: dict,
    origin_task: dict | None,
    backend,
    *,
    now: float | None = None,
) -> tuple[bool, str]:
    """Reuse only a verified current conversation of the same task thread."""
    if task.get("kind") != "followup" or not origin_task:
        return False, "new_task"
    started = _conversation_started_at(origin_task)
    if started is None:
        return False, "conversation_start_unknown"
    now = time.time() if now is None else now
    if now - started >= CONVERSATION_TTL_SECONDS:
        return False, "ttl_expired"
    checker = getattr(backend, "conversation_contains", None)
    if not callable(checker):
        return False, "backend_cannot_verify_conversation"
    origin_id = str(origin_task.get("task_id") or "")
    marker = conversation_marker(origin_id) if origin_id else ""
    try:
        visible = bool(marker and checker(marker))
    except Exception:
        visible = False
    if not visible:
        return False, "origin_not_in_current_conversation"
    return True, "same_conversation"


def create_task(
    dir_path: str,
    brief_text: str,
    *,
    kind: str = "dispatch",
    origin_task: dict | None = None,
    timeout_min: float = DEFAULT_TIMEOUT_MIN,
    idle_grace_sec: float = 0.0,
) -> dict:
    project_dir = Path(dir_path).expanduser().resolve()
    if not project_dir.is_dir():
        raise ValueError(f"目标项目目录不存在：{project_dir}")
    if not (brief_text or "").strip():
        raise ValueError("brief_text 不能为空")
    if not isinstance(timeout_min, (int, float)) or not math.isfinite(timeout_min) or timeout_min <= 0:
        raise ValueError("timeout 必须是大于 0 的有限数字（分钟）")
    if not isinstance(idle_grace_sec, (int, float)) or not math.isfinite(idle_grace_sec) or idle_grace_sec < 0:
        raise ValueError("idle_grace_sec 必须是大于等于 0 的有限数字（秒）")
    mount = resolve_mount(str(project_dir))
    if not mount["mount_dir"]:
        raise ValueError(
            "目标目录不在 Gemini 当前账号的已连接文件夹内；请先在 Gemini 任务模式中连接该文件夹。已连接："
            + ("、".join(mount["connected_folders"]) or "无")
        )
    if origin_task:
        origin_dir = os.path.realpath(str(origin_task.get("dir") or ""))
        if origin_dir and _norm_path(origin_dir) != _norm_path(str(project_dir)):
            raise ValueError("followup 的 dir 必须与原任务一致")
    task_id = new_task_id()
    task_dir = project_dir / TASK_DIR_NAME / task_id
    task_dir.mkdir(parents=True, exist_ok=False)
    brief_path = task_dir / "brief.md"
    prompt_path = task_dir / "prompt.md"
    result_path = task_dir / "result.md"
    brief_path.write_text(brief_text.strip() + "\n", encoding="utf-8")
    prompt = build_task_prompt(
        project_dir,
        mount["mount_dir"],
        task_id,
        origin_task=origin_task,
        brief_text=brief_text,
    )
    prompt_path.write_text(prompt, encoding="utf-8")
    record = {
        "task_id": task_id,
        "kind": kind,
        "status": "queued",
        "dir": str(project_dir),
        "mount_dir": mount["mount_dir"],
        "task_dir": str(task_dir),
        "brief_path": str(brief_path),
        "prompt_path": str(prompt_path),
        "result_path": str(result_path),
        "conv_id": task_id,
        "conversation_id": (
            (origin_task.get("conversation_id") or origin_task.get("task_id"))
            if origin_task
            else task_id
        ),
        "conversation_started_at": _conversation_started_at(origin_task) if origin_task else None,
        "reused_conversation": False,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "timeout_min": float(timeout_min),
        "idle_grace_sec": float(idle_grace_sec),
        "origin_task": (origin_task or {}).get("task_id", ""),
        "pid": None,
        "slot_index": None,
        "exit_code": None,
        "error": "",
        "approval": None,
        "last_ui_model": None,
        "last_ui_excerpt": "",
        "log_path": str(tasks_dir() / f"{task_id}.log"),
    }
    _write_json(task_path(task_id), record)
    return record


def result_is_done(path: str | Path) -> bool:
    p = Path(path)
    if not p.is_file():
        return False
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return False
    return lines[-1].strip("`*_ \t\r") == "DONE"


def read_result(path: str | Path, max_chars: int = 100_000) -> str:
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return raw if len(raw) <= max_chars else raw[:max_chars] + "\n…[truncated]"


def _log(task_id: str, msg: str) -> None:
    p = tasks_dir() / f"{task_id}.log"
    try:
        with p.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def spawn_worker(task_id: str) -> int:
    log_path = tasks_dir() / f"{task_id}.log"
    logf = open(log_path, "ab", buffering=0)
    env = os.environ.copy()
    env["GEMDOCK_STATE_DIR"] = str(state_root())
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    p = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_worker", task_id],
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=subprocess.STDOUT,
        close_fds=True,
        creationflags=flags,
        env=env,
        cwd=str(Path(__file__).resolve().parent),
    )
    logf.close()
    return int(p.pid)


# --------------------------------------------------------------------------- #
# Worker
# --------------------------------------------------------------------------- #

def _exit_code_for(exc: Exception) -> int:
    name = type(exc).__name__
    mapping = {
        "WindowNotFound": 11,
        "PageNotReady": 10,
        "TaskModeFailed": 12,
        "FolderAttachError": 12,
        "DraftPresent": 17,
        "BusyError": 18,
        "SendFailed": 14,
        "MaybeSent": 14,
    }
    return mapping.get(name, 1)


def _capture_ui_diagnostics(backend, task_id: str, *, refresh: bool) -> dict:
    if backend is None or not hasattr(backend, "capture_ui_diagnostics"):
        return {}
    try:
        diag = backend.capture_ui_diagnostics(max_chars=800, refresh=refresh) or {}
    except Exception as exc:
        _log(task_id, f"ui diagnostics capture failed: {exc}")
        return {}
    model = diag.get("model")
    excerpt = str(diag.get("excerpt") or "").strip()
    if model or excerpt:
        preview = excerpt.replace("\n", " ")[:200]
        _log(task_id, f"ui diagnostics: model={model or '(unknown)'} excerpt={preview!r}")
    out = {}
    if model is not None:
        out["last_ui_model"] = model
    if excerpt:
        out["last_ui_excerpt"] = excerpt
    return out


def _wait_for_gemini_idle(backend, task_id: str, cancel_check) -> bool:
    """Wait out transient post-task busy without holding Gemini foreground."""
    deadline = time.monotonic() + BUSY_WAIT_SECONDS
    next_refresh = 0.0
    logged = False
    while True:
        cancel_check()
        try:
            busy = bool(backend.is_busy())
        except Exception:
            busy = True
        if not busy:
            if logged:
                _log(task_id, "Gemini idle after busy wait")
            return True
        if not logged:
            _log(task_id, f"Gemini busy on target conversation; waiting up to {BUSY_WAIT_SECONDS:g}s for idle")
            logged = True
        now = time.monotonic()
        if now >= next_refresh:
            refresh = getattr(backend, "refresh_foreground", None)
            if callable(refresh):
                try:
                    refresh(settle=0.5)
                except Exception as exc:
                    _log(task_id, f"busy-wait refresh failed: {exc}")
                next_refresh = time.monotonic() + 10.0
                try:
                    busy = bool(backend.is_busy())
                except Exception:
                    busy = True
                if not busy:
                    _log(task_id, "Gemini idle after busy wait")
                    return True
            else:
                next_refresh = now + 10.0
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def run_task(task_id: str, backend_factory=None) -> None:
    """Run one task inside its own worker process."""
    task = load_task(task_id)
    if not task:
        _log(task_id, "task not found")
        return
    slot = None
    backend = None
    cancel_file = cancel_path(task_id)

    def check_cancel():
        if cancel_file.exists():
            raise TaskCancelled("任务已被用户取消")

    try:
        _wait_for_legacy_dispatch(task_id, lambda: cancel_file.exists())
        slot, slot_index, limit = _acquire_slot(task_id, lambda: cancel_file.exists())
        update_task(
            task_id,
            status="connecting",
            pid=os.getpid(),
            started_at=time.time(),
            slot_index=slot_index,
            approval=None,
            error="",
        )
        _log(task_id, f"acquired concurrency slot {slot_index + 1}/{limit}; connecting native Gemini")
        origin_task = (
            load_task(str(task.get("origin_task") or ""), reconcile=False)
            if task.get("origin_task")
            else None
        )
        with _ui_section(task_id, cancelled=lambda: cancel_file.exists()):
            if backend_factory is None:
                from gemdock_uia import NativeGemini

                backend = NativeGemini(state_root())
            else:
                backend = backend_factory()
            backend.connect(warm=True, timeout=15.0)
            _log(task_id, "connected via UIA (AutoSetFocus=0)")
            # One foreground session covers the launch sequence. The global UI
            # lock is released immediately after sending so other conversations
            # can be launched while this one generates in the background.
            fg_session = (
                backend.foreground_session()
                if hasattr(backend, "foreground_session")
                else contextlib.nullcontext()
            )
            with fg_session:
                if hasattr(backend, "refresh_foreground"):
                    backend.refresh_foreground()
                    _log(task_id, "UI state refreshed")
                check_cancel()
                st = backend.editor_state()
                if not st.get("blank"):
                    from gemdock_uia import DraftPresent

                    raise DraftPresent("Gemini 输入框当前有未发送草稿，派发前已中止以保护草稿")
                check_cancel()
                reuse = False
                reason = "new_task"
                if task.get("kind") == "followup" and origin_task:
                    started = _conversation_started_at(origin_task)
                    origin_id = str(origin_task.get("task_id") or "")
                    prompt_path = Path(str(origin_task.get("prompt_path") or ""))
                    marker_supported = False
                    if origin_id and prompt_path.is_file():
                        try:
                            marker_supported = conversation_marker(origin_id) in prompt_path.read_text(
                                encoding="utf-8", errors="replace"
                            )
                        except OSError:
                            marker_supported = False
                    if (
                        started is not None
                        and time.time() - started < CONVERSATION_TTL_SECONDS
                        and origin_id
                        and marker_supported
                    ):
                        if not _task_conversation_visible(backend, origin_id):
                            opener = getattr(backend, "open_conversation", None)
                            opened = False
                            if callable(opener):
                                try:
                                    opened = bool(
                                        opener(
                                            conversation_marker(origin_id),
                                            fallback_query=origin_id,
                                            expected_text=_task_expected_text(origin_task or {}),
                                        )
                                    )
                                except Exception as exc:
                                    _log(task_id, f"conversation navigation failed: {exc}")
                            _log(task_id, f"origin conversation navigation: {opened}")
                        reuse, reason = _can_reuse_conversation(task, origin_task, backend)
                    else:
                        if started is None:
                            reason = "conversation_start_unknown"
                        elif time.time() - started >= CONVERSATION_TTL_SECONDS:
                            reason = "ttl_expired"
                        else:
                            reason = "origin_marker_missing"
                _log(task_id, f"conversation reuse decision: {reuse} reason={reason}")
                update_task(task_id, status="running")
                now = time.time()
                if reuse:
                    thread_id = str(
                        (origin_task or {}).get("conversation_id")
                        or (origin_task or {}).get("task_id")
                        or task_id
                    )
                    started = _conversation_started_at(origin_task) or now
                    update_task(
                        task_id,
                        conversation_id=thread_id,
                        conversation_started_at=started,
                        reused_conversation=True,
                    )
                    _log(task_id, f"reusing conversation {thread_id}")
                    if not _wait_for_gemini_idle(backend, task_id, check_cancel):
                        from gemdock_uia import BusyError

                        raise BusyError(
                            f"目标 Gemini 会话正在生成回答；等待 {BUSY_WAIT_SECONDS:g}s 后仍繁忙，已中止；不会打断用户"
                        )
                else:
                    # Another conversation may be generating while we open a
                    # fresh Task conversation in the same Gemini window.
                    backend.new_chat(allow_busy=True)
                    _log(task_id, "new chat opened")
                    update_task(
                        task_id,
                        conversation_id=task_id,
                        conversation_started_at=now,
                        reused_conversation=False,
                    )
                    check_cancel()
                    backend.ensure_task_mode()
                    _log(task_id, "task mode ensured")
                    if backend.is_busy():
                        if hasattr(backend, "refresh_foreground"):
                            backend.refresh_foreground(settle=0.5)
                        if backend.is_busy():
                            from gemdock_uia import BusyError

                            raise BusyError("新建对话后界面仍显示正在生成，未发送任务")
                check_cancel()
                ensure_folder = getattr(backend, "ensure_folder_attached", None)
                if callable(ensure_folder):
                    ensure_folder(task.get("mount_dir") or "")
                else:
                    backend.attach_folder(task.get("mount_dir") or "")
                _log(task_id, f"folder scope ensured: {task.get('mount_dir')}")
                check_cancel()
                # Never overwrite a draft in the target conversation.
                st2 = backend.editor_state()
                if not st2.get("blank"):
                    from gemdock_uia import DraftPresent

                    raise DraftPresent("目标对话输入框不是空白，为保护草稿已中止")
                prompt = Path(task["prompt_path"]).read_text(encoding="utf-8")
                try:
                    backend.send_prompt(prompt, cancel_check=lambda: cancel_file.exists())
                except Exception as exc:
                    if isinstance(exc, TaskCancelled) or type(exc).__name__ == "OperationCancelled":
                        raise TaskCancelled(str(exc)) from exc
                    raise
                update_task(task_id, sent_at=time.time())

        _log(task_id, "prompt sent; waiting for result.md")
        result_path = Path(task["result_path"])
        deadline = time.time() + float(task.get("timeout_min") or DEFAULT_TIMEOUT_MIN) * 60.0
        idle_grace_sec = float(task.get("idle_grace_sec") or 0.0)
        last_result_mtime = None
        last_idle_check_at = 0.0
        last_heartbeat = 0.0
        last_cancel_log = 0.0
        while True:
            if cancel_file.exists():
                now = time.time()
                navigated_ok = False
                stop_ok = True
                with _ui_section(task_id, timeout=0.5) as got:
                    if got:
                        try:
                            if hasattr(backend, "refresh_foreground"):
                                backend.refresh_foreground(settle=0.5)
                            own = _task_conversation_visible(backend, task_id)
                            if not own:
                                own = _navigate_to_task(backend, task_id)
                                if own:
                                    _log(task_id, "cancel: navigated to task conversation")
                            if own:
                                navigated_ok = True
                                card = backend.confirmation_card()
                                if card and card.get("negative"):
                                    try:
                                        backend.approve(card["negative"][0])
                                    except Exception as exc:
                                        _log(task_id, f"cancel deny click failed: {exc}")
                                elif hasattr(backend, "stop_generation"):
                                    try:
                                        stopped = backend.stop_generation(timeout=10.0)
                                        if not stopped:
                                            stop_ok = False
                                        _log(task_id, f"stop_generation result: {stopped}")
                                    except Exception as exc:
                                        stop_ok = False
                                        _log(task_id, f"stop_generation error: {exc}")
                                if hasattr(backend, "refresh_foreground"):
                                    backend.refresh_foreground(settle=0.5)
                                if not _task_conversation_visible(backend, task_id):
                                    stop_ok = False
                                blocking = not stop_ok
                                try:
                                    if backend.confirmation_card() is not None:
                                        blocking = True
                                except Exception:
                                    blocking = True
                                try:
                                    if backend.is_busy():
                                        blocking = True
                                except Exception:
                                    blocking = True
                                try:
                                    if hasattr(backend, "stop_confirmation_pending") and backend.stop_confirmation_pending():
                                        blocking = True
                                except Exception:
                                    blocking = True
                                if not blocking:
                                    update_task(
                                        task_id,
                                        status="cancelled",
                                        exit_code=130,
                                        error="用户取消",
                                        approval=None,
                                        completed_at=now,
                                    )
                                    _log(task_id, "cancelled by user; generation/confirmation card is idle")
                                    return
                            else:
                                stop_ok = False
                                _log(task_id, "cancel pending: task conversation not visible; will retry")
                        except Exception as exc:
                            stop_ok = False
                            _log(task_id, f"cancel attempt failed: {exc}")
                update_task(
                    task_id,
                    status="cancelling",
                    approval=None,
                    error=(
                        "取消中：Gemini 仍在生成、停止确认框或审批卡尚未关闭"
                        if navigated_ok
                        else "取消中：正在定位并切换到该任务的 Task 会话"
                    ),
                )
                if now - last_cancel_log >= 5:
                    last_cancel_log = now
                    _log(task_id, "cancel pending; still busy/stop-confirmation/approval card or conversation not located")
                time.sleep(1.0)
                continue
            if result_is_done(result_path):
                content = read_result(result_path)
                update_task(
                    task_id,
                    status="done",
                    exit_code=0,
                    error="",
                    approval=None,
                    completed_at=time.time(),
                    result_chars=len(content),
                )
                _log(task_id, f"done: result.md has DONE ({len(content)} chars)")
                return
            now = time.time()
            if now >= deadline:
                diag = {}
                if _task_conversation_visible(backend, task_id):
                    with _ui_section(task_id, timeout=0.5) as got:
                        if got:
                            try:
                                if _task_conversation_visible(backend, task_id):
                                    diag = _capture_ui_diagnostics(backend, task_id, refresh=True)
                            except Exception as exc:
                                _log(task_id, f"timeout diagnostics failed: {exc}")
                update_task(
                    task_id,
                    status="timeout",
                    exit_code=124,
                    error="等待 Gemini 写出 result.md 超时；不会自动重试，已写入的部分保留",
                    approval=None,
                    completed_at=now,
                    **diag,
                )
                _log(task_id, "timeout waiting for result.md")
                return
            card = None
            current = load_task(task_id) or task
            if _task_conversation_visible(backend, task_id):
                with _ui_section(task_id, timeout=0.75) as got:
                    if got:
                        try:
                            if _task_conversation_visible(backend, task_id):
                                card = backend.confirmation_card()
                                current = load_task(task_id) or task
                                if card:
                                    if current.get("status") != "needs_approval":
                                        update_task(task_id, status="needs_approval", approval=card)
                                        current = load_task(task_id) or current
                                        _log(task_id, f"needs approval: {card.get('buttons')}")
                                    ap = action_path(task_id)
                                    if ap.is_file():
                                        action = _read_json(ap)
                                        try:
                                            ap.unlink()
                                        except OSError:
                                            pass
                                        button = str(action.get("button") or "")
                                        if button not in (card.get("buttons") or []):
                                            _log(task_id, f"ignored invalid approval button: {button!r}")
                                        else:
                                            try:
                                                ok = backend.approve(button)
                                            except Exception as exc:
                                                ok = False
                                                _log(task_id, f"approve click error: {exc}")
                                            if ok:
                                                if button in (card.get("negative") or []):
                                                    update_task(
                                                        task_id,
                                                        status="failed",
                                                        exit_code=19,
                                                        error=f"用户拒绝/取消确认卡（{button}）",
                                                        approval=None,
                                                        completed_at=time.time(),
                                                    )
                                                    _log(task_id, f"negative confirmation clicked: {button}")
                                                    return
                                                update_task(task_id, status="running", approval=None)
                                                _log(task_id, f"approval clicked: {button}")
                                            else:
                                                _log(task_id, f"approval button click failed: {button}")
                                else:
                                    if current.get("status") == "needs_approval":
                                        update_task(task_id, status="running", approval=None)
                                        _log(task_id, "confirmation card disappeared; resumed wait")
                                    if action_path(task_id).is_file():
                                        try:
                                            action_path(task_id).unlink()
                                        except OSError:
                                            pass
                        except Exception as exc:
                            _log(task_id, f"confirmation card check failed: {exc}")
            # Optional UX guard: never mark a DONE-less partial result as success.
            # In multi-conversation mode it only checks the task's own visible
            # conversation; a background task is left to the normal timeout/DONE path.
            if card is None and result_path.is_file() and idle_grace_sec > 0:
                try:
                    result_mtime = result_path.stat().st_mtime
                except OSError:
                    result_mtime = None
                if result_mtime is not None:
                    quiet_for = now - result_mtime
                    if result_mtime != last_result_mtime:
                        last_result_mtime = result_mtime
                        last_idle_check_at = 0.0
                    due = quiet_for >= idle_grace_sec and (
                        last_idle_check_at <= 0.0 or now - last_idle_check_at >= idle_grace_sec
                    )
                    if due:
                        last_idle_check_at = now
                        still_busy = True
                        fresh_card = None
                        stop_dialog = False
                        own_grace = _task_conversation_visible(backend, task_id)
                        if own_grace:
                            with _ui_section(task_id, timeout=0.75) as got:
                                if got:
                                    try:
                                        if _task_conversation_visible(backend, task_id):
                                            if hasattr(backend, "refresh_foreground"):
                                                backend.refresh_foreground(settle=0.5)
                                            if _task_conversation_visible(backend, task_id):
                                                fresh_card = backend.confirmation_card()
                                                if hasattr(backend, "stop_confirmation_pending"):
                                                    stop_dialog = bool(backend.stop_confirmation_pending())
                                                still_busy = bool(backend.is_busy())
                                            else:
                                                own_grace = False
                                        else:
                                            own_grace = False
                                    except Exception as exc:
                                        _log(task_id, f"idle_grace foreground confirmation failed: {exc}")
                        if not own_grace:
                            still_busy = True
                        if (not still_busy) and fresh_card is None and not stop_dialog:
                            diag = _capture_ui_diagnostics(backend, task_id, refresh=False) if own_grace else {}
                            update_task(
                                task_id,
                                status="incomplete",
                                exit_code=16,
                                error=(
                                    f"result.md 已静默 {idle_grace_sec:g}s 但末行不是 DONE；"
                                    "前置确认 Gemini 空闲后保留部分结果，不判成功，释放并发槽位"
                                ),
                                approval=None,
                                completed_at=now,
                                **diag,
                            )
                            _log(task_id, "idle_grace reached without DONE; foreground-confirmed idle; marked incomplete")
                            return
                        _log(
                            task_id,
                            f"idle_grace check skipped: own_conversation={own_grace} busy={still_busy} "
                            f"card={bool(fresh_card)} stop_dialog={stop_dialog}",
                        )
                else:
                    last_result_mtime = None
                    last_idle_check_at = 0.0
            else:
                last_result_mtime = None
                last_idle_check_at = 0.0
            if now - last_heartbeat >= 10:
                last_heartbeat = now
                update_task(task_id)
            time.sleep(1.0)
    except Exception as exc:
        cancelled_task = isinstance(exc, TaskCancelled) or type(exc).__name__ == "OperationCancelled"
        code = 130 if cancelled_task else _exit_code_for(exc)
        update_task(
            task_id,
            status="cancelled" if cancelled_task else "failed",
            exit_code=code,
            error="用户取消" if cancelled_task else f"{type(exc).__name__}: {exc}",
            approval=None,
            completed_at=time.time(),
        )
        _log(task_id, f"{'cancelled' if cancelled_task else 'failed'} code={code}: {type(exc).__name__}: {exc}")
    finally:
        with _suppress():
            action_path(task_id).unlink()
        with _suppress():
            cancel_path(task_id).unlink()
        if slot is not None:
            slot.release()

class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return True


# --------------------------------------------------------------------------- #
# Query/approval helpers shared by CLI and MCP
# --------------------------------------------------------------------------- #

def list_tasks(limit: int = 50, include_all: bool = True) -> list[dict]:
    items = []
    for p in tasks_dir().glob("*.json"):
        if p.name.endswith((".action.json", ".cancel.json")):
            continue
        t = _read_json(p)
        if t.get("task_id"):
            items.append(reconcile_task(t))
    items.sort(key=lambda t: str(t.get("updated_at") or t.get("created_at") or ""), reverse=True)
    return items if include_all else items[:limit]


def describe_task(task: dict, include_result: bool = True, max_result_chars: int = 100_000) -> dict:
    out = {
        k: task.get(k)
        for k in (
            "task_id",
            "kind",
            "conv_id",
            "conversation_id",
            "conversation_started_at",
            "reused_conversation",
            "status",
            "slot_index",
            "dir",
            "mount_dir",
            "result_path",
            "created_at",
            "updated_at",
            "started_at",
            "sent_at",
            "completed_at",
            "timeout_min",
            "exit_code",
            "error",
            "approval",
            "origin_task",
            "last_ui_model",
            "last_ui_excerpt",
        )
    }
    rp = Path(str(task.get("result_path") or ""))
    out["result_exists"] = rp.is_file()
    if include_result and rp.is_file():
        out["result"] = read_result(rp, max_result_chars)
        out["result_done"] = result_is_done(rp)
    return out


def wait_for_task(task_id: str, wait_seconds: float | None = None, stop_on_approval: bool = True) -> dict:
    deadline = None if wait_seconds is None else time.monotonic() + max(0.0, wait_seconds)
    while True:
        t = load_task(task_id) or {}
        status = t.get("status")
        if status in TERMINAL_STATUSES:
            return t
        if stop_on_approval and status == "needs_approval":
            return t
        if deadline is not None and time.monotonic() >= deadline:
            return t
        time.sleep(0.25)


def approve_task(task_id: str, button: str) -> dict:
    task = load_task(task_id)
    if not task:
        raise ValueError(f"任务不存在：{task_id}")
    if task.get("status") != "needs_approval":
        raise ValueError(f"任务当前不在等待确认状态（status={task.get('status')}）")
    approval = task.get("approval") or {}
    allowed = approval.get("buttons") or []
    if button not in allowed:
        raise ValueError(f"按钮不在当前确认卡允许列表内：{button!r}；可用：{allowed}")
    _write_json(action_path(task_id), {"button": button, "task_id": task_id, "created_at": _utc_now()})
    return {"ok": True, "task_id": task_id, "button": button, "message": "approval queued for worker"}


def cancel_task(task_id: str) -> dict:
    task = load_task(task_id)
    if not task:
        raise ValueError(f"任务不存在：{task_id}")
    if task.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "task_id": task_id, "status": task.get("status"), "message": "任务已是终态"}
    _write_json(cancel_path(task_id), {"task_id": task_id, "created_at": _utc_now(), "pid": os.getpid()})
    return {"ok": True, "task_id": task_id, "status": "cancelling", "message": "取消请求已写入；worker 会在下一个轮询点切到该任务会话并停止生成，随后释放并发槽位"}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_check(args) -> int:
    from gemdock_uia import quick_check

    res = quick_check(warm=bool(args.warm))
    if args.json:
        _print_json(res)
    else:
        print(f"GemDock {VERSION}")
        print(f"  Gemini 桌面端 : {res.get('exe') or '未安装'}")
        print(f"  窗口          : {res.get('window') or '未找到'}")
        print(f"  UIA 树就绪    : {res.get('uia_tree_ready')}")
        print(f"  输入框        : {res.get('editor_found')}")
        print(f"  当前账号      : {res.get('active_user_alias') or '(未知)'}")
        print(f"  已连接目录    : {res.get('connected_folders') or []}")
        print(f"  当前模型      : {res.get('current_model') or '(未读取)'}")
        if res.get("error"):
            print(f"  说明          : {res['error']}")
    return 0 if res.get("uia_tree_ready") else 11


def cmd_setup(args) -> int:
    """Explicitly install the only non-stdlib dependency into the state dir."""
    libdir = state_root() / "pylibs"
    libdir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-q",
            "--disable-pip-version-check",
            "--target",
            str(libdir),
            "comtypes",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()[-500:]
        if args.json:
            _print_json({"ok": False, "error": msg})
        else:
            print(f"comtypes 安装失败：{msg}", file=sys.stderr)
        return 1
    if args.json:
        _print_json({"ok": True, "pylibs": str(libdir)})
    else:
        print(f"comtypes 已安装到 {libdir}")
    return 0


def cmd_resolve_mount(args) -> int:
    res = resolve_mount(args.dir)
    if args.json:
        _print_json(res)
    else:
        print(f"folder_mode={res['folder_mode']} mount_dir={res['mount_dir']} alias={res['active_user_alias']}")
    return 0


def _submit_new_task(args, kind="dispatch", origin_task=None, brief_text=None) -> dict:
    if brief_text is None:
        if getattr(args, "brief", None):
            brief_text = Path(args.brief).read_text(encoding="utf-8-sig")
        else:
            brief_text = args.brief_text
    timeout_min = float(getattr(args, "timeout_min", None) or getattr(args, "timeout", None) or DEFAULT_TIMEOUT_MIN)
    idle_grace_sec = float(getattr(args, "idle_grace_sec", 0) or 0)
    task = create_task(
        args.dir,
        brief_text,
        kind=kind,
        origin_task=origin_task,
        timeout_min=timeout_min,
        idle_grace_sec=idle_grace_sec,
    )
    spawn_worker(task["task_id"])
    return task


def _finish_cli_submit(task: dict, args, wait_seconds: float | None) -> int:
    tid = task["task_id"]
    if getattr(args, "background", False):
        if args.json:
            _print_json(
                {
                    "ok": True,
                    "task_id": tid,
                    "conv_id": task["conv_id"],
                    "conversation_id": task.get("conversation_id"),
                    "status": "queued",
                    "result_path": task["result_path"],
                }
            )
        else:
            print(
                f"task_id={tid} conv_id={task['conv_id']} "
                f"conversation_id={task.get('conversation_id', '')} status=queued"
            )
        return 0
    t = wait_for_task(tid, wait_seconds=wait_seconds, stop_on_approval=True)
    status = t.get("status")
    if args.json:
        _print_json({"ok": status == "done", **describe_task(t)})
    if status == "done":
        if not args.json:
            print(str(t.get("result_path")))
        return 0
    if status == "needs_approval":
        if not args.json:
            print(f"task_id={tid} needs_approval buttons={t.get('approval', {}).get('buttons')}")
            print(f"approve: python gemdock.py approve --task-id {tid} --button \"<按钮名>\"")
        return 19
    if status == "cancelled":
        if not args.json:
            print(f"task_id={tid} status=cancelled")
        return 1
    if status == "incomplete":
        if not args.json:
            print(f"task_id={tid} status=incomplete; {t.get('error')}")
        return 1
    if not args.json:
        print(f"task_id={tid} status={status} error={t.get('error')}")
    return 1


def cmd_dispatch(args) -> int:
    try:
        task = _submit_new_task(args)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    return _finish_cli_submit(task, args, args.wait_seconds)


def cmd_followup(args) -> int:
    origin = None
    for cand in (args.conv_id, args.task_id):
        if cand and _valid_task_id(cand):
            origin = load_task(cand)
            if origin:
                break
    if not origin and (args.conv_id or args.task_id):
        wanted = args.conv_id or args.task_id
        for t in list_tasks():
            if t.get("conv_id") == wanted or t.get("task_id") == wanted:
                origin = t
                break
    if not origin:
        print(f"错误：找不到原任务：{args.conv_id or args.task_id}", file=sys.stderr)
        return 2
    if not args.dir:
        args.dir = origin.get("dir")
    try:
        task = _submit_new_task(args, kind="followup", origin_task=origin, brief_text=args.text)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    return _finish_cli_submit(task, args, args.wait_seconds)


def cmd_status(args) -> int:
    if args.task_id:
        t = load_task(args.task_id)
        if not t:
            print(f"错误：任务不存在：{args.task_id}", file=sys.stderr)
            return 2
        if args.json:
            _print_json(describe_task(t))
        else:
            print(f"task_id={t.get('task_id')} status={t.get('status')} dir={t.get('dir')}")
            if t.get("error"):
                print(f"error={t.get('error')}")
            if t.get("last_ui_model"):
                print(f"last_ui_model={t.get('last_ui_model')}")
            if t.get("last_ui_excerpt"):
                print(f"last_ui_excerpt={t.get('last_ui_excerpt')[:300]}")
            if t.get("approval"):
                print(f"needs_approval buttons={t['approval'].get('buttons')}")
            if t.get("result_path"):
                print(f"result_path={t.get('result_path')}")
        return 0
    items = list_tasks(limit=20 if not args.all else 1000, include_all=bool(args.all))
    if args.json:
        _print_json({"ok": True, "tasks": [describe_task(t, include_result=False) for t in items]})
    else:
        for t in items[: (1000 if args.all else 20)]:
            print(f"{t.get('task_id')} {t.get('status')} {t.get('dir')} {t.get('error') or ''}")
    return 0


def cmd_approve(args) -> int:
    try:
        res = approve_task(args.task_id, args.button)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(res)
    else:
        print(f"已提交审批：{args.task_id} -> {args.button}")
    return 0


def cmd_cancel(args) -> int:
    try:
        res = cancel_task(args.task_id)
    except Exception as exc:
        if args.json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        _print_json(res)
    else:
        print(f"已提交取消：{args.task_id}（{res.get('status')}）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gemdock", description="GemDock v0.2.0 native Windows Gemini desktop sub-agent")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="只读检查 Gemini 桌面端与 UIA 状态")
    c.add_argument("--warm", action="store_true", help="必要时短暂激活 Gemini 以启用 Chromium UIA 树（随后还原前台窗口）")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_check)

    st = sub.add_parser("setup", help="把 comtypes 安装到状态目录（显式安装；MCP 运行期不再静默安装）")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_setup)

    r = sub.add_parser("resolve-mount", help="解析目录属于哪个已连接文件夹")
    r.add_argument("--dir", required=True)
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_resolve_mount)

    d = sub.add_parser("dispatch", help="派发新任务到原生 Gemini 任务模式（新对话）")
    d.add_argument("--dir", required=True)
    d.add_argument("--brief", help="任务书文件路径")
    d.add_argument("--brief-text", help="任务书正文（与 --brief 二选一）")
    d.add_argument("--background", action="store_true")
    d.add_argument("--timeout-min", "--timeout", dest="timeout_min", type=float, default=DEFAULT_TIMEOUT_MIN)
    d.add_argument("--idle-grace-sec", type=float, default=0.0, help="result.md 已写入但缺 DONE 且界面空闲多久后判 incomplete；0=禁用")
    d.add_argument("--wait-seconds", type=float, default=None, help="前台等待秒数；默认一直等到终态或 needs_approval")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_dispatch)

    f = sub.add_parser("followup", help="继续同一任务（24h 内且当前对话可确认时复用，否则新对话）")
    f.add_argument("--conv-id", help="原任务 ID / conv_id")
    f.add_argument("--task-id", help="原任务 ID（可选别名）")
    f.add_argument("--dir", help="目标目录（默认沿用原任务）")
    f.add_argument("--text", required=True, help="追问正文")
    f.add_argument("--background", action="store_true")
    f.add_argument("--timeout-min", "--timeout", dest="timeout_min", type=float, default=DEFAULT_TIMEOUT_MIN)
    f.add_argument("--idle-grace-sec", type=float, default=0.0)
    f.add_argument("--wait-seconds", type=float, default=None)
    f.add_argument("--json", action="store_true")
    f.set_defaults(func=cmd_followup)

    s = sub.add_parser("status", help="查看任务状态")
    s.add_argument("--task-id")
    s.add_argument("--all", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    a = sub.add_parser("approve", help="对当前确认卡提交批准/拒绝按钮")
    a.add_argument("--task-id", required=True)
    a.add_argument("--button", required=True)
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_approve)

    x = sub.add_parser("cancel", help="取消排队或运行中的任务（best-effort 停止生成）")
    x.add_argument("--task-id", required=True)
    x.add_argument("--json", action="store_true")
    x.set_defaults(func=cmd_cancel)

    w = sub.add_parser("_worker", help=argparse.SUPPRESS)
    w.add_argument("task_id")
    w.set_defaults(func=lambda args: (run_task(args.task_id), 0)[1])

    m = sub.add_parser("mcp", help="启动 stdio MCP 服务")
    m.set_defaults(func=lambda args: (os.execv(sys.executable, [sys.executable, str(Path(__file__).with_name("gemdock_mcp.py"))]), 0)[1])
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
