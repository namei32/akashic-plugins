"""Opt-in review workflow; MCP owns all graph subprocesses and their cleanup."""
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.plugin_composition import Context
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.ledger.contract import ContentPart
from plugins.mcp.contract import MCP_SERVERS, McpServerDefinition
from plugins.tools.contract import TOOLS, CallSource, Result
from .protocol import ReviewRequest

api_version = 3
name = "code_review"
version = "0.1.0"
desc = "按需审查代码变更：固定审查副本、查询调用关系并生成有证据的报告"
inject = (TOOLS, MCP_SERVERS, INSTALLED_ASSETS)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repo_roots: list[str] = Field(default_factory=list)


class ReviewTool:
    idempotent = False

    def __init__(self, ctx: Context):
        self.ctx = ctx

    async def prepare(self, arguments: Mapping[str, object], source: CallSource | None = None):
        try:
            return ReviewRequest.model_validate(dict(arguments)).model_dump()
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        servers = self.ctx.require(MCP_SERVERS)
        async with servers.open(self.ctx, "code-review-graph") as server:
            async with server.route() as route:
                reply = await route.call("review", {"request": dict(arguments)}, timeout=300)
        return Result("success" if reply.success else "error", (ContentPart("text", reply.output),))

    async def query(self, key: str) -> None:
        return None


async def apply(ctx: Context) -> None:
    config = Config.model_validate(ctx.config)
    if any(not Path(path).is_absolute() for path in config.repo_roots):
        raise ValueError("repo_roots must contain absolute paths on the execution host")
    await ctx.require(INSTALLED_ASSETS).register(ctx, "skills", "skills")
    await ctx.require(MCP_SERVERS).register(ctx, McpServerDefinition(
        name="code-review-graph", command=("python", "server.py"),
        env={"CODE_REVIEW_ROOTS": json.dumps(config.repo_roots)},
        candidate_env={"CODE_REVIEW_ROOTS": json.dumps(config.repo_roots)},
        required_tools=("review",),
    ))
    catalog = ctx.require(TOOLS)
    await catalog.declare_group(ctx, always_on=False, description=desc)

    @asynccontextmanager
    async def open_tool(_state: Mapping[str, object]) -> AsyncIterator[ReviewTool]:
        yield ReviewTool(ctx)

    await catalog.register(ctx, name="code_review", description=(
        "先加载 code-review Skill。prepare 用显式 base/head 创建插件自有副本和图谱；"
        "diff/read 分页读取该副本；query 查询调用关系。不会修改源仓库或发布评论。"
        "索引 partial、输出截断、未解析关系必须在报告中说明。"),
        parameters=ReviewRequest.model_json_schema(), open=open_tool, idempotent=False,
    )
