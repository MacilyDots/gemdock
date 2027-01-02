# GemDock

[简体中文](README.md) | **English**

Windows-native **official Gemini desktop app (Task Mode) → CLI / stdio MCP sub-agent**.

> **Status (v0.2.0)**: End-to-end verified on Windows 11 x64 with the official Gemini desktop app `1.29.3` (Simplified Chinese UI), supporting multiple parallel Task conversations inside one Gemini desktop window (default 3, max 5), with real MCP integrations verified on both Codex and Antigravity. Common label matching for the English UI is built in but has not been tested. MIT-licensed and maintained on an as-needed basis; PRs for English UI support and future client versions are welcome.

## Why this project

The original [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) supports Apple Silicon macOS only. This project targets Windows and drives the official `Gemini.exe` Task Mode directly. It does not read browser cookies, intercept traffic through a reverse proxy, or require an extra public tunnel or .NET build toolchain. Apart from `comtypes`, it uses only the Python standard library.

Every behavior described here reflects real end-to-end testing, with explicit boundaries for single-window multi-Task concurrency, brief focus activation, search-index lag, and background visibility.

## Concurrency behavior (v0.2.0)

The headline change in v0.2.0 is running multiple Task conversations in parallel inside **the same Gemini desktop OS window**. “Concurrency” here means multiple Task conversations inside one Gemini window—not multiple Gemini processes or OS windows.

- **Concurrency slots and queueing**: Default is 3 concurrent tasks, with a cap of 5. Set `GEMDOCK_MAX_CONCURRENT` to `1–5` (values above `5` are clamped to `5`). Tasks that cannot acquire a slot stay `queued` and start automatically once an active task finishes and releases its slot.
- **Short-lived global UI lock + parallel background generation**: Launching, switching conversations, attaching folders, sending prompts, approving confirmation cards, and cancelling are serialized by a short-lived global `ui.lock` that is released immediately after sending. Each task then generates in the background in its own Task conversation while its worker polls only its own `result.md`. While one conversation is generating, `dispatch` can still open a new Task conversation in the same window without interrupting it.
- **Unique conversation markers and 24-hour continuation**: Every task prompt ends with a unique `GDOCK-<task_id>` marker. When `followup` runs within 24 hours of the first task in that conversation and the original marker can be located, GemDock uses Gemini's built-in “Search conversations” to switch back to that Task conversation (skipping the switch if already there), verifies the marker, sends the follow-up in the same conversation, and preserves `conversation_id` and `conversation_started_at`. If 24 hours have passed, the earlier task has no marker, or the conversation cannot be located, GemDock opens a new conversation and references the previous `result.md`. Task state records `conversation_id`, `conversation_started_at`, `reused_conversation`, and `slot_index`.
- **Targeted cancellation without stopping other tasks**: `cancel` acquires the short `ui.lock`, switches to that task's Task conversation (via search if it is in the background), verifies the `GDOCK-<task_id>` marker, clicks “Stop response”, and handles the second confirmation dialog (“Cancel generating?” → “Yes, cancel”). Only after confirming the target conversation is idle does it mark the task `cancelled` and release the concurrency slot.
- **Upgrade compatibility**: If an older single-slot worker still holds `dispatch.lock` during an upgrade, new workers wait for it to finish before taking a concurrency slot.
- **Concurrent state-file safety**: Atomic replacements of task state JSON briefly retry Windows file-sharing conflicts so frequent `status` polling does not crash an active worker.

## Core features

