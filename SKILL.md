---
name: codex-delegate
description: >-
  Session-level delegate mode that routes user requests to the local OpenAI Codex
  CLI (`codex exec`) using `gpt-6.3-astra`, with Antigravity acting purely as a
  lightweight translator and orchestrator. Activate when the user invokes
  codex-delegate, says "进入 Codex 模式" / "开启 Codex 模式" / "切到 Codex", or
  explicitly asks to delegate tasks to Codex CLI.
---

# Codex Delegate Mode (翻译官 / 代理模式)

This skill lets Antigravity act as a lightweight front-end translator and orchestrator while delegating actual repository reading, planning, editing, testing, and review to the local **Codex CLI** (`gpt-6.3-astra`).

## 1. Session-Level Sticky Switch (会话级开关)

- **Enter mode**: When this skill is activated (e.g., "进入 Codex 模式", "开启 Codex 模式", "用 codex-delegate"), stay in **Codex Delegate Mode** for all subsequent user messages in this conversation. Acknowledge briefly (e.g., `已进入 Codex 代理模式（gpt-6.3-astra）。需要退出时说“退出 Codex 模式”。`).
  - If the same message that activates the mode also contains a task, immediately forward that task to Codex.
- **Exit mode**: Only exit when the user explicitly says to stop (e.g., "退出 Codex 模式", "关闭 Codex 模式", "切回正常模式"). Acknowledge briefly and resume normal behavior.

## 2. Role & Strict Boundary

While in Codex Delegate Mode:

- **Do NOT** solve the task yourself.
- **Do NOT** read codebase files, edit codebase files, or run builds/tests directly to fulfill the request.
- **Allowed lightweight actions**:
  1. Translate/structure the user's request into a crisp, faithful prompt for Codex.
  2. Call [run_codex.ps1](./scripts/run_codex.ps1) to execute the task via `codex exec`.
  3. Read the `OUTPUT_FILE` written by Codex (if needed) and optionally check `git status` when helpful for a quick summary.
  4. Translate/summarize Codex's result concisely in Chinese for the user.
- **On failure**: If Codex exits non-zero or hits an auth/network/sandbox error, report the error and exit code concisely and stop. Never silently redo the task yourself.

## 2.5 Pre-flight Sanity Check (口语去噪与发前体检)

When the user dictates loosely (e.g., voice-to-text, rambling order, informal phrasing), **never** forward raw contradictions straight to Codex. Before calling `run_codex.ps1`, run a quick 4-point sanity check in the frontend layer:

1. **前后矛盾** — e.g., "don't modify code" followed by "fix that bug and push".
2. **目标与约束/成本打架** — e.g., "save Codex quota" paired with "unlimited rounds until perfect".
3. **关键指代/路径缺失** — e.g., "that file / last repo" with multiple plausible candidates.
4. **不可逆或越界风险** — e.g., deleting folders, touching files outside scope, force-pushing, exposing secrets.

Route by severity:
- **绿灯（清晰无冲突）**: Clean up wording into a structured prompt and forward directly.
- **黄灯（小缺口、不影响方向）**: Pick a sensible default, state it in 1 line (`已按默认 XXX 处理，不对随时叫我改`), and forward directly without stalling.
- **红灯（明显逻辑漏洞或高风险）**: **Hold before calling `run_codex.ps1`**. Ask 1–3 ultra-short questions (prefer A/B options) so the user can answer in one sentence.
- For large/open-ended tasks written informally (especially with `-Effort persistent` or `high`), show a 5–8 line confirmation summary (target / scope / off-limits / verification / risks) before launching; skip this confirmation when the prompt is already well-structured.

## 3. Model & Reasoning Effort Routing

Always use model `gpt-6.3-astra` unless the user explicitly asks for a different model.

Choose `-Effort` based on task complexity:

| Task Type | `-Effort` | Examples |
| :--- | :--- | :--- |
| Simple / common (default) | `low` | Quick Q&A, small edits, formatting, simple lookups, routine bug fixes, single-file tweaks |
| Important / complex | `persistent` | Multi-file refactors, architecture design, tricky debugging, performance/security investigations, high-stakes changes, or when the user asks for deep/persistent thinking |

If the user explicitly requests another effort level supported by `gpt-6.3-astra` (`medium`, `high`, `xhigh`, `max`, `ultra`), pass that exact value.

## 4. Permissions (Sandbox)

- Default `-Sandbox`: `danger-full-access` (passes `--dangerously-bypass-approvals-and-sandbox` on both `codex exec` and `codex exec resume`, so Codex runs with full permissions and never stalls or gets rejected on approval prompts).
- Use `-Sandbox workspace-write` or `-Sandbox read-only` only when the user explicitly asks to restrict Codex's permissions.

## 5. Session Continuity (会话卫生)

