# GemDock

**简体中文（默认）** | [English](README.en.md)

Windows 原生 **官方 Gemini 桌面端（Task 模式）→ CLI / stdio MCP 子代理**。

> **状态（v0.1）**：已在 Windows 11 x64 + 官方 Gemini 桌面端 `1.29.3`（简体中文界面）上端到端实测通过，并完成 Codex 与 Antigravity 两个 MCP 宿主真实接入。英文界面已内置常见文案匹配，但尚未实测。MIT 协议，按需维护，欢迎 PR 适配英文界面与后续客户端版本。

## 为什么做这个项目

原版 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) 仅支持 Apple Silicon macOS。本项目面向 Windows，直接驱动官方 `Gemini.exe` 的任务模式（Task Mode），不读取浏览器 Cookie、不抓包反代、不要求额外的公网隧道或 .NET 编译工具链，除 `comtypes` 外仅使用 Python 标准库。

GemDock 的行为以真实端到端实测为准，并明确写明抢焦点与单槽边界。

## 核心特性

- **纯 Python + `CUIAutomation8`（`AutoSetFocus=0`）**：无需编译 C# helper。提示词使用 `ValuePattern.SetValue` 写入，不注入键盘文本、不碰剪贴板。
- **单次短暂前置发射**：在 Gemini 1.29.3 上，Chromium 后台 UIA 树会休眠或残留过期“停止回答”按钮，且文件夹选择与发送按钮的后台 UIA `Invoke/Select` 会被静默吞掉。因此每次派发在启动阶段仅做**一次**短暂前置（约 2–4 秒），在同一 `foreground_session` 内完成 `刷新 → 新建对话 → 切任务模式 → 附加文件夹 → 点击发送`，随后立即还原原前台窗口与光标位置，切回后台轮询。
- **严格文件夹作用域**：读取 Gemini 的 `connected_folders.json` 与当前激活账号，经 `realpath` 规范化后校验目标目录（兼容 Windows 8.3 短路径别名）必须位于已连接目录内；派发前先清空已有附加文件夹，再精确挂载目标目录，避免将不相关目录暴露给任务。
- **任务书内联 + 存档**：`dispatch` / `followup` 会把完整任务说明直接内联到提示词中，同时将原文写入 `<项目>/.gemini-task/<task_id>/brief.md` 存档（`prompt.md` 记录实际发送内容）。这样既可审计，又规避了 Gemini 1.29.3 安全策略拒绝读取工作区任务指令文件的问题。
- **真实单槽串行 + 僵尸状态自愈**：围绕单个 Gemini 窗口使用跨进程 `dispatch.lock`，不做伪多槽并发。状态涵盖 `queued / connecting / running / cancelling / needs_approval / done / failed / timeout / cancelled / incomplete`。查询 `status` 时若发现非终态任务的 worker PID 已退出，会自动收敛为 `done`（若 `result.md` 已含 `DONE`）或 `failed`（退出码 `137`）。
- **草稿保护 & `MAYBE_SENT`**：输入框存在用户未发送草稿时立即中止，绝不覆盖或清空；发送后无法确认是否送出时报错 `MAYBE_SENT`，绝不自动重试或重复派发。
- **真实取消（含二次确认框）**：`cancel` 会短暂前置点击“停止回答”，并自动处理随后弹出的“要取消生成回答吗？”确认框（`是，取消`）；只有在确认框关闭、生成空闲且输入框恢复后才标记 `cancelled` 并释放单槽锁。
- **超时 / 半成品 UI 诊断快照**：进入 `timeout` 或 `incomplete` 时，尽力抓取当前模型名（`last_ui_model`）与对话区末尾摘录（`last_ui_excerpt`，最多 800 字）写入状态与日志，便于一眼区分模型降级、策略拒绝与真实卡死。
- **可选半成品回收（`idle_grace_sec`）**：默认严格等待 `result.md` 末行出现 `DONE`。启用 `--idle-grace-sec N` 后，若 `result.md` 已写出但缺 `DONE` 且文件 mtime 静默满 `N` 秒，会短暂前置确认界面确实空闲，然后标记为 `incomplete`（退出码 `16`）并释放锁，保留部分结果但不误判成功。
- **确认卡暂停审批**：检测到“要运行吗 / 需要你的批准 / Allow once / Deny”等卡片且同时存在正向与负向按钮时，暂停进入 `needs_approval`，由调用方核对后通过 `approve(task_id, button)` 明确指定按钮名。
- **开箱即用的 stdio MCP**：提供 `dispatch`、`followup`、`status`、`approve`、`cancel` 五个工具，强制 UTF-8 + LF、独立于宿主 `PYTHONUTF8` 与工作目录，协议协商支持 `2024-11-05` / `2025-03-26` / `2025-06-18`，线程池并行处理 `tools/call`（等待期间可随时 `status`）。