- **Pure Python + `CUIAutomation8` (`AutoSetFocus=0`)**: No compiled C# helper. Prompts are written with `ValuePattern.SetValue`, with no simulated keyboard text typing and no clipboard access.
- **One brief foreground activation per task**: On Gemini 1.29.3, Chromium's background UIA tree can sleep or retain a stale “Stop response” button, and background `Invoke/Select` calls on folder selection and the Send button are silently ignored. Each task therefore performs **one** brief foreground activation at launch (about 2–4 seconds) within a single `foreground_session` to open a new conversation or switch back to an existing one as needed, ensure Task Mode, verify folder scope, and send, then immediately releases `ui.lock` and restores the previous foreground window and cursor position.
- **Strict folder scope**: Reads Gemini's `connected_folders.json` and the active account, normalizes paths with `realpath` (including Windows 8.3 short-path aliases), and requires the target directory to sit inside a connected folder. Previously attached folders are cleared before attaching only the target directory.
- **Inline and archived task brief**: `dispatch` and `followup` inline the full task instructions into the prompt while saving the original text to `<project>/.gemini-task/<task_id>/brief.md` (`prompt.md` stores the exact sent prompt). This preserves an audit trail and avoids Gemini 1.29.3's policy blocking reads of workspace task-instruction files.
- **Draft protection and `MAYBE_SENT`**: If the input box holds an unsent user draft, dispatch aborts immediately without overwriting or clearing it. If send completion cannot be confirmed, GemDock reports `MAYBE_SENT` and never auto-retries or double-sends.
- **State machine and orphaned-task self-healing**: States cover `queued / connecting / running / cancelling / needs_approval / done / failed / timeout / cancelled / incomplete`. When `status` sees a non-terminal task whose worker PID has exited, it automatically converges the task to `done` (if the last standalone line of `result.md` is `DONE`) or `failed` (exit code `137`).
- **UI diagnostic snapshot on timeout / partial results**: On `timeout` or `incomplete`, GemDock best-effort captures the current model name (`last_ui_model`) and up to 800 characters from the end of the conversation area (`last_ui_excerpt`) into state and logs—only when that task's conversation is currently visible, so it does not read another concurrent conversation.
- **Opt-in partial-result idle recovery (`idle_grace_sec`)**: By default GemDock waits strictly for a standalone `DONE` on the last line of `result.md`. With `--idle-grace-sec N`, if `result.md` exists without `DONE`, its mtime has been quiet for `N` seconds, and the task's conversation is currently visible, GemDock briefly checks in the foreground that the UI is idle, marks the task `incomplete` (exit code `16`), and releases the concurrency slot—keeping partial output without treating it as success.
- **Button-allowlist approval (visible conversation only)**: While a task's conversation is visible in the Gemini window, the worker watches for confirmation cards showing both positive and negative buttons (e.g., “Allow once” / “Deny”) and pauses in `needs_approval`. The caller reviews the card and calls `approve(task_id, button)` with an exact allowlisted button name; arbitrary strings are rejected.
- **Ready-to-use stdio MCP**: Exposes five tools—`dispatch`, `followup`, `status`, `approve`, and `cancel`—enforcing UTF-8 + LF regardless of host `PYTHONUTF8` or working directory, supporting protocol versions `2024-11-05` / `2025-03-26` / `2025-06-18`, and handling `tools/call` concurrently via a thread pool so `status` can be queried while waiting.

## Explicitly out of scope (v0.2.0 boundaries)

- No web fallback (Chrome/Edge CDP); only the official Windows Gemini desktop app is driven.
- Multiple Gemini OS windows or independent profiles/accounts are not supported; concurrency applies only to multiple Task conversations inside one Gemini window. Model switching, quality gates, scheduled restarts, conversation renaming, and mid-task interjections are out of scope.
- `followup` reuses only the same task thread. If 24 hours have passed since the conversation's first task, the earlier task predates `GDOCK-` markers, or search switch-back fails, GemDock opens a new conversation and references the previous `result.md`. `dispatch` always opens a new conversation. `conv_id` stays equal to `task_id`, while `conversation_id` identifies the shared Gemini conversation.

## Requirements

