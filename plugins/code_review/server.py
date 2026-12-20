"""Narrow MCP adapter: CRG operates exclusively on plugin-owned Git copies."""
from __future__ import annotations

from hashlib import sha256
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import threading
from uuid import uuid4

from fastmcp import FastMCP  # pyright: ignore[reportMissingImports]
from protocol import ReviewRequest  # pyright: ignore[reportMissingImports]

MAX_FILES = 20_000
MAX_BYTES = 256 * 1024 * 1024
MAX_OUTPUT = 100_000
LOCK = threading.Lock()
mcp = FastMCP("akashic-code-review")


def graph_artifact(name: str) -> bool:
    return name.split("/", 1)[0] == ".code-review-graph" or name.startswith(".code-review-graph.db")


def git(root: Path, *args: str, input: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_TERMINAL_PROMPT": "0"}
    result = subprocess.run(["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}",
                             "-C", str(root), *args], env=env, input=input, capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def relative(raw: str) -> str:
    path = PurePosixPath(raw)
    if not raw or path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError("Expected a repository-relative path without .. or .git")
    return path.as_posix()


def source_root(raw: str) -> Path:
    root = Path(raw).resolve(strict=True)
    allowed = [Path(p).resolve(strict=True) for p in json.loads(os.environ.get("CODE_REVIEW_ROOTS", "[]"))]
    if not any(root == parent or root.is_relative_to(parent) for parent in allowed):
        raise ValueError("Repository is outside configured repo_roots; configure the execution-host path first")
    actual = Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if actual != root:
        raise ValueError("repo_root must be the Git repository root")
    return root


def commit_ref(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def export_commit(root: Path, commit: str, target: Path) -> list[str]:
    """Read exact Git blobs; export-ignore/subst and filters cannot alter review evidence."""
    entries, omitted, total = [], [], 0
    for raw in git(root, "ls-tree", "-rlz", "--full-tree", commit).split(b"\0"):
        if not raw:
            continue
        header, raw_name = raw.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        name = relative(raw_name.decode("utf-8"))
        if kind != b"blob" or mode not in {b"100644", b"100755"} or graph_artifact(name):
            omitted.append(name)
            continue
        total += int(size)
        if total > MAX_BYTES or len(entries) >= MAX_FILES:
            raise ValueError("Review copy exceeds 256 MiB or 20,000 files; narrow the repository")
        entries.append((name, oid, int(size), mode))
    stream = io.BytesIO(git(root, "cat-file", "--batch", input=b"".join(e[1] + b"\n" for e in entries)))
    for name, oid, size, mode in entries:
        if stream.readline().split() != [oid, b"blob", str(size).encode()]:
            raise ValueError("Git object response did not match the requested blob")
        content = stream.read(size)
        if len(content) != size or stream.read(1) != b"\n":
            raise ValueError("Incomplete Git object response")
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        file.chmod(0o755 if mode == b"100755" else 0o644)
    return sorted(omitted)


def copy_working_tree(root: Path, target: Path) -> tuple[str, list[str]]:
    if any(row.startswith(b"S ") for row in git(root, "ls-files", "-v", "-z").split(b"\0")):
        raise ValueError("Sparse/skip-worktree inputs are unsupported; review explicit commits instead")
    names = sorted(set(git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")) - {b""})
    if len(names) > MAX_FILES:
        raise ValueError("Working tree exceeds 20,000 files")
    digest, omitted, total = sha256(), [], 0
    for raw in names:
        name = relative(raw.decode("utf-8"))
        path = root / name
        if graph_artifact(name) or path.is_symlink() or not path.resolve().is_relative_to(root) or path.is_dir():
            omitted.append(name)
            continue
        if not path.exists():
            continue
        if path.stat().st_size + total > MAX_BYTES:
            raise ValueError("Working tree exceeds 256 MiB")
        content = path.read_bytes()
        total += len(content)
        if total > MAX_BYTES:
            raise ValueError("Working tree exceeds 256 MiB")
        mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
        digest.update(raw + b"\0" + str(mode).encode() + b"\0" + sha256(content).digest())
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        file.chmod(mode)
    return digest.hexdigest(), omitted


def save_tree(root: Path) -> str:
    git(root, "add", "--all", "--force", "--", ".")
    git(root, "-c", "user.name=Review Snapshot", "-c", "user.email=review@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "--no-verify", "-qm", "review input")
    return commit_ref(root, "HEAD")


def prepare(request: ReviewRequest, data: Path) -> dict:
    from code_review_graph.tools import build_or_update_graph, get_review_context  # pyright: ignore[reportMissingImports]

    assert request.repo_root is not None and request.base is not None
    root = source_root(request.repo_root)
    base, head = commit_ref(root, request.base), commit_ref(root, request.head)
    if request.working_tree and head != commit_ref(root, "HEAD"):
        raise ValueError("working_tree requires head to resolve to the current HEAD")
    review_id = uuid4().hex
    directory, tree = data / review_id, data / review_id / "tree"
    tree.mkdir(parents=True, mode=0o700)
    git(tree, "init", "-q", "--initial-branch=review")
    omitted_base = export_commit(root, base, tree)
    snapshot_base = save_tree(tree)
    for child in tree.iterdir():
        if child.name != ".git":
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    if request.working_tree:
        content_id, omitted_head = copy_working_tree(root, tree)
        if commit_ref(root, "HEAD") != head:
            raise ValueError("Source HEAD changed during capture; prepare a new review")
    else:
        omitted_head = export_commit(root, head, tree)
        content_id = head
    snapshot_head = save_tree(tree)
    files = git(tree, "diff", "--name-only", "-z", snapshot_base, snapshot_head).split(b"\0")
    metadata = {"review_id": review_id, "repo_root": str(root), "base_sha": base, "head_sha": head,
                "working_tree": request.working_tree, "content_id": content_id,
                "snapshot_base": snapshot_base, "snapshot_head": snapshot_head,
                "snapshot_root": str(tree), "omitted_base": omitted_base, "omitted_head": omitted_head,
                "changed_files": [p.decode("utf-8") for p in files if p]}
    os.environ["CRG_DATA_DIR"] = str(directory / "graph")
    build = build_or_update_graph(full_rebuild=True, repo_root=str(tree), postprocess="minimal", recurse_submodules=False)
    if build.get("status") not in {"ok", "partial"}:
        raise RuntimeError(f"Graph build failed: {build}")
    metadata["graph_status"] = build["status"]
    metadata["graph_errors"] = build.get("errors", [])
    context = get_review_context(repo_root=str(tree), base=snapshot_base,
                                 changed_files=metadata["changed_files"], max_files=25, max_results=50)
    if context.get("status") == "error":
        raise RuntimeError(f"Graph context failed: {context}")
    (directory / "review.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    return {**metadata, "graph": build, "context": context,
            "limitations": ["Static graph relationships are incomplete; empty results do not prove absence.",
                            "Ignored untracked files, symlinks, submodules and CRG caches are not reviewed.",
                            "Read every diff page; graph snippets are only a navigation aid."]}


def page(text: str, request: ReviewRequest) -> dict:
    lines = text.splitlines()
    selected, omitted, end, size = [], [], request.start_line - 1, 0
    for line in lines[end:end + request.limit]:
        if len(line) > 30_000:
            if selected:
                break
            omitted.append(end + 1)
            end += 1
            break
        if size + len(line) + 1 > 30_000:
            break
        selected.append(line)
        size += len(line) + 1
        end += 1
    return {"start_line": request.start_line, "total_lines": len(lines),
            "text": "\n".join(selected), "omitted_long_lines": omitted,
            "next_line": end + 1 if end < len(lines) else None}


def bounded(result: dict) -> dict:
    if len(json.dumps(result, ensure_ascii=False)) <= MAX_OUTPUT:
        return result
    return {key: result[key] for key in ("review_id", "base_sha", "head_sha", "content_id", "graph_status") if key in result} | {
        "status": "output_omitted", "incomplete": True,
        "guidance": "Use diff/read pagination or query with a smaller limit; this result was not fully returned."}


@mcp.tool()
def review(request: dict) -> dict:
    """Prepare immutable review inputs, page their diff/source, or query structural context. No edits or publishing."""
    value = ReviewRequest.model_validate(request)
    data = Path(os.environ["AKASHIC_PLUGIN_DATA_DIR"]).resolve() / "reviews"
    with LOCK:
        os.environ["CRG_HOME"] = str(data.parent / "graph-home")
        os.environ["CRG_PARSE_EXECUTOR"] = "thread"
        if value.operation == "prepare":
            return bounded(prepare(value, data))
        assert value.review_id is not None
        directory = data / value.review_id
        metadata = json.loads((directory / "review.json").read_text(encoding="utf-8"))
        source_root(metadata["repo_root"])
        tree = directory / "tree"
        os.environ["CRG_DATA_DIR"] = str(directory / "graph")
        if value.operation == "query":
            from code_review_graph.tools import query_graph  # pyright: ignore[reportMissingImports]
            assert value.target is not None
            result = query_graph(value.pattern, value.target, repo_root=str(tree), max_results=value.limit)
            if result.get("status") == "error":
                raise ValueError(f"Graph query failed: {result}")
            return bounded({"review_id": value.review_id, "graph_status": metadata["graph_status"], "result": result})
        if value.operation == "diff":
            args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                    metadata["snapshot_base"], metadata["snapshot_head"], "--"]
            if value.path:
                args.append(":(literal)" + relative(value.path))
            content = git(tree, *args)
        else:
            assert value.path is not None
            ref = metadata["snapshot_" + value.side]
            content = git(tree, "show", ref + ":" + relative(value.path))
        if b"\0" in content:
            return {"review_id": value.review_id, "status": "binary", "bytes": len(content)}
        return {"review_id": value.review_id, **page(content.decode("utf-8", "replace"), value)}


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