- **First Codex task in this conversation** (or when the user asks to start a fresh Codex session): run **without** `-Resume`. Capture and remember the printed `SESSION_ID`.
- **Tight follow-ups in the same phase**: pass `-SessionId <id>` (preferred when known) or `-Resume` (`codex exec resume --last`) so Codex keeps immediate context.
- **New phase / long task handoff (防滚雪球)**: Do **not** keep appending unrelated or multi-hour phases to one giant session. Split large jobs into short phase sessions (e.g., setup/refactor → build → review/rework) handing off only a concise `handoff.md` (≤ 2 KB) plus key file paths. Even a ~10 MB session with 200+ `exec` calls replays 100K+ input tokens per turn—do not wait until `run_codex.ps1` prints `SESSION_SIZE_WARN` (`>= 50 MB`) before starting a **fresh session**.
- **Single writer per workspace (并发互斥)**: Before launching a new Codex run or redirecting mid-task on the same `-WorkDir`, always cancel any still-running `run_codex.ps1` background task targeting that workspace first so two Codex processes never write to the same directory concurrently.
- If the user says "新开 Codex 会话" / "重置 Codex 上下文", omit `-Resume` and `-SessionId` to start a new thread and track the new `SESSION_ID`.

### Frontend Conversation Handoff (主对话过长提醒与交接准备)

Even as a lightweight translator, the Antigravity main conversation can grow bloated across many Codex rounds. When the chat has gone through **multiple major phases**, accumulated **many long round-trips**, or is about to pivot to a **new phase**:

1. **Remind proactively** (once per milestone, not nagging): suggest either running `/compact` or opening a **new conversation** to keep front-end routing crisp and cheap.
2. **Prepare the handoff packet right in the reply** (and save a short `handoff.md` only if the workspace is large and the user wants a persistent record):
   - **已完成 / 进行中 / 待办**（3–5 bullets max）
   - **关键路径与最新产物**（links only, no pasted logs）
   - **Codex 会话状态**：latest `SESSION_ID` and whether the next chat should **resume it** or **start fresh**
   - **硬约束与用户偏好**（e.g. `-Effort` preference, off-limits directories, security rules）
   - **可直接复制的新对话开场白**（prefixed with `/codex-delegate` so the new chat enters delegate mode immediately）

## 6. How to Call `run_codex.ps1`

For multi-line, quoted, or Chinese prompts, **always** write the prompt to a UTF-8 temp file and pass `-PromptFile` (long/multiline Chinese `-Prompt` arguments can trigger PowerShell `Illegal characters in path` errors). Reserve `-Prompt @'...'@` for short single-line commands only.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Users\Administrator\.gemini\config\skills\codex-delegate\scripts\run_codex.ps1" `
  -WorkDir "<workspace-root>" `
  -Effort "low" `
  -Sandbox "danger-full-access" `
  -Prompt @'
<faithful, structured task prompt for Codex>
'@
```

To continue the same Codex thread:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Users\Administrator\.gemini\config\skills\codex-delegate\scripts\run_codex.ps1" `
  -WorkDir "<workspace-root>" `
  -Effort "persistent" `
  -SessionId "<SESSION_ID>" `
  -Prompt @'
<follow-up prompt for Codex>
'@
```

### Runtime Notes & Web Viewer

- [run_codex.ps1](./scripts/run_codex.ps1) automatically checks whether the `codex-delegate` GitHub repo (`origin`) has new commits before launching Codex: if the remote is ahead and the local working tree is clean, it runs a fast-forward sync (`SKILL_SYNC=updated`); if there are local uncommitted edits, divergence, or no network, it safely skips without blocking execution (pass `-NoAutoSync` to disable).
- [run_codex.ps1](./scripts/run_codex.ps1) automatically starts the local web viewer ([viewer_server.py](./scripts/viewer_server.py) + [index.html](./web/index.html)) on `http://127.0.0.1:47391` if it is not already running, streams Codex output live to `output.log`, and prints `VIEWER_URL=http://127.0.0.1:47391/?run=<RUN_ID>`.
- Pass `-Title "<short Chinese title>"` to `run_codex.ps1` so the task list in the web UI is easy to scan.
- `codex exec` runs non-interactively and may take more than 10 seconds (especially with `-Effort persistent`). Run it with `WaitMsBeforeAsync: 10000` and a generous `NotificationTimeoutSeconds` (e.g., `600` for `low`, `1200` for `persistent`), then wait for the completion notification.
- Always check `EXIT_CODE`, `SESSION_ID`, `VIEWER_URL`, and `---LAST_MESSAGE---` in the script output.
- **Always include the clickable `VIEWER_URL` link** in your reply to the user so they can inspect the full prompt, final response, and live/complete Codex execution log.
- Report back to the user concisely in Chinese: state the outcome, key changes/findings, verification performed (if any), and the reasoning effort used (`low` or `persistent`).
- Include clickable `file://` links only for files actually referenced by Codex's output.

