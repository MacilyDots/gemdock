# GemDock

[简体中文](README.md) | **English**

Windows-native **official Gemini desktop app (Task Mode) → CLI / stdio MCP sub-agent**.

> **Status (v0.1)**: End-to-end verified on Windows 11 x64 with the official Gemini desktop app `1.29.3` (Simplified Chinese UI), including real MCP integrations for both Codex and Antigravity. Common label matching for the English UI is built in but has not been tested. MIT-licensed and maintained on an as-needed basis; PRs for English UI support and future client versions are welcome.

## Why this project

The original [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) supports Apple Silicon macOS only. This project targets Windows and drives the official `Gemini.exe` Task Mode directly. It does not read browser cookies, intercept traffic through a reverse proxy, or require an extra public tunnel or .NET build toolchain. Apart from `comtypes`, it uses only the Python standard library.

GemDock's behavior is based on real end-to-end testing, and its foreground-stealing and single-slot boundaries are stated explicitly.

## Core features

- **Pure Python + `CUIAutomation8` (`AutoSetFocus=0`)**: no compiled C# helper. Prompts are entered with `ValuePattern.SetValue`; there is no keyboard text injection and no clipboard access.
- **One brief foreground activation per dispatch**: on Gemini 1.29.3, the Chromium background UIA tree can sleep or retain a stale “Stop response” button, and background UIA `Invoke/Select` calls on folder selection and the Send button are silently ignored. Each dispatch therefore performs exactly **one** brief foreground activation at startup (about 2–4 seconds) and completes `refresh → new chat → switch to Task Mode → attach folder → click Send` within the same `foreground_session`. It then immediately restores the previous foreground window and mouse cursor position and returns to background polling.
- **Strict folder scope**: reads Gemini's `connected_folders.json` and the active account, normalizes paths with `realpath` (including Windows 8.3 short-path aliases), and requires the target directory to be within a connected folder. Before each dispatch it clears any previously attached folders and then attaches only the target folder, so unrelated directories are not exposed to the task.
- **Inline and archived task brief**: `dispatch` / `followup` inline the complete task instructions into the prompt and also save the original text to `<project>/.gemini-task/<task_id>/brief.md` for the audit trail (`prompt.md` records exactly what was sent). This keeps an audit record and avoids Gemini 1.29.3's policy that denies reading task-instruction files from the workspace.
- **Single-slot serial execution + orphaned-task self-healing**: a cross-process `dispatch.lock` guards the one Gemini window, with no fake multi-slot concurrency. States are `queued / connecting / running / cancelling / needs_approval / done / failed / timeout / cancelled / incomplete`. When `status` finds a non-terminal task whose worker PID has exited, it automatically converges the task to `done` if `result.md` already contains `DONE`, otherwise to `failed` with exit code `137`.
- **Draft protection and `MAYBE_SENT`**: if the input box contains an unsent user draft, dispatch aborts immediately and never overwrites or clears it. If it cannot be confirmed whether a message was sent, the error `MAYBE_SENT` is reported, with no automatic retry or duplicate dispatch.
- **Real cancellation (including a second confirmation dialog)**: `cancel` briefly brings Gemini to the foreground and clicks `停止回答` (“Stop response”), then handles the follow-up `要取消生成回答吗？` (“Cancel generating?”) dialog by clicking `是，取消` (“Yes, cancel”). It marks the task `cancelled` and releases the single-slot lock only after the dialog closes, generation is idle, and the input box is restored.
- **UI diagnostic snapshot on timeout / partial results**: when a task enters `timeout` or `incomplete`, GemDock makes a best-effort capture of the current model name (`last_ui_model`) and up to 800 characters from the end of the conversation area (`last_ui_excerpt`), writing both to state and logs. This helps distinguish model fallback, policy refusal, and a genuine hang at a glance.
- **Opt-in partial-result recovery (`idle_grace_sec`)**: by default GemDock waits strictly for `DONE` on the last line of `result.md`. With `--idle-grace-sec N`, if `result.md` exists without `DONE` and its file mtime has been quiet for `N` seconds, GemDock briefly brings Gemini forward to confirm the UI is genuinely idle, then marks the task `incomplete` (exit code `16`) and releases the lock. Partial results are kept but are not treated as success.
- **Confirmation-card pause**: when a card is detected with both positive and negative buttons — for example `要运行吗 / 需要你的批准 / Allow once / Deny` — the task pauses in `needs_approval`. The caller reviews it and calls `approve(task_id, button)` with an explicit button name.
- **Ready-to-use stdio MCP**: exposes `dispatch`, `followup`, `status`, `approve`, and `cancel`. It enforces UTF-8 + LF, is independent of the host's `PYTHONUTF8` and working directory, negotiates protocol versions `2024-11-05` / `2025-03-26` / `2025-06-18`, and handles `tools/call` in parallel with a thread pool (`status` can be called at any time while waiting).