## 明确没做（v0.1 边界）

- 不提供网页端（Chrome/Edge CDP）回退，仅驱动官方 Windows Gemini 桌面端。
- 不做多会话复用池、多槽并发、模型切换、质量门、定时重启、会话重命名与中途插话。
- 任务模式下的 `followup` 是在新对话中开启下一轮任务（提示词附带上一轮 `result.md` 路径与本轮内联说明），不是原版同会话续聊；`conv_id` 即 `task_id`。

## 环境要求

- Windows 11 x64（已实测；交互式桌面，未锁屏）。Windows 10 尚未实测。
- 已安装并登录官方 [Gemini Windows 桌面端](https://gemini.google/desktop)，且已在任务模式中连接目标工作区文件夹
- Python 3.11+（已在本机 Python 3.12 与 3.14 实测）
- `comtypes`：通过 `python gemdock.py setup` 显式安装到 GemDock 状态目录下的 `pylibs`（默认为 Windows 用户本地应用数据目录里的 GemDock，可用 `GEMDOCK_STATE_DIR` 覆盖），不污染全局环境；MCP 运行期缺包直接报错，不静默联网安装（除非显式设置 `GEMDOCK_AUTO_INSTALL=1`）

## 快速开始

### 1. 安装依赖并自检

```powershell
cd <path-to-gemdock>

# 显式安装 comtypes 到状态目录
python .\gemdock.py setup --json

# 只读检查（不切前台、不改界面）
python .\gemdock.py check --json

# 若提示 Chromium 网页 UIA 树未启用，短暂激活预热一次
python .\gemdock.py check --warm --json

# 检查目标目录是否位于已连接文件夹内
python .\gemdock.py resolve-mount --dir <path-to-your-project> --json
```

### 2. CLI 派发与管理

```powershell
# 前台派发（等到终态或 needs_approval）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --timeout-min 15 --json

# 后台派发（立即返回 task_id）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief-text "检查 README 中的错别字" --background --json

# 可选：启用半成品空闲回收（result.md 缺 DONE 且静默 60s 后前置确认空闲）
python .\gemdock.py dispatch --dir <path-to-your-project> --brief .\brief.md --idle-grace-sec 60

# 查询状态 / 审批确认卡 / 取消运行中任务
python .\gemdock.py status --task-id <task_id> --json
python .\gemdock.py approve --task-id <task_id> --button "允许一次"
python .\gemdock.py cancel --task-id <task_id>

# 运行本地回归测试（纯 mock，不向 Gemini 发送真实消息）
python .\test_gemdock.py
```

### 3. 接入 MCP 宿主

通用 stdio MCP 配置示例：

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

**Codex CLI 示例**：

```powershell
codex mcp add gemdock -- "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
codex mcp list
codex mcp get gemdock
```

**Antigravity CLI 示例**：

```powershell
$agy = "<path-to-antigravity-cli>\agy.exe"
& $agy mcp add gemdock "<path-to-python.exe>" "<path-to-gemdock>\gemdock_mcp.py"
& $agy mcp list
```

说明：
- 默认状态目录为 Windows 用户本地应用数据目录下的 `GemDock`，可通过宿主环境变量 `GEMDOCK_STATE_DIR` 覆盖（worker 会自动继承）。
- `dispatch` 支持参数：`dir`、`brief_text`、`timeout` / `timeout_min`（分钟，有限正数）、`background`、`wait_seconds`（同步上限 165 秒，超时不杀后台任务）、`idle_grace_sec`。
- 非交互 CLI 模式（如 `codex exec` 或 `agy --print`）下 MCP 工具默认需要显式授权；交互模式下按宿主审批提示放行即可。

## 安全边界

- **零凭据触碰**：不读取 Cookie/Token，不反代网络流量，除首次 `setup` 安装 `comtypes` 外无外部网络请求。
- **最小目录暴露**：派发前强制移除已有附加文件夹，移除或附加失败直接中止，不带着多余目录运行。
- **不破坏用户操作**：有草稿不覆盖、正在生成不打断、发送状态不明不重发。
- **严格完成契约**：仅认 `<项目>/.gemini-task/<task_id>/result.md` 末行独立 `DONE` 为成功，绝不把无 `DONE` 的半成品当完成。
- **按钮白名单审批**：`approve` 只接受当前任务状态中记录的确认卡按钮名，拒绝任意字符串。

## 实测状态与已知限制

### 已实测通过（Windows 11 + Gemini Desktop 1.29.3 中文界面）

- **28 项离线单元 / MCP 回归测试全部通过**：覆盖挂载解析、Windows 8.3 短路径别名、内联任务书、草稿保护、`MAYBE_SENT`、审批状态机、取消与锁语义、僵尸 `running` 自愈、超时/半成品 UI 诊断、单次前置序列、以及干净环境无 `PYTHONUTF8` 下的长中文 UTF-8/LF MCP 通信。
- **CLI 端到端闭环**：单次短暂前置完成刷新、新对话、任务模式、清旧目录并附目标目录、写入并发送，成功生成目标文件与带 `DONE` 的 `result.md`。
- **真实取消闭环**：生成中触发 `cancel`，验证点击“停止回答”并确认二次弹窗“是，取消”，数秒内释放单槽锁，后续任务恢复正常。
- **Codex & Antigravity 双 MCP 宿主闭环**：均通过 `dispatch(background=true)` + `status` 轮询完成真实派发到 `done`。
- **僵尸任务自愈 & UI 诊断快照**：已实测验证异常退出 worker 的状态自动收敛，以及超时后抓取 `last_ui_model` 与页面尾摘录。

### 未验证 / 已知限制

- **真实确认卡未触发**：在 Gemini 1.29.3 上，沙箱内常规操作直接放行、受限命令在策略层直接拒绝，尚未实际弹出逐命令审批卡；确认卡控件树与 `approve` 真实点击保持未验证，首次遇到建议人工核对 `status --json` 返回的按钮列表。
- **英文界面与 `followup` 真实链路未实测**：英文 UI 文案已做兼容匹配、`followup` 已有单测，但均未在真实英文客户端上跑过端到端回归。
- **任务模式策略差异**：实测 Gemini 1.29.3 会拒绝读取被要求执行的任务说明文件（无论 `.gemini-task/brief.md` 还是非隐藏 `task.md`），因此当前版本默认内联任务书；若 `brief_text` 特别长，请保持精炼。
- **短暂抢焦点 & 不可锁屏运行**：启动派发（及取消/审批/空闲确认）会短暂切走前台窗口并模拟鼠标点击，适合错峰委派独立重任务，不适合正在持续键鼠交互的时段，也不支持锁屏挂机。

## 许可与致谢

本项目采用 [MIT License](LICENSE)，全部源码为独立实现（详见 [NOTICE.md](NOTICE.md)）。设计参考并致谢：

- [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（原版契约与 `result.md` 流程）
- [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win)（MCP 参数兼容、文件夹解析、草稿与 `MAYBE_SENT` 思路）
- [PAImouxing/geminidock-win](https://github.com/PAImouxing/geminidock-win)（`AutoSetFocus=0` 与确认卡审批思路）