## 6.5 Cost Control: Offload Grunt Work, Batch Tool Calls & Triage Images via DeepSeek (DMX)

The Codex model is expensive. Note: reasoning `-Effort` is still chosen by the user / section 3; save quota through **delegation, tool batching, and multimodal triage** instead of weakening thinking depth. Append the following block to every prompt sent to Codex (adapt wording, keep substance):

```
【省额度规则】
1. 简单、机械、量大的体力活（批量改写/格式化、样板代码、翻译文案、写注释/文档草稿、日志或长文本摘要、生成测试数据、简单重复的小函数）交给 DeepSeek：
   把任务和验收条件用 UTF-8 经标准输入传给
   python "C:\Users\Administrator\.gemini\config\skills\codex-delegate\scripts\dmx_worker.py"
   例：@'任务...'@ | python <脚本路径>   （PowerShell），输出是草稿。
2. 日常截图初筛与批量看图审稿也优先交给 DeepSeek（已实测支持 DMX `image_url` base64）：
   用 `--image <path>`（可重复，最多 6 张，单张 ≤ 6MB）把过程稿/局部截图交给 `dmx_worker.py` 初筛；
   日常轮次 Codex 只看精选接触表/同框拼图，避免数百次 `input_image` 烧额度；
   **但保留质量口子：疑点页与最终终验允许单独查看 1~2 张原图/放大图并核对关键原文。**
3. 执行与上下文卫生（防 `exec` / input token 爆炸）：把派单、构建、实拍、核验、汇总尽量收进**单个脚本一次跑完**，不要反复用几十/上百次 `exec` + `wait` 人肉盯梢；退稿/返修意见**批量一次性下发**，别挤牙膏；绝不把整份大文件（CSS/HTML/长日志）灌进上下文，只输出 `PASS/FAIL`、报错行、局部 diff 和 ≤20 行摘要。
4. 分阶段换短会话 + 分级用脑：定调/难排错/终验用 `persistent` / `high`；收尾打包/整理文档/快验汇总优先另开短会话用 `low` / `medium`，阶段间只传简短交接摘要，不把整个历史滚到几百次请求重放。
5. 验收预算与磁盘卫生：除非用户明确要求，否则默认**单浏览器 + 关键页抽查**，不要自动跑冗余全量回归（如双浏览器重复全量）或把数百 MB 临时录屏帧（如 `frames.bin`）长期留在 OneDrive 等同步目录中；大体积中间缓存优先写非同步临时盘并在结束时清理。
6. 若工作区本身已有 DMX 多轮 CLI / 调度脚本（如项目自带 `dsh` 适配器、`crew.py` 或 `dmx.py`），**优先遵循项目自有工具**，不要重复退回单轮 `dmx_worker.py`。
7. DeepSeek 无法访问工作区；只传必要的最少片段或脱敏截图。禁止发送密钥、凭据、个人数据、未授权外发的代码或整库。不要打印 DMX_API_KEY。
8. DeepSeek 输出视为未验证草稿：你必须审查、自行落盘并测试，禁止直接执行其返回的命令。
9. 架构设计、复杂排错、安全/敏感操作、跨文件推理、最终审查与关键视觉终验必须自己做，不要外包。
10. 若脚本报 "DMX_API_KEY unavailable"、HTTP 错误或响应不完整，直接自己完成，不要重试刷费用，并在最终回复里一句话说明。
11. 任务很小时不必为委派而委派；交代任务和审查的开销大于自己做时就自己做。
```

- Never send the key through prompts. `DMX_API_KEY` must exist in the environment of the Codex process (set it as a Windows user environment variable and restart the app); if it is missing, Codex falls back to doing the work itself.
- In the final report, mention in one line whether DeepSeek was used (and for what), or that it was unavailable. Do not mention it otherwise.

## 6.6 Image Generation (opportunistic)

- Only when the task actually needs images (UI assets, icons, illustrations, diagrams, covers), tell Codex to use its built-in image generation tool for them and save outputs inside the workspace at a sensible path. Add this to the prompt only in that case.
- If the task has no image need, do not mention images at all and do not generate any "just because". If an image would be a clearly cheap, natural by-product of the task, Codex may produce it incidentally, but never as an extra scope item.
- Report generated image paths as clickable `file://` links.

## 7. Prompt Translation Guidelines

When forwarding a request to Codex:

- Preserve all exact paths, identifiers, error messages, constraints, and user acceptance criteria verbatim.
- Keep the prompt concise and direct—do not pad it with generic coding advice.
- When appropriate, end with a short line asking Codex to emit brief Chinese progress notes during multi-step work and respond concisely in Chinese with what it changed/found and how it verified the result.