## Explicitly out of scope (v0.1 boundaries)

- No web fallback (Chrome/Edge CDP); only the official Windows Gemini desktop app is driven.
- No multi-conversation reuse pool, multi-slot concurrency, model switching, quality gates, scheduled restarts, conversation renaming, or mid-task interjections.
- In Task Mode, `followup` starts the next round in a new conversation (the prompt carries the previous `result.md` path and the current inline brief); it is not same-conversation continuation as in the original project. `conv_id` is the `task_id`.

## Requirements

- Windows 11 x64 (tested; interactive desktop, unlocked). Windows 10 has not been tested.
- The official [Gemini Windows desktop app](https://gemini.google/desktop) installed and signed in, with the target workspace folder connected in Task Mode
- Python 3.11+ (tested locally with Python 3.12 and 3.14)
- `comtypes`: install explicitly with `python gemdock.py setup` into `pylibs` under the GemDock state directory (default: `GemDock` under the Windows user local app data directory; override with `GEMDOCK_STATE_DIR`). The global environment is not modified. At MCP runtime a missing package reports an error instead of silently installing from the network (unless `GEMDOCK_AUTO_INSTALL=1` is explicitly set)

## Quick start

### 1. Install dependencies and run a self-check

```powershell
cd <path-to-gemdock>

# Explicitly install comtypes into the state directory
python .\gemdock.py setup --json

# Read-only check (does not take foreground or change the UI)
python .\gemdock.py check --json

# If Chromium's web UIA tree is reported as not enabled, briefly activate it once
python .\gemdock.py check --warm --json

# Check whether the target directory is inside a connected folder
python .\gemdock.py resolve-mount --dir <path-to-your-project> --json
```

### 2. CLI dispatch and management

```powershell
# Foreground dispatch (wait for a terminal state or needs_approval)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --timeout-min 15 --json

# Background dispatch (returns task_id immediately)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief-text "Check README for typos" --background --json

# Optional: enable partial-result idle recovery (result.md lacks DONE and stays quiet for 60s; then check for idle in the foreground)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --idle-grace-sec 60

# Query status / approve a confirmation card / cancel a running task
python .\gemdock.py status --task-id <task_id> --json
python .\gemdock.py approve --task-id <task_id> --button "允许一次"
python .\gemdock.py cancel --task-id <task_id>

# Run local regression tests (pure mocks, no real messages to Gemini)
python .\test_gemdock.py
```

### 3. Connect an MCP host

Generic stdio MCP configuration example:

```json
{
  "mcpServers": {
    "gemdock": {
      "command": "<path-to-python.exe>",
      "args": ["<path-to-gemdock>\\gemdock_mcp.py"]
    }
  }
}
```

**Codex CLI example**:

```powershell
codex mcp add gemdock -- "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
codex mcp list
codex mcp get gemdock
```

**Antigravity CLI example**:

```powershell
$agy = "<path-to-antigravity-cli>\agy.exe"
& $agy mcp add gemdock "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
& $agy mcp list
```

Notes:
- The default state directory is `GemDock` under the Windows user local app data directory. Override it with the host environment variable `GEMDOCK_STATE_DIR`; workers inherit it automatically.
- `dispatch` parameters: `dir`, `brief_text`, `timeout` / `timeout_min` (minutes, finite positive number), `background`, `wait_seconds` (sync cap of 165 seconds; a timeout does not kill the background task), and `idle_grace_sec`.
- In non-interactive CLI modes (such as `codex exec` or `agy --print`), MCP tools require explicit authorization by default. In interactive mode, approve them when the host prompts.

## Security boundaries

- **No credential access**: does not read cookies or tokens and does not reverse-proxy network traffic. There are no external network requests except installing `comtypes` during the first `setup`.
- **Minimum directory exposure**: forcibly removes previously attached folders before dispatch. Any failure to remove or attach aborts the task; it never runs with extra folders attached.
- **Does not disrupt user work**: never overwrites drafts, never interrupts active generation, and never resends when send status is uncertain.
- **Strict completion contract**: success only when the last standalone line of `<project>/.gemini-task/<task_id>/result.md` is `DONE`. A partial result without `DONE` is never treated as complete.
- **Button allowlist approval**: `approve` accepts only button names recorded in the current task's confirmation-card state and rejects arbitrary strings.

## Verified status and known limitations

### Verified (Windows 11 + Gemini Desktop 1.29.3, Chinese UI)

- **All 28 offline unit / MCP regression tests pass**: cover mount resolution, Windows 8.3 short-path aliases, inline task briefs, draft protection, `MAYBE_SENT`, approval state machine, cancellation and lock semantics, orphaned `running` task self-healing, timeout / partial-result UI diagnostics, single foreground activation sequence, and long Chinese UTF-8/LF MCP communication in a clean environment without `PYTHONUTF8`.
- **CLI end-to-end**: a single brief foreground activation completed refresh, new chat, Task Mode, clearing old folders and attaching the target, then writing and sending. The target file and `result.md` with `DONE` were produced.
- **Real cancellation end-to-end**: with generation in progress, `cancel` clicked `停止回答` and confirmed the second dialog `是，取消`; the single-slot lock was released within seconds and subsequent tasks worked normally.
- **Codex & Antigravity MCP hosts**: both completed real dispatches to `done` via `dispatch(background=true)` and `status` polling.
- **Orphaned-task self-healing & UI diagnostic snapshot**: verified automatic convergence of a worker that exited unexpectedly, and capture of `last_ui_model` plus a page-tail excerpt after a timeout.

### Unverified / known limitations

- **Real confirmation card not triggered**: on Gemini 1.29.3, routine operations inside the sandbox are allowed directly and restricted commands are denied at the policy layer; no per-command approval card has appeared. The confirmation-card control tree and real `approve` clicking remain unverified. On first encounter, manually check the button list returned by `status --json`.
- **English UI and real `followup` path untested**: English UI label matching is implemented and `followup` has unit tests, but neither has been exercised end-to-end against a real English client.
- **Task Mode policy difference**: Gemini 1.29.3 was observed to refuse reading the task-instruction file it is asked to execute (both `.gemini-task/brief.md` and a non-hidden `task.md`). The current version therefore inlines the task brief by default; keep `brief_text` concise if it is especially long.
- **Brief focus stealing & cannot run while locked**: starting a dispatch (and cancelling/approving/idle confirmation) briefly steals the foreground and simulates mouse clicks. This suits off-peak delegation of independent heavy tasks, not periods of continuous keyboard/mouse interaction, and locked-screen unattended operation is not supported.

## License and acknowledgments

GemDock is released under the [MIT License](LICENSE). All source code is an independent implementation (see [NOTICE.md](NOTICE.md)). Design references and thanks:

- [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) (original contract and `result.md` workflow)
- [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win) (MCP parameter compatibility, folder resolution, draft and `MAYBE_SENT` ideas)
- [PAImouxing/geminidock-win](https://github.com/PAImouxing/geminidock-win) (`AutoSetFocus=0` and confirmation-card approval ideas)
