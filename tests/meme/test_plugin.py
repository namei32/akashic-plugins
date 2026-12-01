from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from agent.plugins.manager import PluginManager
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.content import plugin as content_module
from plugins.content.contract import CONTENT
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachments import ChannelAttachmentArtifactStore
from plugins.ledger.contract import Output, json_value
from plugins.ledger.log import MessageLog
from tests.fixtures.plugin_workspace import initialize_plugin_workspace

MEME_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "meme"


def _write_manifest(root: Path, categories: dict[str, object]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "manifest.json"
    path.write_text(json.dumps({"categories": categories}, ensure_ascii=False), encoding="utf-8")
    return path


def _write_image(root: Path, category: str, name: str = "001.png") -> Path:
    directory = root / category
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    return path


@pytest.mark.asyncio
async def test_real_manager_meme_protocol_artifacts_and_skill(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    initialize_plugin_workspace(workspace)
    memes = workspace / "memes"
    shy = _write_image(memes, "shy")
    manifest = _write_manifest(memes, {"shy": {"desc": "害羞", "enabled": True}})

    plugin_home = tmp_path / "plugins"
    core_plugins = Path(content_module.__file__).parents[1]
    for provider in ("ledger", "content", "assets"):
        shutil.copytree(core_plugins / provider, plugin_home / provider)
    shutil.copytree(
        MEME_PLUGIN_DIR,
        plugin_home / "meme",
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", "__pycache__"),
    )

    log = MessageLog(workspace / "sessions.db")
    records = ArtifactStore(workspace / "sessions.db")
    physical = ChannelAttachmentArtifactStore(workspace=workspace, metadata_store=records)
    manager = PluginManager(plugin_dirs=[plugin_home], workspace=workspace)
    await manager.load_all()
    await manager.start_runtime()
    root = manager.live_root
    assert root is not None
    generation = manager.generation("meme")
    assert generation is not None and generation.fiber is not None
    try:
        async with generation.fiber.context.runtime_scope():
            assets = root.context.require(INSTALLED_ASSETS)(generation.fiber.context)
            assert any(
                asset.category == "skills" and (asset.root_dir / "meme-manage" / "SKILL.md").is_file()
                for asset in assets
            )

        content = root.context.require(CONTENT)
        async with content.bind() as old_view:
            assert "<meme:shy>" in old_view.prompts[0]
            happy = _write_image(memes, "happy")
            _write_manifest(memes, {"happy": {"desc": "开心", "enabled": True}})
            changed = manifest.stat().st_mtime + 2
            os.utime(manifest, (changed, changed))
            assert "<meme:shy>" in old_view.prompts[0]

            parts, metadata = await old_view.decode("好的 <meme:shy>")
            artifact_ids = tuple(str(part.value) for part in parts if part.kind == "artifact_ref")
            assert len(artifact_ids) == 1
            assert json_value(metadata["meme"]) == {
                "version": 1,
                "category": "shy",
                "selection": "random",
                "status": "selected",
            }
            assert physical.resolve_refs(artifact_ids)[0].sha256
            assert shy.read_bytes() == b"\x89PNG\r\n\x1a\nfixture"

            writer = log.writer(
                "session",
                author="model",
                source="conversation",
                body_types=(Output,),
                content=old_view.checks,
                check_metadata=old_view.check_metadata,
            )
            saved = writer.append("reply", Output(parts, "complete"), metadata=metadata)
            assert json_value(saved.metadata)["meme"]["category"] == "shy"
            assert saved.body.parts[-1].kind == "artifact_ref"

        async with content.bind() as new_view:
            assert "- happy: 开心" in new_view.prompts[0] and "- shy: 害羞" not in new_view.prompts[0]
            literal = "这里的 <meme:happy> 是格式说明，不是发送请求。"
            literal_parts, literal_metadata = await new_view.decode(literal)
            assert "".join(str(part.value) for part in literal_parts) == literal and not literal_metadata

            parts, metadata = await new_view.decode("`示例 <meme:happy>`\n真的 <meme:happy>")
            assert any(part.kind == "artifact_ref" for part in parts)
            assert json_value(metadata["meme"])["category"] == "happy"
            assert happy.read_bytes() == b"\x89PNG\r\n\x1a\nfixture"

            missing_parts, missing = await new_view.decode("试试 <meme:absent>")
            assert not any(part.kind == "artifact_ref" for part in missing_parts)
            assert json_value(missing["meme"])["status"] == "missing"

        outside = tmp_path / "private.png"
        outside.write_bytes(b"private")
        (memes / "happy" / "linked.png").symlink_to(outside)
        with pytest.raises(ValueError, match="素材根目录之外"):
            async with content.bind():
                pass
    finally:
        await manager.terminate_all()
        records.close()
        log.close()
        assert root.receipt().effects == ()
