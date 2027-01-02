#!/usr/bin/env python3
"""Stdio MCP server for GemDock v0.2.0 (stdlib only, newline-delimited JSON-RPC)."""

from __future__ import annotations

import json
import math
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# When launched by path, make the sibling core module importable.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from gemdock import (  # noqa: E402
    DEFAULT_TIMEOUT_MIN,
    VERSION,
    approve_task,
    cancel_task,
    create_task,
    describe_task,
    list_tasks,
    load_task,
    spawn_worker,
    wait_for_task,
)

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_INFO = {"name": "gemdock", "version": VERSION}
SERVER_INSTRUCTIONS = (
    "仅在用户明确要求把任务派发给本机官方 Gemini 桌面端（Windows UIA，单窗口内多 Task 会话并行，默认 3 路、最高 5 路），"
    "或查询、审批、取消已有 GemDock 任务时调用。"
    "普通本地编程、检索或常规子任务请勿调用 gemdock，改用本会话工具或内置子智能体。"
)

TOOLS = [
    {
        "name": "dispatch",
        "description": (
            "通过 Windows UI Automation 把新任务派发给本机官方 Gemini 桌面端的任务模式（每次新开对话）。"
            "并发：同一 Gemini 窗口内的多个 Task 会话可同时生成；默认 3 个并发槽，可用环境变量 GEMDOCK_MAX_CONCURRENT 调整为 1–5。"
            "启动阶段用短时全局 UI 锁串行，发送后立即释放；超过并发上限的任务排队。不会打断已生成的其他会话，等待期间可同时用 status 查询。"
            "默认最多同步等待 145 秒，超时返回 running 与 task_id，不杀后台任务。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目目录（必须在 Gemini 已连接文件夹内）"},
                "brief_text": {"type": "string", "description": "任务书正文"},
                "timeout": {"type": "number", "description": "任务总超时（分钟），默认 15", "default": 15},
                "timeout_min": {"type": "number", "description": "显式分钟单位，优先于 timeout"},
                "background": {"type": "boolean", "description": "是否立即后台返回", "default": False},
                "wait_seconds": {"type": "number", "description": "同步模式最多等待秒数，默认 145，上限 165", "default": 145},
                "idle_grace_sec": {"type": "number", "description": "可选：result.md 已写入但缺 DONE 且界面空闲多久后判 incomplete；0=禁用", "default": 0},
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": (
            "继续同一任务：该任务线程距对话首条消息不足 24 小时时，会通过 Gemini 的“搜索对话内容”"
            "按唯一任务标记切回原 Task 会话并在同一对话内续办；超过 24 小时或无法定位原对话时自动新开对话，"
            "并引用原任务的 result.md 作为上下文。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "原任务 ID / conv_id"},
                "dir": {"type": "string", "description": "目标项目目录；必须与原任务一致"},
                "text": {"type": "string", "description": "追问/新要求"},
                "timeout": {"type": "number", "description": "任务总超时（分钟），默认 15", "default": 15},
                "timeout_min": {"type": "number", "description": "显式分钟单位，优先于 timeout"},
                "background": {"type": "boolean", "description": "是否立即后台返回", "default": False},
                "wait_seconds": {"type": "number", "description": "同步模式最多等待秒数，默认 145，上限 165", "default": 145},
                "idle_grace_sec": {"type": "number", "description": "可选：result.md 已写入但缺 DONE 且界面空闲多久后判 incomplete；0=禁用", "default": 0},
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 GemDock 任务状态；传 task_id 时返回该任务详情、审批卡按钮与 result.md 内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "未传 task_id 时是否返回全部历史", "default": False},
                "task_id": {"type": "string", "description": "任务 ID / conv_id"},
            },
        },
    },
    {
        "name": "approve",
        "description": (
            "对处于 needs_approval 的任务提交确认卡按钮名（例如“允许一次”“始终允许”“拒绝”）。"
            "只有任务记录中当前卡片上的按钮才被接受。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 ID"},
                "button": {"type": "string", "description": "确认卡上的精确按钮名"},
            },
            "required": ["task_id", "button"],
        },
    },
    {
        "name": "cancel",
        "description": (
            "取消排队或运行中的 GemDock 任务；worker 会在下一个轮询点切到该任务的 Task 会话，"
            "停止该会话的生成并释放并发槽位。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "任务 ID"}},
            "required": ["task_id"],
        },
    },
]


def _timeout_min(args: dict) -> float:
    raw = args.get("timeout_min")
    if raw is None:
        raw = args.get("timeout", DEFAULT_TIMEOUT_MIN)
    try:
        value = float(raw)
    except Exception as exc:
        raise ValueError("timeout 必须是大于 0 的有限数字（分钟）") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout 必须是大于 0 的有限数字（分钟）")
    return value


def _wait_seconds(args: dict) -> float:
    raw = args.get("wait_seconds", 145)
    try:
        value = float(raw)
    except Exception:
        value = 145.0
    return max(0.0, min(165.0, value))


