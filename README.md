# Akashic Plugins — 40+ 热插拔 Agent 能力扩展库与自动化发布引擎

**多端生态仓库**：[Core (`akashic`)](https://github.com/namei32/akashic) · **Plugins (`akashic-plugins`)** · [Android (`akashic-android-shell`)](https://github.com/namei32/akashic-android-shell) · [Watch (`akashic-wrist`)](https://github.com/namei32/akashic-wrist)

如果说 [Akashic Core](https://github.com/namei32/akashic) 是个人 AI 助手的“大脑微内核”，那么 **Akashic Plugins** 就是它的“感官、记忆与四肢”——本仓库以 **14 个功能包组、40 个相互解耦的插件**，为个人 Agent 补齐主动值班、跨月记忆、手机后台虚拟屏操控、云端浏览器与多 Agent 协作等核心实战能力，并通过自动化 CI 流水线将每个插件独立构建为可**零重启在线热安装**的单包产物。

---

## 一、装上这些插件，你的 AI 助手会多出哪些硬核能力？

### 1. 主动值班与自主学习（`watch` · `userinformation` · `feed`）
- 持续接收来自手机、手表健康云、天气、RSS/脚本订阅等多端事件流；
- 用轻量模型分流过滤掉 95% 的日常噪音，只在真正重要的时机唤醒主会话；同时将状态事件与用户日常对话沉淀为月度时间线和近期画像，让 AI 自己学会你的生活节律，而不是机械执行死板提示词。

### 2. 跨端联动：操作锁屏手机 & 接管云端浏览器（`phone-use` · `phone-assist` · `computer` · `vision`）
- **手机端侧（`phone-use` / `phone-assist`）**：对接 [Android Shell](https://github.com/namei32/akashic-android-shell)，在手机锁屏状态下调用独立后台虚拟屏替你操作 App，支持事件规则热下发与看屏浮层问答；
- **隔离浏览器（`computer`）**：在隔离 Docker 容器内启动完整浏览器并经 H.264 实时推流到网页右侧，支持 AI 自动操作与用户随时点击接管登录/输入。

### 3. 长期记忆与原话精确查证（`markdown_memory` · `akasha` · `history_lookup`）
- `markdown_memory` 使用常驻 WAL 游标把重要经历整理为可读可编辑的 Markdown 长期笔记；
- `akasha` 构建语义关联图谱，召回时先给索引和预览、模型需要核实时再精确回读原文；`history_lookup` 提供轻量无图谱依赖的历史原话只读查证。

### 4. 多 Agent 委派与长任务推进（`subagent` · `codex_control` · `goal` · `scheduler`）
- 复杂研发或调研任务可以派生独立上下文的 `subagent`，或直接编排本地 **Codex / Claude Code** 异步跑完再回报结果；
- `goal`、`scheduler`、`timer` 与 `message_push` 负责跨小时/跨天的目标推进、周期定时任务与主动消息送达。

### 5. 全部 14 个能力包组速查表（共 40 个插件）

<details open>
<summary>展开/收起全部 14 个包组与插件清单（源自 <code>groups.toml</code>）</summary>

| 包组 | 包含插件 | 解决什么问题 |
|---|---|---|
| **值班 (`watch`)** | `watch`、`userinformation` | 事件流值班判断、时间线自学习与跨插件统一用户画像只读查询 |
| **手机端侧 (`mobile`)** | `phone-use`、`phone-assist`、`mobile_pwa` | Android 后台虚拟屏与前台双模操控、低功耗事件订阅、看屏浮层唤起 |
| **记忆 (`memory`)** | `markdown_memory`、`akasha`、`history_lookup` | Markdown 长期记忆、语义关联召回与历史原话精确查证 |
| **子任务委派 (`delegate`)** | `subagent`、`subagent_codex`、`subagent_claude_code`、`codex_control` | 独立子智能体并行执行、Codex / Claude Code 长任务接管与监控 |
| **看图与浏览器 (`senses`)** | `vision`、`computer` | 多模态视觉理解、Docker H.264 交互式云端浏览器 |
| **定时与提醒 (`schedule`)** | `timer`、`scheduler`、`message_push` | 持久化周期任务调度、一次性倒计时与跨通道主动推送 |
| **信息订阅 (`feed`)** | `feed` | RSS 与自定义网页脚本定时抓取并接入值班事件流 |
| **长期目标 (`goal`)** | `goal` | 面向复杂长任务的目标拆解与持续跟进 |
| **工作台 (`workbench`)** | `workspace_changes`、`markdown_reader`、`terminal` | Git 变更审阅、工作区文档阅读与集成终端 |
| **对话体验 (`chat`)** | `session_title`、`main_session`、`projects`、`privacy_mask`、`meme` | 自动命名会话、项目目录隔离、隐私打码与表情包图库 |
| **联网检索 (`web`)** | `standard_web`、`web_fetch_http`、`web_search_exa`、`web_search_searxng` | 网页正文抓取、Exa / SearXNG 搜索引擎接入 |
| **模型通道 (`models`)** | `codex`、`gemini`、`opencode-go` | 扩展 Codex、Gemini 与 OpenCode Go 原生模型连接 |
| **外部通道 (`channels`)** | `telegram_sender`、`telegram_channel` | Telegram 双向消息收发接入 |
| **开发者工具 (`advanced`)** | `design`、`visuals`、`stable_view`、`code_review` | 交互式可视化图表附件、设计画布与代码审查工作流 |

</details>

---

## 二、这套插件仓库解决了哪四个核心工程难题？

把 40 个自带前后端代码、第三方依赖和数据库迁移的插件做成“可随时热插拔、互不干扰、升级不断线”，背后依靠一套确定性的合成与单包发布流水线：

```mermaid
flowchart LR
    DEV["main 源码分支\n按插件存放后端 + 前端 + 探针"]
    PIN["CORE_REF\n固定 Core 基线版本"]
    SYNTH["合成完整验证树\nextra_ci.py compose"]
    CHECK["全量自动化门禁\n边界检查 · ruff · pyright\n前端类型/样式 · 迁移只追加 · 真实探针"]
    PACK["按插件独立打包\nextra_ci.py build"]
    BRANCH["内容寻址发布分支\nrelease/<插件名> & index.json\n（内容不变 SHA 不变）"]
    HOT["运行中的 Core 零重启热装\nakashic pkg install / upgrade"]

    DEV --> SYNTH
    PIN --> SYNTH
    SYNTH --> CHECK --> PACK --> BRANCH --> HOT
```

1. **难题一：插件和 Core 拆在两个仓库里，怎么保证合入的代码不会打破底层契约？**
   - **解法**：仓库根部通过 [CORE_REF](./CORE_REF) 锁定基准 Core 版本，每次 PR 与合并时 CI 都会把 `plugins/` 与 `frontend/` 覆盖合成到完整 Core 代码树中，统一运行 `plugin_boundary.py` 层级边界检查（新增插件须在 [extra_tiers.toml](./extra_tiers.toml) 声明为 `extra` 层）、`ruff`、`pyright`、前端类型/样式校验，以及 `watch` / `scheduler` / `markdown_memory` 的真实入口探针。
2. **难题二：用户只想升级其中一个插件，怎么避免下载整个大仓库或触发无效重装？**
   - **解法**：CI 为每个插件编译好开箱即用的产物树（含构建好的前端 `web_module` / `static`），单独推送到无父提交、固定时间戳的 `release/<插件名>` 分支，并生成全局元数据 `index` 分支（包含包体积、自动解析的包间依赖及宿主机前置条件如 `docker`）。**产物内容不变，commit SHA 就严格不变**，Core 端可精准判断增量升级。
3. **难题三：不同插件需要不同的 Python 第三方库，怎么避免依赖冲突或源码包现场编译失败？**
   - **解法**：插件进程内依赖写入各自目录的 `requirements.inprocess.txt`，受 Core 锁约束并在独立环境加载（Core 同名包优先，依赖完全一致的插件自动复用同一环境）；对仅有源码分发（sdist）的纯 Python 库（如 `jieba`），通过 `wheels/` + [wheels.lock.json](./wheels.lock.json) 固定 `SOURCE_DATE_EPOCH` 做逐字节可重现构建校验。
4. **难题四：带数据库的插件（如 `scheduler`）迭代时，怎么防止改坏线上旧用户的表结构？**
   - **解法**：CI 强制运行 `check_yoyo_migrations.py` 校验，已发布的迁移脚本和目录条目只允许追加、严禁回改或删除。

---

## 三、安装与本地开发验证

### 在运行中的 Akashic Core 上安装插件（零重启）

除了在网页「功能设置 → 插件」中勾选安装，也可通过 CLI 按单个插件或 [groups.toml](./groups.toml) 分组安装与升级：

```bash
akashic pkg install watch
akashic pkg install @mobile
akashic pkg upgrade
```

### 在本地复现合成树检查与单包构建

请在插件仓库根目录运行，使用与 Core 一致的 Python 和 Node 工具链。以下以 `watch` 为例。

```bash
# 1. 拉取对应基线 Core 并合成完整源码树
work=$(mktemp -d)
git clone https://github.com/namei32/akashic.git "$work/core"
git -C "$work/core" checkout "$(cat CORE_REF)"
python scripts/extra_ci.py compose --core "$work/core" --synth "$work/synth"

(cd "$work/synth" && uv venv && uv pip install -r requirements-dev.txt -e sdk/python && npm ci --ignore-scripts)
source "$work/synth/.venv/bin/activate"

# 2. 在合成树中构建各插件 release/* 分支与 index.json
python scripts/extra_ci.py build --core "$work/core" --synth "$work/synth" --bare "$work/release.git" --plan "$work/plan.json"
git -C "$work/release.git" ls-tree -r release/watch

# 3. 在合成树中运行门禁与静态检查
cd "$work/synth"
python scripts/plugin_boundary.py check
ruff check plugins/watch
pyright plugins/watch
npm run typecheck
```
