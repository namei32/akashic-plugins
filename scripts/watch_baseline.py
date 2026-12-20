"""只为离线工具装配固定的旧分拣器。只接受已审核的两个 blob，不导入旧插件、Runtime 或执行器。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
from pathlib import Path
import subprocess
import sys
from types import ModuleType

from plugins.watch.briefing import Materials
from plugins.watch.events import Event
from plugins.watch.replay import Baseline
from plugins.watch.watcher import SYSTEM, TOOLS, Complete, Files, ModelFailure, Outcome, Reply

REF = '58eafe4a9d32f4ce99f8bdc5019be98be3004f7a'
BLOBS = {'events': '7ed35a177caec017b4f1f8ec732c9c62c06eb0299ff43ce5f49090b669ebffd8',
         'watcher': 'f75559366bd0d72ec6ba09e1d5ce9fbb04683c0e4fa7b213b70a0afb20217e26'}


def load(repo: Path) -> Baseline:
    package = '_watch_pinned_' + REF
    for name, expected in BLOBS.items():
        blob = subprocess.check_output(['git', '-C', str(repo), 'cat-file', 'blob', f'{REF}:plugins/watch/{name}.py'])
        if hashlib.sha256(blob).hexdigest() != expected:
            raise ValueError('旧版源文件非指定版本，不执行')
        module = ModuleType(package + '.' + name)
        module.__package__ = package
        sys.modules[module.__name__] = module
        exec(compile(blob, f'{REF}/{name}.py', 'exec'), module.__dict__)
    old = sys.modules[package + '.watcher']
    fmt = sys.modules[package + '.events']
    if (old.SYSTEM, old.TOOLS) != (SYSTEM, TOOLS):
        raise ValueError('基础规则或工具已改变，不能按同一策略对照')

    async def run(complete: Complete, model: str, scene: Materials, batch: Sequence[Event], files: Files,
                  lookup: Callable[[str], Event | None]) -> Outcome:
        if scene.body != '\n'.join(fmt.line(event) for event in batch):
            raise ValueError('完整材料与旧事件渲染不一致')
        lookups: dict[str, int] = {}
        async def call(model_id: str | None, messages: Sequence[Mapping[str, object]],
                       tools: Sequence[Mapping[str, object]]) -> Reply:
            try:
                reply = await complete(model_id, messages, tools)
            except ModelFailure as exc:
                raise old.ModelFailure(str(exc)) from exc
            for item in reply.calls:
                if item.name in {'read_file', 'list_dir', 'grep', 'read_event'}:
                    lookups[item.name] = lookups.get(item.name, 0) + 1
            return reply
        result = await old.judge(call, [model], scene.standing, scene.live, batch, files, lookup)
        return Outcome(verdicts=result.verdicts, model=result.model, lookups=lookups)
    return run