- Windows 11 x64 (tested; interactive desktop, unlocked). Windows 10 has not been tested.
- Official [Gemini Windows desktop app](https://gemini.google/desktop) installed and signed in, with the target workspace folder connected in Task Mode.
- Python 3.11+ (tested on Python 3.12 and 3.14).
- `comtypes`: Install explicitly via `python gemdock.py setup` into `pylibs` under the GemDock state directory without modifying the global Python environment. At MCP runtime, a missing package returns an error instead of silently installing over the network (unless `GEMDOCK_AUTO_INSTALL=1` is explicitly set).

## Quick start

### 1. Install dependencies and run a self-check

```powershell
cd <path-to-gemdock>

# Explicitly install comtypes into the state directory
python .\gemdock.py setup --json

# Read-only check (does not steal focus or modify the UI)
python .\gemdock.py check --json

# If Chromium's web UIA tree is reported as not enabled, briefly activate once
python .\gemdock.py check --warm --json

# Verify that the target directory is inside a connected folder
python .\gemdock.py resolve-mount --dir <path-to-your-project> --json
```

### 2. CLI usage

```powershell
# Foreground dispatch (waits for a terminal state or needs_approval)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --timeout-min 15 --json

# Background dispatch (returns task_id immediately; submit multiple tasks to run in parallel or queue)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief-text "Check README for typos" --background --json

# Continue the same task within 24 hours (switches back via marker when locatable; otherwise opens a new chat)
python .\gemdock.py followup --task-id <task_id> --text "Finish the remaining items" --json

# Optional: enable partial-result idle recovery (when result.md lacks DONE, stays quiet for 60s, and conversation is visible)
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --idle-grace-sec 60

# Query status / approve a confirmation card / cancel a queued or running task
python .\gemdock.py status --task-id <task_id> --json
python .\gemdock.py approve --task-id <task_id> --button "允许一次"
python .\gemdock.py cancel --task-id <task_id>

# Run local offline regression tests (pure mocks, no real messages sent to Gemini)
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

MCP tool notes:

- `dispatch`: Accepts `dir`, `brief_text`, `timeout` / `timeout_min` (minutes, finite positive number, default `15`), `background`, `wait_seconds` (default `145`, sync cap `165` seconds; timeout returns `task_id` without killing the background task), and `idle_grace_sec`.
- `followup`: Accepts `conv_id` (origin task ID), `dir`, `text`, and the same timeout/background parameters; `status` exposes `conversation_id`, `conversation_started_at`, `reused_conversation`, and `slot_index`.
- `status`: Pass `task_id` for task details, confirmation-card buttons, and `result.md`, or omit it to list tasks (`all=true` returns full history).
- `approve` / `cancel`: Submit an allowlisted confirmation-card button name or cancel a queued/running task.
- In non-interactive CLI modes (such as `codex exec` or `agy --print`), MCP tools require explicit authorization by default; in interactive mode, approve them when prompted by the host.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `GEMDOCK_MAX_CONCURRENT` | `3` | Maximum concurrent Task conversation slots in the same window (`1–5`; values above `5` are clamped to `5`). Applies to hosts, CLI, and newly spawned workers. |
| `GEMDOCK_STATE_DIR` | `GemDock` under the Windows user local app data directory | Overrides the location of state files, lock files, and `pylibs`. Inherited automatically by workers. |
| `GEMDOCK_AUTO_INSTALL` | Disabled | Set to `1` to allow installing `comtypes` at runtime. Disabled by default; running `python gemdock.py setup` explicitly is recommended. |
| `GEMDOCK_USER_ALIAS` | Auto-detected active Gemini account | Optional override for the account alias used when reading `connected_folders.json`. |

## Security boundaries

- **No credential access**: Never reads cookies or tokens and never reverse-proxies network traffic. No external network requests are made except installing `comtypes` during initial `setup`.
- **Minimum directory exposure**: Clears previously attached folders before every dispatch; any failure to remove or attach aborts immediately rather than running with extra folders exposed.
- **Does not disrupt user work**: Never overwrites drafts, never interrupts active generation, and never resends when send status is uncertain.
- **Strict completion contract**: Counts a task as complete only when the last standalone line of `<project>/.gemini-task/<task_id>/result.md` is `DONE`; partial results without `DONE` are never treated as success.
- **Button-allowlist approval**: `approve` accepts only button names recorded on the current task's confirmation card and rejects arbitrary strings.

## Verified status and known limitations

### Verified (v0.2.0, Windows 11 + Gemini Desktop 1.29.3, Chinese UI)

- **All 43 offline unit / MCP tests pass**: Verified on both Python 3.12 and 3.14, covering mount resolution, Windows 8.3 short-path aliases, inline briefs, 24-hour conversation reuse and timeout/unlocatable fallbacks, marker-based switch-back, folder-scope restoration, 3-way concurrency with the 4th queued, 5-slot configuration with the 6th queued, waiting out a legacy single-slot `dispatch.lock`, concurrent state-JSON write retries, draft protection, `MAYBE_SENT`, approval state machine, cancellation (including background switch-back), orphaned-task self-healing, timeout/partial-result UI diagnostics, single foreground activation sequence, and long Chinese UTF-8/LF MCP communication in a clean environment without `PYTHONUTF8`.
- **Real 3-way concurrency + queueing**: Submitting 4 tasks simultaneously reached `running=3` concurrently while the 4th stayed `queued` and started about `0.3` seconds after the first task finished; all 4 tasks completed as `done` with their expected outputs and `DONE`-terminated `result.md`.
- **Real same-conversation continuation with marker switch-back**: Triggering `followup` while another Task conversation was active located the original conversation via “Search conversations” using its `GDOCK-<task_id>` marker, switched back with `reused_conversation=True`, and continued under the same `conversation_id`; when unlocatable, it fell back to a new conversation referencing the previous `result.md` as designed.
- **Real cancellation (in-view and background switch-back)**: Verified stopping generation and handling the second confirmation dialog (“Yes, cancel”) in the active conversation, as well as background cancellation switching back via safe search retries and releasing the slot as `cancelled/130`.
- **End-to-end dispatch, MCP hosts, and diagnostics/self-healing**: Verified CLI end-to-end dispatch, Codex and Antigravity MCP host integrations, orphaned `running` task self-healing, and capturing `last_ui_model` / conversation-tail excerpts on timeout.

### Unverified / known limitations

- **Single-window concurrency only**: Multiple Gemini OS windows or independent profiles/accounts are not supported.
- **Background confirmation-card visibility**: If a background task stops on a confirmation card, the worker does not switch conversations to inspect it. Open that Task conversation in Gemini first so the worker can detect `needs_approval` and accept `approve`.
- **Visibility limits for idle recovery and timeout diagnostics**: `idle_grace_sec` and timeout UI diagnostics apply only while that task's conversation is currently visible; GemDock does not switch away from other conversations for background checks.
- **Search-index lag for newly created conversations**: A freshly created Task conversation can take tens of seconds to appear in Gemini's “Search conversations”. Background `cancel` and `followup` retry safely and never click an unrelated older conversation (a background `cancel` may stay in `cancelling` until the index catches up).
- **Real confirmation-card clicking not yet triggered**: On Gemini 1.29.3, routine sandbox operations are allowed automatically and restricted commands are denied at the policy layer, so no per-command approval card has appeared in live testing. On first encounter, manually review the button list from `status --json`.
- **English UI untested**: English UI label matching is built in but has not been exercised end-to-end against a real English client.
- **Task Mode policy and brief focus stealing**: Gemini 1.29.3 refuses to read workspace task-instruction files it is told to execute, so briefs are inlined by default (keep long `brief_text` concise). Dispatch, cancel, approve, and idle confirmation briefly take foreground focus and simulate mouse clicks, which is unsuitable during continuous keyboard/mouse use and does not support locked-screen operation.

## License and acknowledgments

GemDock is released under the [MIT License](LICENSE). All source code is an independent implementation (see [NOTICE.md](NOTICE.md)). Design references and thanks:

- [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) (original contract and `result.md` workflow)
- [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win) (MCP parameter compatibility, folder resolution, draft and `MAYBE_SENT` ideas)
- [PAImouxing/geminidock-win](https://github.com/PAImouxing/geminidock-win) (`AutoSetFocus=0` and confirmation-card approval ideas)
