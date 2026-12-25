"""Herdr 多机器 Agent 编排空间插件：聚合本机与 SSH 远端 Herdr，将多 Harness 渲染为统一纸墨界面。"""
from __future__ import annotations

from agent.plugin_composition import RUNTIME_STARTED, RUNTIME_STOPPING, Context
from pydantic import BaseModel, Field, field_validator

from plugins.assets.contract import INSTALLED_ASSETS
from plugins.design.contract import DESIGN_BRIDGE
from plugins.host_execution.contract import PROCESS_STREAMS
from plugins.jobs.contract import JOB_NOTICES
from plugins.operations.contract import OPERATIONS_V1
from plugins.tools.contract import TOOLS
from plugins.ui.contract import UI
from plugins.visuals.contract import VISUAL_RENDERER
from plugins.watch.contract import WATCH_EVENTS

from . import dashboard
from .contract import HERDR_SERVICE
from .operations import register_operations
from .protocol import MachineConfig
from .service import HerdrService
from .tools import register_tools


class WindowsHostConfig(BaseModel):
    binary: str = Field(pattern=r"^/mnt/[a-z]/(?:[^/\r\n]+/)*herdr[.]exe$", description="WSL 内挂载的 Windows Herdr 绝对路径")
    session: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", description="已运行的 Windows Herdr 会话")


    @field_validator("binary")
    @classmethod
    def reject_relative_segments(cls, value: str) -> str:
        if {".", ".."} & set(value.split("/")):
            raise ValueError("Windows Herdr 路径不能包含相对路径段")
        return value


class HerdrConfig(BaseModel):
    windows_host: WindowsHostConfig | None = Field(default=None, description="为本机 WSL 显式接入 Windows 原生 Herdr")
    local_session: str = Field(default="default", description="本机 Herdr 会话名")
    local_socket: str = Field(default="", description="自定义本机 Herdr socket 路径（留空则按会话名解析）")


api_version = 3
name = "herdr"
version = "1.2.0"
desc = "多机器 Herdr 编排空间：连接本机、SSH 远端与 Windows 宿主 Herdr，将 Codex、Agy 等渲染为统一纸墨对话"
inject = ()


async def apply(ctx: Context) -> None:
    cfg = HerdrConfig.model_validate(ctx.config)
    windows_host = None
    if cfg.windows_host is not None:
        windows_host = MachineConfig(
            id="windows-host", label="Windows 原生", transport="windows_host",
            session=cfg.windows_host.session, herdr_bin=cfg.windows_host.binary,
        )
    service = HerdrService(
        ctx.data_root, local_session=cfg.local_session, local_socket=cfg.local_socket, windows_host=windows_host,
    )
    _ = await ctx.provide(HERDR_SERVICE, service)
    _ = await ctx.effect(lambda: service.close, label="herdr-service")
    _ = await ctx.on(RUNTIME_STARTED, lambda _: service.start())
    _ = await ctx.on(RUNTIME_STOPPING, lambda _: service.close())

    async def attach_jobs(child: Context) -> None:
        service.watches.bind(child.require(JOB_NOTICES))
        _ = await child.effect(lambda: lambda: service.watches.bind(None), label="herdr-jobs-cleanup")

    _ = await ctx.inject(
        (INSTALLED_ASSETS,),
        lambda child: child.require(INSTALLED_ASSETS).register(child, "skills", "skills"),
        name="herdr-skills",
    )
    _ = await ctx.inject((JOB_NOTICES, HERDR_SERVICE), attach_jobs, name="herdr-jobs")
    _ = await ctx.inject((TOOLS, HERDR_SERVICE), lambda child: register_tools(child, service), name="herdr-tools")

    async def register_ui(child: Context) -> None:
        _ = await child.require(UI).register(
            child,
            web="web_module.js",
            dashboard=lambda: dashboard,
            requires=("shell.pages.v1",),
        )

    async def attach_streams(child: Context) -> None:
        service.attach_process_streams(child, child.require(PROCESS_STREAMS))
        _ = await child.effect(lambda: service.detach_process_streams, label="herdr-host-streams-cleanup")

    async def attach_visuals(child: Context) -> None:
        service.attach_visual_renderer(child.require(VISUAL_RENDERER))
        _ = await child.effect(lambda: service.detach_visual_renderer, label="herdr-visuals-cleanup")

    async def attach_design(child: Context) -> None:
        service.attach_design_bridge(child.require(DESIGN_BRIDGE))
        _ = await child.effect(lambda: service.detach_design_bridge, label="herdr-design-cleanup")

    async def attach_watch_events(child: Context) -> None:
        service.attach_watch_events(child.require(WATCH_EVENTS))
        _ = await child.effect(lambda: service.detach_watch_events, label="herdr-watch-events-cleanup")

    _ = await ctx.inject((PROCESS_STREAMS,), attach_streams, name="herdr-host-streams")
    _ = await ctx.inject((VISUAL_RENDERER,), attach_visuals, name="herdr-visuals")
    _ = await ctx.inject((DESIGN_BRIDGE,), attach_design, name="herdr-design")
    _ = await ctx.inject((WATCH_EVENTS,), attach_watch_events, name="herdr-watch-events")
    _ = await ctx.inject((UI, HERDR_SERVICE), register_ui, name="herdr-ui")
    _ = await ctx.inject((OPERATIONS_V1, HERDR_SERVICE), lambda child: register_operations(child, service), name="herdr-operations")