def _dispatch(args: dict, kind: str = "dispatch", origin_task: dict | None = None) -> dict:
    if origin_task is None:
        text = args.get("brief_text")
        required = ("dir", "brief_text")
    else:
        text = args.get("text")
        required = ("conv_id", "dir", "text")
    missing = [k for k in required if not str(args.get(k) or "").strip()]
    if missing:
        raise ValueError("缺少参数：" + ", ".join(missing))
    dir_path = str(args.get("dir"))
    if origin_task and not dir_path:
        dir_path = origin_task.get("dir", "")
    task = create_task(
        dir_path,
        str(text),
        kind=kind,
        origin_task=origin_task,
        timeout_min=_timeout_min(args),
        idle_grace_sec=float(args.get("idle_grace_sec", 0) or 0),
    )
    spawn_worker(task["task_id"])
    if bool(args.get("background")):
        t = wait_for_task(task["task_id"], wait_seconds=0.5, stop_on_approval=True)
        out = {"ok": True, **describe_task(t or task)}
        out["status"] = t.get("status") if t else "queued"
        return out
    t = wait_for_task(task["task_id"], wait_seconds=_wait_seconds(args), stop_on_approval=True)
    status = t.get("status")
    out = {"ok": status == "done", **describe_task(t)}
    if status == "needs_approval":
        out["message"] = "确认卡已暂停，请先查看 approval.buttons，再调用 approve(task_id, button)。"
    elif status in ("queued", "connecting", "running"):
        out["message"] = "任务仍在后台运行；稍后用 status(task_id) 查询。"
    return out


def _followup(args: dict) -> dict:
    conv_id = str(args.get("conv_id") or "").strip()
    if not conv_id:
        raise ValueError("缺少参数：conv_id")
    origin = None
    try:
        origin = load_task(conv_id)
    except Exception:
        origin = None
    if not origin:
        for t in list_tasks():
            if t.get("conv_id") == conv_id or t.get("task_id") == conv_id:
                origin = t
                break
    if not origin:
        raise ValueError(f"找不到原任务：{conv_id}")
    if origin.get("status") != "done":
        # Allow follow-up on failed/timeout only if a partial result exists? Keep strict.
        raise ValueError(f"原任务尚未完成（status={origin.get('status')}），不能 followup")
    return _dispatch(args, kind="followup", origin_task=origin)


def _status(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    if task_id:
        t = load_task(task_id)
        if not t:
            for cand in list_tasks():
                if cand.get("conv_id") == task_id:
                    t = cand
                    break
        if not t:
            raise ValueError(f"任务不存在：{task_id}")
        return {"ok": True, **describe_task(t)}
    items = list_tasks(limit=20 if not args.get("all") else 1000, include_all=bool(args.get("all")))
    return {"ok": True, "tasks": [describe_task(t, include_result=False) for t in items]}


def call_tool(name: str, args: dict) -> dict:
    if not isinstance(args, dict):
        raise ValueError("arguments 必须是对象")
    if name == "dispatch":
        return _dispatch(args)
    if name == "followup":
        return _followup(args)
    if name == "status":
        return _status(args)
    if name == "approve":
        task_id = str(args.get("task_id") or "").strip()
        button = str(args.get("button") or "").strip()
        if not task_id or not button:
            raise ValueError("缺少参数：task_id / button")
        return approve_task(task_id, button)
    if name == "cancel":
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("缺少参数：task_id")
        return cancel_task(task_id)
    raise ValueError(f"未知工具：{name}")


_write_lock = threading.Lock()


def send(obj: dict) -> None:
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _write_lock:
        sys.stdout.write(data)
        sys.stdout.flush()


def error_response(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg: dict) -> None:
    if not isinstance(msg, dict):
        send(error_response(None, -32600, "Invalid Request"))
        return
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        params = msg.get("params") or {}
        proto = params.get("protocolVersion") if isinstance(params, dict) else None
        # Negotiate explicitly: if the host asks for a newer revision we do not
        # know, answer with one we implement instead of blindly echoing it.
        chosen = proto if proto in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        send(
            {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": chosen,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }
        )
        return
    if method in ("notifications/initialized", "initialized"):
        return
    if method == "notifications/cancelled":
        return
    if method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        return
    if method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        return
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "") if isinstance(params, dict) else ""
        args = params.get("arguments") or {} if isinstance(params, dict) else {}
        try:
            result = call_tool(name, args)
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            )
        except Exception as exc:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            )
        return
    if mid is not None:
        send(error_response(mid, -32601, f"Method not found: {method}"))


def main() -> int:
    # MCP stdio is UTF-8 with newline-delimited JSON regardless of the host's
    # locale or PYTHONUTF8 settings. On Windows, redirected stdio otherwise
    # defaults to the active ANSI code page (e.g. cp936) and emits CRLF.
    for stream, kwargs in (
        (sys.stdin, {"encoding": "utf-8", "errors": "strict", "newline": "\n"}),
        (sys.stdout, {"encoding": "utf-8", "errors": "strict", "newline": "\n", "write_through": True}),
        (sys.stderr, {"encoding": "utf-8", "errors": "backslashreplace", "newline": "\n"}),
    ):
        try:
            stream.reconfigure(**kwargs)
        except (AttributeError, ValueError, OSError):
            pass
    # Ensure detached workers and any child interpreter inherit UTF-8 too.
    os.environ.setdefault("PYTHONUTF8", "1")
    executor = ThreadPoolExecutor(max_workers=8)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                send(error_response(None, -32700, "Parse error"))
                continue
            method = msg.get("method") if isinstance(msg, dict) else None
            if method == "tools/call":
                executor.submit(handle, msg)
            else:
                handle(msg)
        executor.shutdown(wait=False, cancel_futures=False)
    except KeyboardInterrupt:
        executor.shutdown(wait=False, cancel_futures=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
