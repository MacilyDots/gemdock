"""Windows UI Automation backend for the official Gemini desktop app.

Design constraints:
- Use CUIAutomation8 (IUIAutomation2) with AutoSetFocus=0.
- Prefer ValuePattern/TogglePattern/InvokePattern/ExpandCollapsePattern over SendInput.
- Chromium does not expose its web UIA tree while the window has never been activated.
  `connect(warm=True)` therefore performs one temporary foreground activation and restores
  the previous foreground window. Subsequent operations stay in the background.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import sys
import time
from pathlib import Path


class UiaError(RuntimeError):
    pass


class WindowNotFound(UiaError):
    pass


class PageNotReady(UiaError):
    pass


class DraftPresent(UiaError):
    pass


class BusyError(UiaError):
    pass


class SendFailed(UiaError):
    pass


class MaybeSent(UiaError):
    pass


class OperationCancelled(UiaError):
    pass


class TaskModeFailed(UiaError):
    pass


class FolderAttachError(UiaError):
    pass


TASK_BUTTON_NAMES = ("任务", "Task", "Tasks")
CHAT_BUTTON_NAMES = ("对话", "Chat")
NEW_CHAT_NAMES = ("发起新对话", "New chat", "发起新任务", "New task")
SEND_BUTTON_NAMES = ("发送", "Send", "Submit", "提交")
STOP_PREFIXES = ("停止", "Stop")
PLACEHOLDERS = {
    "",
    "接着提问",
    "描述任务",
    "问问 Gemini",
    "你想研究什么？",
    "输入提示",
    "Ask Gemini",
    "Describe a task",
    "Describe your task",
    "What's on your mind?",
    "Start a task",
    "Ask anything",
}
TASK_PLACEHOLDERS = ("描述任务", "Describe a task", "Describe your task", "Start a task")
CONFIRM_MARKERS = (
    "要运行吗",
    "是否允许",
    "需要你的批准",
    "需要您的批准",
    "Do you want to run",
    "wants to run",
    "requires your approval",
    "Approve or deny",
)
CONFIRM_POSITIVE = (
    "允许",
    "允许一次",
    "始终允许",
    "同意",
    "批准",
    "继续",
    "Allow",
    "Allow once",
    "Always allow",
    "Approve",
    "Run",
    "Continue",
)
CONFIRM_NEGATIVE = ("拒绝", "不允许", "取消", "Deny", "Decline", "Reject", "Cancel")
# Clicking the main "停止回答" button opens a second confirmation dialog on
# Gemini 1.29.3: “要取消生成回答吗？” with “不要” / “是，取消”. Cancelling is
# not complete until the affirmative button of this specific dialog is clicked.
STOP_CONFIRM_MARKERS = (
    "要取消生成回答吗",
    "要停止生成回答吗",
    "取消生成回答",
    "Cancel generation",
    "Cancel generating",
    "Cancel the response",
    "Cancel this response",
    "Stop generating?",
)
STOP_CONFIRM_BUTTONS = (
    "是，取消",
    "是,取消",
    "Yes, cancel",
    "Yes, cancel generation",
    "Stop generating",
    "Stop response",
    "停止生成",
    "取消生成",
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

# Explicit signatures: ctypes defaults to c_int, which truncates 64-bit HWND/HANDLE.
_user32.GetForegroundWindow.restype = wt.HWND
_user32.SetForegroundWindow.argtypes = [wt.HWND]
_user32.SetForegroundWindow.restype = wt.BOOL
_user32.BringWindowToTop.argtypes = [wt.HWND]
_user32.BringWindowToTop.restype = wt.BOOL
_user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
_user32.AttachThreadInput.restype = wt.BOOL
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wt.BOOL
_user32.SwitchToThisWindow.argtypes = [wt.HWND, wt.BOOL]
_user32.SwitchToThisWindow.restype = None
_user32.IsIconic.argtypes = [wt.HWND]
_user32.IsIconic.restype = wt.BOOL
_user32.IsWindowVisible.argtypes = [wt.HWND]
_user32.IsWindowVisible.restype = wt.BOOL
_user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.c_void_p]
_user32.GetWindowThreadProcessId.restype = wt.DWORD
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
_user32.EnumWindows.restype = wt.BOOL
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
_user32.GetCursorPos.restype = wt.BOOL
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wt.BOOL
_user32.mouse_event.argtypes = [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p]
_user32.mouse_event.restype = None
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wt.DWORD


def _tasklist_gemini_pids() -> set[int]:
    pids: set[int] = set()
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Gemini.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs" if os.name == "nt" else "utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in proc.stdout.splitlines():
            parts = [p.strip().strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                pids.add(int(parts[1]))
    except Exception:
        pass
    return pids


def find_gemini_window() -> dict | None:
    """Find a top-level Gemini.exe Chromium window without activating it."""
    pids = _tasklist_gemini_pids()
    if not pids:
        return None
    candidates: list[dict] = []

    def _cb(hwnd, _lp):
        try:
            pid = wt.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in pids:
                return True
            cls = ctypes.create_unicode_buffer(128)
            _user32.GetClassNameW(hwnd, cls, 128)
            if cls.value != "Chrome_WidgetWin_1":
                return True
            title = ctypes.create_unicode_buffer(256)
            _user32.GetWindowTextW(hwnd, title, 256)
            t = title.value.strip()
            if t not in ("Gemini", "Google Gemini") and not t.endswith(" - Google Gemini"):
                return True
            candidates.append(
                {
                    "hwnd": int(hwnd),
                    "pid": int(pid.value),
                    "title": t,
                    "class": cls.value,
                    "visible": bool(_user32.IsWindowVisible(hwnd)),
                    "minimized": bool(_user32.IsIconic(hwnd)),
                }
            )
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    except Exception:
        return None
    if not candidates:
        return None
    # Prefer the visible main window titled "Gemini"; never attach to the hidden
    # "Google Gemini" preload window when a visible main window exists.
    candidates.sort(
        key=lambda c: (
            not c["visible"],
            c["minimized"],
            c["title"] != "Gemini",
            c["title"] != "Google Gemini",
        )
    )
    return candidates[0]


def app_executable() -> Path | None:
    base = os.environ.get("LOCALAPPDATA") or ""
    root = Path(base) / "Google" / "Gemini"
    if not root.is_dir():
        return None
    candidates = []
    for d in root.iterdir():
        if d.is_dir() and d.name.startswith("app-"):
            exe = d / "Gemini.exe"
            if exe.is_file():
                candidates.append(exe)
    if not candidates:
        return None

    def _version_key(p: Path):
        m = re.search(r"(\d+(?:\.\d+)+)", p.parent.name)
        return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)

    return sorted(candidates, key=_version_key)[-1]


def _pattern(element, pattern_id: int, interface):
    try:
        obj = element.GetCurrentPattern(pattern_id)
        if obj is None:
            return None
        return obj.QueryInterface(interface)
    except Exception:
        return None


class NativeGemini:
    """Small UIA driver tailored to the current Windows Gemini desktop UI."""

    def __init__(self, state_dir: Path | None = None, allow_mouse: bool = False):
        self.state_dir = Path(state_dir) if state_dir else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GemDock"
        self.allow_mouse = bool(allow_mouse or os.environ.get("GEMDOCK_ALLOW_MOUSE") == "1")
        self.uia = None
        self.UIA = None
        self.hwnd = 0
        self.root = None
        self.window = None

    # ------------------------------------------------------------------ #
    # Dependency + attachment
    # ------------------------------------------------------------------ #

    def _load(self):
        if self.uia is not None:
            return
        libdir = self.state_dir / "pylibs"
        if libdir.is_dir() and str(libdir) not in sys.path:
            sys.path.insert(0, str(libdir))
        try:
            import comtypes  # noqa: F401
            import comtypes.client  # noqa: F401
        except ImportError:
            if os.environ.get("GEMDOCK_AUTO_INSTALL") != "1":
                raise PageNotReady(
                    "缺少 comtypes。请先运行 `python gemdock.py setup` 安装到状态目录；"
                    "或显式设置 GEMDOCK_AUTO_INSTALL=1 允许运行期安装。"
                )
            libdir.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--target", str(libdir), "comtypes"],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                raise PageNotReady("缺少 comtypes，自动安装失败：" + (proc.stderr or proc.stdout or "").strip()[-300:])
            if str(libdir) not in sys.path:
                sys.path.insert(0, str(libdir))
            import comtypes  # noqa: F401
            import comtypes.client  # noqa: F401
        import comtypes.client

        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA

        try:
            uia = comtypes.client.CreateObject(
                "{E22AD333-B25F-460C-83D0-0581107395C9}", interface=UIA.IUIAutomation2
            )
        except Exception as exc:
            raise PageNotReady(f"无法创建 CUIAutomation8：{exc}") from exc
        try:
            uia.AutoSetFocus = 0
        except Exception as exc:
            raise PageNotReady(f"无法设置 UIA AutoSetFocus=0：{exc}") from exc
        self.uia = uia
        self.UIA = UIA

    def connect(self, warm: bool = False, timeout: float = 8.0) -> "NativeGemini":
        self._load()
        info = find_gemini_window()
        if not info:
            raise WindowNotFound("未找到运行中的 Gemini 桌面应用窗口（Gemini.exe）")
        self.window = info
        self.hwnd = info["hwnd"]
        self.root = self.uia.ElementFromHandle(self.hwnd)
        if self._wait_editor(min(3.0, timeout)):
            return self
        if not warm:
            raise PageNotReady(
                "已找到 Gemini 窗口，但 Chromium 网页 UIA 树尚未启用；请先点击一次 Gemini 窗口，或使用 check --warm 做一次性预热"
            )
        with self._temporary_foreground():
            # Re-acquire the root after activation so the now-exposed web tree is visible.
            self.root = self.uia.ElementFromHandle(self.hwnd)
            if self._wait_editor(timeout):
                return self
        raise PageNotReady("Gemini 窗口已激活，但等待输入框超时（可能仍在加载或停留在登录页）")

    def _wait_editor(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.editor() is not None:
                    return True
                self.doc_element()
            except Exception:
                pass
            time.sleep(0.3)
        return self.editor() is not None

    def refresh_foreground(self, settle: float = 0.8) -> None:
        """Briefly foreground Gemini so Chromium flushes pending DOM updates.

        While Gemini stays in the background, the UIA tree can keep showing a
        stale "停止回答" button and omit the final answer after a task has
        actually finished (verified on 1.29.3). Restores the previous
        foreground window on exit.
        """
        with self._temporary_foreground():
            self.root = self.uia.ElementFromHandle(self.hwnd)
            time.sleep(settle)

    @contextlib.contextmanager
    def foreground_session(self):
        """Hold one foreground activation across nested helpers.

        Inner _temporary_foreground calls observe Gemini already in front and
        therefore do not restore the previous window; only this outer session
        restores it at the end.
        """
        with self._temporary_foreground():
            yield

    @contextlib.contextmanager
    def _temporary_foreground(self):
        prev = int(_user32.GetForegroundWindow() or 0)
        was_iconic = bool(_user32.IsIconic(self.hwnd))
        try:
            if was_iconic:
                _user32.ShowWindow(self.hwnd, 9)  # SW_RESTORE
                time.sleep(0.25)
            if int(_user32.GetForegroundWindow() or 0) != self.hwnd:
                cur_tid = _kernel32.GetCurrentThreadId()
                fg = int(_user32.GetForegroundWindow() or 0)
                fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
                if fg_tid:
                    _user32.AttachThreadInput(cur_tid, fg_tid, True)
                _user32.BringWindowToTop(self.hwnd)
                _user32.SetForegroundWindow(self.hwnd)
                if fg_tid:
                    _user32.AttachThreadInput(cur_tid, fg_tid, False)
                time.sleep(0.4)
                if int(_user32.GetForegroundWindow() or 0) != self.hwnd:
                    with contextlib.suppress(Exception):
                        _user32.SwitchToThisWindow(self.hwnd, True)
                    time.sleep(0.3)
            yield
        finally:
            try:
                if prev and prev != self.hwnd:
                    _user32.SetForegroundWindow(prev)
                if was_iconic:
                    _user32.ShowWindow(self.hwnd, 6)  # SW_MINIMIZE
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Element lookups
    # ------------------------------------------------------------------ #

    def _find_all(self, control_type: int) -> list:
        if self.root is None:
            return []
        try:
            cond = self.uia.CreatePropertyCondition(self.UIA.UIA_ControlTypePropertyId, control_type)
            arr = self.root.FindAll(self.UIA.TreeScope_Descendants, cond)
            return [arr.GetElement(i) for i in range(arr.Length)]
        except Exception:
            return []

    def buttons(self) -> list[tuple[str, str, object]]:
        out = []
        try:
            for e in self._find_all(50000):
                out.append(((e.CurrentName or "").strip(), (e.CurrentClassName or ""), e))
        except Exception:
            pass
        return out

    def hyperlinks(self) -> list[tuple[str, str, object]]:
        out = []
        try:
            for e in self._find_all(50005):
                out.append(((e.CurrentName or "").strip(), (e.CurrentClassName or ""), e))
        except Exception:
            pass
        return out

    def editor(self):
        edits = self._find_all(50004)
        for e in edits:
            try:
                cls = e.CurrentClassName or ""
                name = (e.CurrentName or "").strip()
                if name in ("搜索对话内容", "Search conversations", "Search chats"):
                    continue
                if "ql-editor" in cls or any(k in name for k in ("为 Gemini 输入提示", "Ask Gemini", "Ask anything")):
                    return e
            except Exception:
                continue
        for e in edits:
            try:
                if (e.CurrentName or "").strip() not in (
                    "搜索对话内容",
                    "Search conversations",
                    "Search chats",
                ):
                    return e
            except Exception:
                continue
        return None

    def doc_element(self):
        docs = self._find_all(50030)
        for d in docs:
            try:
                if (d.CurrentAutomationId or "") == "RootWebArea":
                    return d
            except Exception:
                pass
        return docs[0] if docs else None

    def doc_text(self) -> str:
        d = self.doc_element()
        if d is None:
            return ""
        try:
            tp = _pattern(d, 10014, self.UIA.IUIAutomationTextPattern)
            if tp is None:
                return ""
            return tp.DocumentRange.GetText(-1) or ""
        except Exception:
            return ""

    def conversation_contains(self, marker: str) -> bool:
        """Whether the current Gemini conversation still shows a prior task marker."""
        marker = str(marker or "").strip()
        if not marker:
            return False
        # A search overlay can echo a marker from its query/results. Never treat
        # that as proof that the conversation behind it is the task's own.
        if self._search_edit() is not None:
            return False
        try:
            return marker in self.doc_text()
        except Exception:
            return False

    def _search_edit(self):
        for e in self._find_all(50004):
            try:
                if (e.CurrentName or "").strip() in (
                    "搜索对话内容",
                    "Search conversations",
                    "Search chats",
                ):
                    return e
            except Exception:
                pass
        return None

    def _close_search_overlay(self) -> bool:
        if self._search_edit() is None:
            return True
        for nm, cls, e in self.buttons():
            if nm not in ("关闭", "Close") or "WinCaptionButton" in (cls or ""):
                continue
            try:
                if self._invoke(e):
                    time.sleep(0.3)
                    return self._search_edit() is None
            except Exception:
                pass
            try:
                with self._temporary_foreground():
                    if self._real_mouse_click(e):
                        time.sleep(0.3)
                        return self._search_edit() is None
            except Exception:
                pass
        return self._search_edit() is None

    def _search_result_links(self) -> list:
        out = []
        for nm, cls, e in self.hyperlinks():
            if not nm:
                continue
            if "x1n2onr6" not in (cls or "") or "gem-nav-list-item" in (cls or ""):
                continue
            out.append((nm, e))
        return out

    def _search_conversations(
        self, query: str, timeout: float = 8.0, expected_text: str | None = None
    ) -> list:
        """Open the conversation search overlay, query it, and return result links."""
        edit = self._search_edit()
        already_open = edit is not None
        if not already_open:
            control = None
            for nm, _cls, e in self.buttons() + self.hyperlinks():
                if nm in ("搜索对话内容", "Search conversations", "Search chats"):
                    control = e
                    break
            if control is None:
                raise PageNotReady("找不到“搜索对话内容”入口")
            invoked = False
            try:
                invoked = bool(self._invoke(control))
            except Exception:
                invoked = False
            deadline = time.monotonic() + (1.5 if invoked else 0.0)
            while edit is None and time.monotonic() < deadline:
                time.sleep(0.2)
                edit = self._search_edit()
            if edit is None:
                # Background Invoke can return success without opening the
                # overlay on a conversation page. Fall back to a real click.
                with self._temporary_foreground():
                    self._real_mouse_click(control)
                deadline = time.monotonic() + 5.0
                while edit is None and time.monotonic() < deadline:
                    time.sleep(0.2)
                    edit = self._search_edit()
            if edit is None:
                raise PageNotReady("搜索对话内容面板未打开")
        vp = _pattern(edit, 10002, self.UIA.IUIAutomationValuePattern)
        if vp is None:
            raise PageNotReady("搜索框不支持 ValuePattern")
        vp.SetValue(query)
        if already_open:
            # Changing an already-open query may briefly leave the previous
            # result links in the tree; give the web app a beat to refresh.
            time.sleep(0.5)
        expected = re.sub(r"\s+", " ", str(expected_text or "")).strip()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            links = self._search_result_links()
            if links:
                if expected:
                    filtered = [
                        (nm, e)
                        for nm, e in links
                        if expected in re.sub(r"\s+", " ", nm or "")
                    ]
                    if filtered:
                        return filtered
                else:
                    return links
            time.sleep(0.25)
        return []

    def _try_search_query(
        self, query: str, marker: str, timeout: float = 8.0, expected_text: str | None = None
    ) -> bool:
        try:
            links = self._search_conversations(
                query, timeout=min(6.0, timeout), expected_text=expected_text
            )
        except Exception:
            return False
        # A unique conversation marker normally yields one hit. Try a few in
        # case the client ranks another conversation containing the same task
        # id first, but only accept a conversation that actually has the marker.
        for idx in range(min(3, len(links))):
            if idx > 0:
                try:
                    links = self._search_conversations(
                        query, timeout=4.0, expected_text=expected_text
                    )
                except Exception:
                    break
                if idx >= len(links):
                    break
            target = links[idx][1]
            for method in ("real", "invoke"):
                clicked = False
                try:
                    if method == "real":
                        with self._temporary_foreground():
                            clicked = bool(self._real_mouse_click(target))
                    else:
                        clicked = bool(self._invoke(target))
                except Exception:
                    clicked = False
                if not clicked:
                    continue
                deadline = time.monotonic() + (4.0 if method == "real" else 2.0)
                while time.monotonic() < deadline:
                    if self._search_edit() is None and marker in self.doc_text():
                        return True
                    time.sleep(0.2)
                # If the overlay closed without reaching the marker, we are on
                # a different conversation; do not click blindly again.
                if self._search_edit() is None:
                    break
        return False

    def open_conversation(
        self,
        marker: str,
        fallback_query: str | None = None,
        timeout: float = 12.0,
        expected_text: str | None = None,
    ) -> bool:
        """Switch the single Gemini window to the conversation containing marker.

        The marker is a GDOCK-<task_id> token placed in each task prompt. It is
        unique to the conversation that originally received that task, unlike
        the bare task id which followup prompts also mention as their origin.
        """
        marker = str(marker or "").strip()
        if not marker:
            return False
        with self._temporary_foreground():
            if self._search_edit() is not None:
                self._close_search_overlay()
            if self._search_edit() is None and marker in self.doc_text():
                return True
            queries = [marker]
            fallback = str(fallback_query or "").strip()
            if fallback and fallback != marker:
                queries.append(fallback)
            for query in queries:
                if self._search_edit() is not None:
                    self._close_search_overlay()
                if self._try_search_query(
                    query, marker, timeout=timeout, expected_text=expected_text
                ):
                    if self._search_edit() is not None:
                        self._close_search_overlay()
                    return True
            if self._search_edit() is not None:
                self._close_search_overlay()
            return False

    def editor_state(self) -> dict:
        edit = self.editor()
        if edit is None:
            raise PageNotReady("未找到 Gemini 输入框")
        value = ""
        read_ok = False
        try:
            vp = _pattern(edit, 10002, self.UIA.IUIAutomationValuePattern)
            if vp is not None:
                value = (vp.CurrentValue or "").replace("\r", "").rstrip("\n")
                read_ok = True
            cls = edit.CurrentClassName or ""
        except Exception:
            cls = ""
        # If value cannot be read, never claim "blank": that would put a user's
        # unsent draft at risk. Callers abort when blank is false.
        blank = bool(read_ok and value.strip() in PLACEHOLDERS)
        return {"element": edit, "value": value, "blank": blank, "read_ok": read_ok}

    def named_element(self, names: tuple[str, ...], types=(50000, 50005)):
        wanted = set(names)
        for t in types:
            items = self.buttons() if t == 50000 else self.hyperlinks() if t == 50005 else []
            for nm, _cls, e in items:
                if nm in wanted:
                    return e, nm
        return None, ""

    def stop_button(self):
        for nm, _cls, e in self.buttons():
            if nm.startswith(STOP_PREFIXES):
                return e, nm
        return None, ""

    def is_busy(self) -> bool:
        return self.stop_button()[0] is not None

    def task_states(self) -> dict[str, bool]:
        out = {}
        for nm, _cls, e in self.buttons():
            if nm in TASK_BUTTON_NAMES or nm in CHAT_BUTTON_NAMES:
                tp = _pattern(e, 10015, self.UIA.IUIAutomationTogglePattern)
                if tp is not None:
                    try:
                        out[nm] = bool(tp.CurrentToggleState)
                    except Exception:
                        pass
        return out

    def _is_clean_landing(self) -> bool:
        states = self.task_states()
        if not any(n in states for n in TASK_BUTTON_NAMES):
            return False
        try:
            return bool(self.editor_state()["blank"])
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # UI operations
    # ------------------------------------------------------------------ #

    def _invoke(self, element) -> bool:
        inv = _pattern(element, 10000, self.UIA.IUIAutomationInvokePattern)
        if inv is None:
            return False
        inv.Invoke()
        return True

    def new_chat(self, timeout: float = 15.0, allow_busy: bool = False) -> None:
        if self._search_edit() is not None:
            self._close_search_overlay()
        if self._is_clean_landing():
            return
        stop_el, stop_nm = self.stop_button()
        if stop_el is not None and not allow_busy:
            raise BusyError(f"Gemini 当前正在生成（{stop_nm}），不会打断")

        def _find_new_chat():
            el, nm = self.named_element(NEW_CHAT_NAMES, types=(50005, 50000))
            if el is None:
                for link_nm, _cls, link_el in self.hyperlinks():
                    if "发起新对话" in link_nm or "New chat" in link_nm:
                        el, nm = link_el, link_nm
                        break
            return el, nm

        def _wait_landing(seconds: float) -> bool:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if self._is_clean_landing():
                    return True
                time.sleep(0.15)
            return self._is_clean_landing()

        el, nm = _find_new_chat()
        if el is None:
            raise PageNotReady("找不到“发起新对话”控件；界面可能改版或侧栏被隐藏")
        # Background Invoke often returns success without navigating the SPA. Try it
        # briefly, then fall back to a temporary foreground activation, restoring the
        # previous foreground window immediately after navigation.
        try:
            self._invoke(el)
        except Exception:
            pass
        if _wait_landing(1.5):
            return
        with self._temporary_foreground():
            el2, _nm2 = _find_new_chat()
            if el2 is None:
                raise PageNotReady("临时前置后找不到“发起新对话”控件")
            invoked = False
            try:
                invoked = bool(self._invoke(el2))
            except Exception as exc:
                invoked = False
            if invoked and _wait_landing(min(2.0, timeout)):
                return
            # Background Invoke has been observed to report success without
            # navigating this SPA. A real click while briefly foregrounded is
            # the reliable path for switching away from a generating chat.
            el3, _nm3 = _find_new_chat()
            if el3 is None:
                raise PageNotReady("临时前置后找不到“发起新对话”控件")
            try:
                clicked = bool(self._real_mouse_click(el3))
            except Exception as exc:
                clicked = False
            if clicked and _wait_landing(timeout):
                return
        raise PageNotReady("已点击新建对话，但页面没有回到可用的空白新对话")

    def ensure_task_mode(self, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task_el = None
            for nm, _cls, e in self.buttons():
                if nm in TASK_BUTTON_NAMES:
                    task_el = e
                    break
            if task_el is not None:
                tp = _pattern(task_el, 10015, self.UIA.IUIAutomationTogglePattern)
                if tp is not None:
                    try:
                        if bool(tp.CurrentToggleState):
                            return
                        tp.Toggle()
                        # Wait for the second render after toggling; never toggle blindly
                        # again inside this attempt.
                        verify_deadline = time.monotonic() + 3.0
                        while time.monotonic() < verify_deadline:
                            time.sleep(0.2)
                            for nm2, _cls2, e2 in self.buttons():
                                if nm2 in TASK_BUTTON_NAMES:
                                    tp2 = _pattern(e2, 10015, self.UIA.IUIAutomationTogglePattern)
                                    if tp2 is not None and bool(tp2.CurrentToggleState):
                                        return
                        continue
                    except Exception:
                        pass
            time.sleep(0.2)
        # Placeholder fallback: the task landing page starts with 描述任务.
        try:
            if self.editor_state()["value"].strip() in TASK_PLACEHOLDERS:
                return
        except Exception:
            pass
        raise TaskModeFailed("无法切换到 Gemini 任务（Task）模式")

    def _wait_folder_chip(self, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for nm, cls, e in self.buttons():
                if "folder-chip" in cls:
                    return e, nm
            time.sleep(0.2)
        return None, ""

    def _folder_menu_items(self):
        out = []
        # UIA_ListItemControlTypeId=50007, UIA_MenuItemControlTypeId=50011.
        # Include Button as a conservative fallback; class filter still applies.
        for t in (50007, 50011, 50000):
            for e in self._find_all(t):
                try:
                    cls = e.CurrentClassName or ""
                    if "folder-menu-item" in cls:
                        out.append(((e.CurrentName or "").strip(), e))
                except Exception:
                    pass
        return out

    def _mouse_click(self, element) -> bool:
        if not self.allow_mouse:
            return False
        return self._real_mouse_click(element)

    def _real_mouse_click(self, element) -> bool:
        """Send a real click and restore the user's cursor. Used only for
        controls whose UIA patterns are proven ineffective (folder selector).
        Caller must ensure the Gemini window is foreground."""
        try:
            r = element.CurrentBoundingRectangle
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if cx <= 0 and cy <= 0:
                return False
            pt = wt.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetCursorPos(int(cx), int(cy))
            time.sleep(0.08)
            _user32.mouse_event(0x0002, 0, 0, 0, 0)
            time.sleep(0.05)
            _user32.mouse_event(0x0004, 0, 0, 0, 0)
            time.sleep(0.05)
            _user32.SetCursorPos(pt.x, pt.y)
            return True
        except Exception:
            return False

    def _clear_attached_folders(self, timeout: float = 6.0) -> None:
        """Remove all already-attached folders so the task sees only the target mount."""
        deadline = time.monotonic() + timeout
        for _ in range(6):
            doc = self.doc_text()
            clear_el = None
            for nm, cls, e in self.buttons():
                if "clear-folder-button" in cls or nm in ("移除附加的文件夹", "Remove attached folders", "Remove folder"):
                    clear_el = e
                    break
            marker_present = "移除附加的文件夹" in doc or "Remove attached folders" in doc
            if clear_el is None and not marker_present:
                return
            if clear_el is None:
                if time.monotonic() >= deadline:
                    raise FolderAttachError("检测到已附加的文件夹，但找不到移除按钮")
                time.sleep(0.2)
                continue
            if not self._invoke(clear_el) and not self._mouse_click(clear_el):
                raise FolderAttachError("无法移除已附加的文件夹，拒绝继续以免扩大读写范围")
            time.sleep(0.25)
        raise FolderAttachError("多次移除后仍检测到已附加的文件夹")

    @staticmethod
    def _folder_item_matches(name: str, mount_path: str, base: str) -> bool:
        n = os.path.normcase((name or "").strip()).replace("/", "\\")
        m = os.path.normcase(os.path.normpath(mount_path)).replace("/", "\\").rstrip("\\")
        b = os.path.normcase(base).strip("\\")
        if not n:
            return False
        if n == m or n.endswith("\\" + m) or (m and m in n):
            return True
        if not b:
            return False
        # Accept exact basename, optionally wrapped by app decorations like "Agent（已连接）".
        return n == b or n.startswith(b + "（") or n.startswith(b + " (") or n.endswith("\\" + b)

    def _open_folder_menu(self, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            chip, _chip_name = self._wait_folder_chip(min(2.0, max(0.2, deadline - time.monotonic())))
            if chip is None:
                last_err = "folder-chip not found"
                time.sleep(0.2)
                continue
            ec = _pattern(chip, 10005, self.UIA.IUIAutomationExpandCollapsePattern)
            try:
                if ec is not None:
                    ec.Expand()
                elif not (self._invoke(chip) or self._mouse_click(chip)):
                    last_err = "folder-chip has no Expand/Invoke pattern"
                    time.sleep(0.3)
                    continue
            except Exception as exc:
                last_err = f"expand failed: {exc}"
                time.sleep(0.3)
                continue
            settle_end = min(deadline, time.monotonic() + 2.5)
            while time.monotonic() < settle_end:
                items = self._folder_menu_items()
                if items:
                    return items, chip
                time.sleep(0.15)
            last_err = "no folder menu items after expand"
            if ec is not None:
                with contextlib.suppress(Exception):
                    ec.Collapse()
            time.sleep(0.4)
        raise FolderAttachError(f"打开文件夹选择器后没有找到已连接文件夹列表（{last_err}）")

    def attach_folder(self, mount_path: str, timeout: float = 15.0) -> None:
        mount_path = str(mount_path)
        base = os.path.basename(os.path.normpath(mount_path)).lower()
        deadline = time.monotonic() + timeout
        # Strict scope: never leave unrelated folders attached to a dispatched task.
        self._clear_attached_folders()

        def is_attached() -> bool:
            doc = self.doc_text()
            _chip2, chip_name2 = self._wait_folder_chip(0.5)
            return "移除附加的文件夹" in doc and bool(base) and base in chip_name2.lower()

        # Attempt 1 (background, no focus theft): Expand + SelectionItem.Select.
        # On Gemini 1.29.3 this only closes the menu and does not attach the
        # folder, but keep it as a cheap first try for future app versions.
        items, chip = self._open_folder_menu(min(5.0, timeout))
        target = None
        target_name = ""
        for nm, e in items:
            if self._folder_item_matches(nm, mount_path, base):
                target, target_name = e, nm
                break
        if target is None:
            names = "、".join(nm for nm, _ in items)[:300]
            raise FolderAttachError(f"已连接文件夹列表中没有 {mount_path}（可见：{names}）")
        sel = _pattern(target, 10010, self.UIA.IUIAutomationSelectionItemPattern)
        if sel is not None:
            self._select(sel, target)
        elif not self._invoke(target):
            self._mouse_click(target)
        verify_deadline = time.monotonic() + min(2.5, max(0.5, timeout))
        while time.monotonic() < verify_deadline:
            if is_attached():
                return
            time.sleep(0.2)

        # Attempt 2 (verified on Gemini 1.29.3): both the chip and the menu item
        # need real mouse clicks. UIA Select/Invoke and Expand do not attach.
        # Gemini is briefly brought to the foreground and the previous
        # foreground window is restored by _temporary_foreground.
        try:
            remaining = max(2.0, deadline - time.monotonic())
            with self._temporary_foreground():
                if int(_user32.GetForegroundWindow() or 0) != self.hwnd:
                    raise FolderAttachError("无法将 Gemini 临时切到前台以点击文件夹选择器")
                # Close any leftover background-opened menu, then click the chip
                # itself so the popup is created by a real pointer event.
                if self._folder_menu_items():
                    with contextlib.suppress(Exception):
                        self._real_key_escape()
                    time.sleep(0.2)
                chip2, _cn = self._wait_folder_chip(2.0)
                if chip2 is None:
                    raise FolderAttachError("找不到文件夹选择按钮（folder-chip）")
                if not self._real_mouse_click(chip2):
                    raise FolderAttachError("无法点击文件夹选择按钮")
                opened = []
                open_deadline = time.monotonic() + 4.0
                while time.monotonic() < open_deadline:
                    opened = self._folder_menu_items()
                    if opened:
                        break
                    time.sleep(0.15)
                if not opened:
                    raise FolderAttachError("点击文件夹按钮后没有出现已连接文件夹列表")
                target2 = None
                target_name2 = ""
                for nm, e in opened:
                    if self._folder_item_matches(nm, mount_path, base):
                        target2, target_name2 = e, nm
                        break
                if target2 is None:
                    names = "、".join(nm for nm, _ in opened)[:300]
                    raise FolderAttachError(f"已连接文件夹列表中没有 {mount_path}（可见：{names}）")
                if not self._real_mouse_click(target2):
                    raise FolderAttachError(f"无法点击文件夹 {target_name2}")
                verify_deadline = time.monotonic() + min(8.0, remaining)
                while time.monotonic() < verify_deadline:
                    if is_attached():
                        return
                    time.sleep(0.2)
            raise FolderAttachError(f"选择文件夹 {target_name} 后未确认附件生效")
        finally:
            chip3, _ = self._wait_folder_chip(0.2)
            ec2 = _pattern(chip3, 10005, self.UIA.IUIAutomationExpandCollapsePattern) if chip3 is not None else None
            if ec2 is not None and self._folder_menu_items():
                with contextlib.suppress(Exception):
                    ec2.Collapse()

    def attached_folders(self) -> list[str]:
        return [
            (nm or "").strip()
            for nm, cls, _e in self.buttons()
            if "folder-chip" in (cls or "")
        ]

    def ensure_folder_attached(self, mount_path: str, timeout: float = 15.0) -> None:
        """Skip reattaching only when exactly the target folder is already attached."""
        mount_path = str(mount_path)
        base = os.path.basename(os.path.normpath(mount_path)).lower()
        chips = self.attached_folders()
        if len(chips) == 1 and self._folder_item_matches(chips[0], mount_path, base):
            return
        self.attach_folder(mount_path, timeout=timeout)

    def _real_key_escape(self) -> bool:
        """Tap Escape via keybd_event (no physical text input)."""
        VK_ESCAPE = 0x1B
        _user32.keybd_event(VK_ESCAPE, 0, 0, 0)
        time.sleep(0.05)
        _user32.keybd_event(VK_ESCAPE, 0, 2, 0)
        return True

    def _select(self, sel, target) -> bool:
        try:
            sel.Select()
            return True
        except Exception:
            return False

    def send_prompt(self, prompt: str, timeout: float = 25.0, cancel_check=None) -> None:
        if cancel_check is not None and cancel_check():
            raise OperationCancelled("取消请求在发送前到达")
        st = self.editor_state()
        if not st["blank"]:
            raise DraftPresent("Gemini 输入框里有未发送草稿，为保护草稿已中止；不会清空或覆盖")
        stop_el, stop_nm = self.stop_button()
        if stop_el is not None:
            raise BusyError(f"Gemini 当前正在生成（{stop_nm}），不会打断")
        edit = st["element"]
        vp = _pattern(edit, 10002, self.UIA.IUIAutomationValuePattern)
        if vp is None:
            raise SendFailed("输入框不支持 ValuePattern，无法在后台写入提示词")
        try:
            vp.SetValue(prompt)
        except Exception as exc:
            raise SendFailed(f"写入输入框失败：{exc}") from exc
        started_at = time.monotonic()
        deadline = started_at + 10.0
        retried_set = False
        send_el = None
        while time.monotonic() < deadline:
            for nm, _cls, e in self.buttons():
                if nm in SEND_BUTTON_NAMES:
                    try:
                        if e.CurrentIsEnabled:
                            send_el = e
                            break
                    except Exception:
                        pass
            if send_el is not None:
                break
            # Retry exactly once after hydration if the editor dropped the value.
            if not retried_set and time.monotonic() - started_at >= 1.25:
                retried_set = True
                try:
                    st_now = self.editor_state()
                    if st_now["blank"] and st_now["value"].strip() in PLACEHOLDERS:
                        vp2 = _pattern(st_now["element"], 10002, self.UIA.IUIAutomationValuePattern)
                        if vp2 is not None:
                            vp2.SetValue(prompt)
                except Exception:
                    pass
            time.sleep(0.15)
        if send_el is None:
            with contextlib.suppress(Exception):
                vp.SetValue("")
            raise SendFailed("写入提示词后发送按钮未启用（ValuePattern 可能未生效）")
        # On Gemini 1.29.3 InvokePattern.Invoke() on the enabled Send button can
        # be accepted without sending anything; the queued action may fire later
        # when the window is foregrounded. A real click while temporarily in the
        # foreground is the verified send path. _temporary_foreground restores
        # the previous foreground window on exit.
        with self._temporary_foreground():
            if int(_user32.GetForegroundWindow() or 0) != self.hwnd:
                with contextlib.suppress(Exception):
                    vp.SetValue("")
                raise SendFailed("无法将 Gemini 临时切到前台，未点击发送")
            if cancel_check is not None and cancel_check():
                with contextlib.suppress(Exception):
                    vp.SetValue("")
                raise OperationCancelled("取消请求在点击发送前到达，未发送且已清空输入框")
            send_el = None
            for nm, _cls, e in self.buttons():
                if nm in SEND_BUTTON_NAMES:
                    try:
                        if e.CurrentIsEnabled:
                            send_el = e
                            break
                    except Exception:
                        pass
            if send_el is None:
                with contextlib.suppress(Exception):
                    if self.editor_state()["value"] == prompt:
                        vp.SetValue("")
                raise SendFailed("发送按钮在点击前不再可用；未发送")
            pre_doc_len = len(self.doc_text())
            try:
                clicked = self._real_mouse_click(send_el)
            except Exception as exc:
                raise MaybeSent(f"点击发送按钮时异常，消息可能已发出（MAYBE_SENT）：{exc}") from exc
            if not clicked:
                raise MaybeSent("无法确认是否点到了发送按钮（MAYBE_SENT）；不会自动重试或换会话重派")
            sent_deadline = time.monotonic() + timeout
            while time.monotonic() < sent_deadline:
                try:
                    if self.is_busy():
                        return
                    st_now = self.editor_state()
                    if st_now["blank"]:
                        return
                    now_text = self.doc_text()
                    if len(now_text) != pre_doc_len and (prompt[:80] in now_text or len(now_text) > pre_doc_len):
                        return
                except Exception:
                    pass
                time.sleep(0.2)
        raise MaybeSent("发送后未能确认消息是否送出（MAYBE_SENT）；不会自动重试或换会话重派")

    def stop_confirmation_pending(self) -> bool:
        """True while the “要取消生成回答吗？” confirmation dialog is visible."""
        try:
            doc = self.doc_text().lower()
        except Exception:
            return False
        return any(m.lower() in doc for m in STOP_CONFIRM_MARKERS)

    def stop_generation(self, timeout: float = 10.0) -> bool:
        """Stop generation, including the app's second confirmation dialog.

        The main 停止回答 button opens “要取消生成回答吗？” with 不要 / 是，
        取消. While that dialog is visible the main Stop button is gone, so
        checking only is_busy() falsely reports success. Only report True when
        the dialog is gone, generation is idle, and the editor is usable again.
        """
        # Always refresh inside the foreground first: the background UIA tree
        # can show or hide the Stop button stale.
        with self._temporary_foreground():
            deadline = time.monotonic() + timeout
            confirm_clicked_at = None
            if not self.stop_confirmation_pending():
                el2, _nm2 = self.stop_button()
                if el2 is None:
                    # Already idle (no stop button, no stop-confirmation dialog).
                    try:
                        return (not self.is_busy()) and (self.editor() is not None)
                    except Exception:
                        return False
                if not self._real_mouse_click(el2):
                    return False
            while time.monotonic() < deadline:
                if self.stop_confirmation_pending():
                    if confirm_clicked_at is not None:
                        # Dialog should close promptly after our click; do not
                        # hammer it. Keep the slot locked if it does not.
                        if time.monotonic() - confirm_clicked_at > 3.0:
                            return False
                        time.sleep(0.2)
                        continue
                    confirm_el = None
                    for nm, _cls, e in self.buttons():
                        if nm in STOP_CONFIRM_BUTTONS:
                            confirm_el = e
                            break
                    if confirm_el is None:
                        # Unknown dialog buttons: never guess/click arbitrary
                        # text. Worker will keep status=cancelling and the lock.
                        return False
                    if not self._real_mouse_click(confirm_el):
                        return False
                    confirm_clicked_at = time.monotonic()
                    time.sleep(0.25)
                    continue
                try:
                    if (not self.is_busy()) and (self.editor() is not None):
                        return True
                except Exception:
                    pass
                time.sleep(0.25)
            return False

    def confirmation_card(self) -> dict | None:
        doc = self.doc_text()
        tail = doc[-3000:]
        low = tail.lower()
        found_markers = [m for m in CONFIRM_MARKERS if m.lower() in low]
        if not found_markers:
            return None
        positive = []
        negative = []
        for nm, _cls, _e in self.buttons():
            if nm in CONFIRM_POSITIVE and nm not in positive:
                positive.append(nm)
            if nm in CONFIRM_NEGATIVE and nm not in negative:
                negative.append(nm)
        # A real approval card offers both a positive and a negative action; requiring
        # both avoids pausing just because ordinary chat text contains "继续" etc.
        if not positive or not negative:
            return None
        return {
            "buttons": positive + negative,
            "positive": positive,
            "negative": negative,
            "markers": found_markers,
            "excerpt": tail[-500:].strip(),
        }

    def current_model(self) -> str | None:
        """Read the active Gemini model name from the mode selector button."""
        try:
            for nm, _cls, _e in self.buttons():
                m = re.search(r"当前模式为[“\"]([^”\"]+)[”\"]", nm)
                if m:
                    return m.group(1)
                m_en = re.search(r"Current mode is\s+[\"“]?([^\"”.,]+?)[\"”]?(?:$|[.,])", nm, re.IGNORECASE)
                if m_en:
                    return m_en.group(1).strip()
        except Exception:
            pass
        return None

    def capture_ui_diagnostics(self, max_chars: int = 800, refresh: bool = True) -> dict:
        """Best-effort snapshot of current model and trailing UI text for diagnostics.

        Never raises; intended for timeout / incomplete post-mortem reporting so
        callers can tell model downgrade or policy refusals apart from hangs.
        """
        model = None
        excerpt = ""
        try:
            if refresh and hasattr(self, "refresh_foreground"):
                self.refresh_foreground(settle=0.4)
            model = self.current_model()
            raw = (self.doc_text() or "").replace("\r\n", "\n").replace("\r", "\n")
            cleaned = re.sub(r"\n{3,}", "\n\n", raw).strip()
            if len(cleaned) > max_chars:
                excerpt = cleaned[-max_chars:].lstrip()
            else:
                excerpt = cleaned
        except Exception:
            pass
        return {"model": model, "excerpt": excerpt}

    def approve(self, button_name: str) -> bool:
        if button_name not in CONFIRM_POSITIVE + CONFIRM_NEGATIVE:
            raise UiaError(f"不允许点击非确认卡按钮：{button_name}")
        # Use the same verified click path as send: real mouse input while the
        # window is briefly foregrounded. Background Invoke has been observed
        # to be a no-op on Gemini 1.29.3 Chromium controls.
        with self._temporary_foreground():
            for nm, _cls, e in self.buttons():
                if nm == button_name:
                    return self._real_mouse_click(e)
        return False


def quick_check(warm: bool = False) -> dict:
    """Read-only status helper used by tests and CLI check."""
    exe = app_executable()
    result = {
        "installed": bool(exe),
        "exe": str(exe) if exe else "",
        "window": None,
        "uia_tree_ready": False,
        "editor_found": False,
        "draft_present": None,
        "task_mode": None,
        "current_model": None,
        "connected_folders": [],
        "active_user_alias": "",
        "error": "",
    }
    try:
        from gemdock import connected_folders_info, connected_mounts, user_alias

        info = connected_folders_info()
        result["connected_folders"] = connected_mounts()
        result["active_user_alias"] = user_alias()
    except Exception:
        pass
    if not exe:
        result["error"] = "未安装 Gemini 桌面应用"
        return result
    backend = NativeGemini()
    try:
        window = find_gemini_window()
        result["window"] = window
        backend.connect(warm=warm)
        result["auto_set_focus"] = int(getattr(backend.uia, "AutoSetFocus", -1))
        st = backend.editor_state()
        result["editor_found"] = True
        result["draft_present"] = (not st["blank"]) and bool(st["value"].strip())
        result["uia_tree_ready"] = True
        states = backend.task_states()
        if any(n in states for n in TASK_BUTTON_NAMES):
            result["task_mode"] = any(states.get(n) for n in TASK_BUTTON_NAMES)
        result["current_model"] = backend.current_model()
    except Exception as exc:
        result["error"] = str(exc)
    return result
