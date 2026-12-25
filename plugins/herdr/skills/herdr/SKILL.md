---
name: herdr
description: 在本机和 SSH 远端派发、续跑、查看和审批 Codex、Agy、Claude、OpenCode 任务。
---

# Herdr 多机编排

- 用 `herdr_list` 查机器、能力矩阵（`capabilities`）和窗格。跨机器操作始终带上 `machine_id` 和 `pane_id`。需要现场状态时用 `refresh=true`，待审批可筛选 `status="blocked"`。
- 用 `herdr_spawn` 在 `cwd` 启动，或传 `workspace_id` 复用项目。创建独立 worktree 时同时传 `worktree_branch`。用 `prompt` 交代目标、约束和验收方式。
- 用 `herdr_send` 给已有 Agent 派下一轮任务。新监听会替换该窗格上一条仍在等待的监听。
- 用 `herdr_read` 收取最新对话。传上次的 `next_offset` 增量读取。没有转写时用 `mode="screen"` 查看终端尾部。
- 遇到 `blocked` 或 `blocked_on_start`，先看 `approval` 的问题、选项和危险标记。确认授权后用 `herdr_answer(option=…, expected_fingerprint=…)`；多选复选框用 `herdr_answer(options=[…], expected_fingerprint=…)`，自定义选项可附 `text`。指纹变化时重新读取。启动审批通过后会发送排队的首条指令，无需重发。

## 等待结果

`watching=true` 时结束当前等待，完成、需要输入或异常退出时会话会被唤醒。不要轮询，也不要从终端历史猜测是否完成。回答审批默认重新监听，取消和原始按键默认不监听。若 `watching=false`，检查 `notice`。停止后台监听只取消通知。只有用户要求中断现场时才向目标窗格发送 `herdr_answer(keys=["ctrl+c"])`。不要停止或重启用户的 default 服务。

默认空闲持续 3 秒后复查。多阶段任务可能中途空闲，建议传 `done_file`（先看 `herdr_list` 确认目标机器 `capabilities.done_file=true`），并明确要求 Agent **最后一步**创建或更新同一文件。使用目标机器（含 SSH 与 Windows 盘符路径）上的唯一绝对路径。旧文件修改时间未变化时仍会等待。回答审批继续任务时再次传该路径。

## 与值班 / 异常排查联动

当值班（Watch）或定时巡检发现代码、构建、CI 或线上异常，需要派发 Coding Agent 做根因定位时：
1. **默认只读起手**：优先以 `permission="plan"` 启动诊断会话（如 Codex / Agy / Claude 的只读计划模式），仅允许查日志、读代码、跑只读验证命令并给出根因与修复建议；**严禁未经用户明确授权使用 `bypass` 或直接修改生产/远端代码**。
2. **被动回传，禁止轮询**：派发时保留 `notify=true`（长诊断建议带 `done_file`），等待被动回调后用 `herdr_read` 汇总根因报告，再交由用户决定是否创建独立 `worktree_branch` 实施修复。
3. **跨端提醒去重**：未被会话 `AgentWatch` 接管的窗格在进入审批阻断或完成态时，会自动通过 Watch 事件入口汇报（已静音/归档的窗格不会触发）。

## 权限与管理

`permission` 留空沿用原生默认。仅在明确授权 YOLO 时使用 `bypass`，Codex 还会关闭沙箱。

| agent_kind | 权限模式（首项默认） |
| --- | --- |
| codex | on_request、plan、auto_review、never、bypass（别名 yolo） |
| agy | default、accept_edits、plan、auto、bypass |
| claude | default、accept_edits、plan、dont_ask、auto、bypass |
| opencode | default |

管理 SSH 机器用 `herdr machine upsert` / `herdr machine remove`。用 `herdr models` 查询目标机模型，空闲 Codex 切换模型用 `herdr session model`。
