# Akashic Code Review

按需审查 PR、提交、分支或本地改动。`code-review` Skill 定义审查方法，`code_review` 工具通过 MCP 调用 code-review-graph。
模型在当前会话中判断缺陷；插件提供固定输入、差异、源码和调用关系，不另行调用 LLM。

## 安装与配置

需要支持 `api_version=3`、`tools.v1`、`mcp.servers.v1`、`assets.installed.v1` 的 Akashic。
使用 Akashic 的 `plugin_install` 或当前运行实例的 `plugin-install`，source 指向本 Git 仓库，marketplace 为 local，ref 使用完整 commit。
通过实例的插件配置入口设置执行主机可读取的仓库范围，例如：

```json
{"repo_roots": ["/absolute/path/to/repositories"]}
```

默认范围为空，工具会明确拒绝读取。支持的目录必须位于 MCP 执行主机；Host Bridge 部署需要核对路径映射。
安装 owner 根据 requirements.txt 准备独立 Python 环境。无需运行 `code-review-graph install`，不会写客户端配置、hooks 或源仓库的规则文件。

## 使用

在 Akashic 中请求：“/code-review 审查这个仓库的未提交修改，重点看重试和恢复。”
Skill 会加载工具并准备副本。也可直接调用：

```json
{"operation":"prepare","repo_root":"/absolute/repo","base":"HEAD","working_tree":true}
```

返回 review_id 后，以 `diff` 分页读取差异，以 `read` 读取副本源码，以 `query` 查询调用方或引用关系。
分支/PR 必须先取得真实 base/head 并计算 merge-base，工具按给定的两个提交比较，不猜默认主线。
审查副本将原始提交导出为两个内部 Git 提交，metadata 同时记录原始 SHA；内部 SHA 不能拿去链接 GitHub。

## 数据与行为

- 源仓库只读：读取 Git 对象和选定的工作树，不 checkout、不写 index/refs、不执行源码、hooks 或外部 diff。
- 新审查在插件自己的 `plugin-data/reviews/<id>/` 增加源码副本、metadata 和派生图谱。图谱只在该副本上构建。
- 成功副本不原位更新；复核新变更创建新 id。失败保留不完整目录供诊断，不返回可用 id。
- 不自动删除副本；停用/卸载保留 plugin-data。物理清理按独立数据管理授权执行。
- 最大 20,000 文件、256 MiB；超限明确失败。直接读取 Git blob，不受 export-ignore/subst 影响。符号链接、子模块及源仓库 CRG 缓存显式记录；忽略的未跟踪文件不纳入。稀疏工作树应改用提交审查。
- diff/read 单页最多 30,000 字符；超过此长度的单行通过 omitted_long_lines 显式标记。超大图谱输出返回 output_omitted，需缩小查询或分页读取。
- 静态图谱不能证明动态调用不存在；解析错误和分页截断需写进审查报告。候选代码运行验证需独立授权和隔离环境。
- 不发布 PR 评论、不修改代码、不自动合并。不是 OS 级沙箱。

## 来源

审查角度借鉴 [Anthropic pr-review-toolkit](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/pr-review-toolkit)，本 Skill 独立编写并适配 Akashic。
结构化分析使用 [code-review-graph](https://github.com/tirth8205/code-review-graph) 2.3.9（MIT），通过依赖安装，不内嵌上游源码。

本插件源码采用 MIT；依赖遵循各自许可证。

## 验证

在独立 Python 环境安装 requirements.txt，然后执行 `python scripts/verify_mcp.py`。
它创建临时 Git 仓库、启动真实 stdio MCP 和图谱，核对调用关系、分页、删除前源码、源仓库零改写、快照回读和越界拒绝。
Akashic 正式安装、激活、停用与重启需要另用实际宿主验证；MCP 检查不代表部署验收。
使用 Akashic 的 Python 环境运行 `python scripts/verify_akashic.py --core-root <Core源码目录> --output <新的隔离目录>`，可验证真实安装、工具消息、Skill 资产、重启回读及卸载保留；不连接正式实例或模型。
