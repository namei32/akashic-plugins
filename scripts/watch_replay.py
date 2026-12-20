"""在合成 Core 环境运行。默认不发请求；只读事件和判决，不加载当前记忆、执行器或账户配置。

PYTHONPATH=. python scripts/watch_replay.py --root /isolated/watch --day 2026-12-19 --encode
--scene 可给人工封存的 JSON（tick、ids、memory、portrait、orders、cases、turns、states、critical）；
传 --trace 时用真实批次核对封存材料。--batch 可重复，可跨日指定 日期:批次；
--critical 事先标记应叫醒，--quiet 标记不应叫醒。标签只供事后评分，不发给模型。
--ledger 必须为配套离线 SQLite backup，禁止指向运行中的账本。--baseline-repo 选固定旧版分拣器。
--shadow 对隔离副本当日到达的全部事件按原提交批次旁路分拣，次日可结算；不接执行器、不推进游标。
要求 --trace、--ledger 和 --baseline-repo。默认不推理；只有显式指定本地 Ollama 或模拟端口才发请求。
影子范围是该副本已有的到达记录，不保证来源没有漏报或当日已经结束。历史失败分开计数，不重做。
comparable 仅指分拣结果；usage_comparable 还要求两边每次请求都有输入、输出、缓存。
cost_comparable 只代表已核实原材、固定基线和制品的本机 token 对照，不是价格、线上账单或 SLA。
输出只含编号、指纹、去向与统计，不含正文。
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from time import perf_counter_ns
import http.client
import json
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from uuid import uuid4
from typing import Any, cast
from zoneinfo import ZoneInfo

from watch_baseline import REF, load
from plugins.ledger.contract import Message, decode_body
from plugins.models.contract import ModelUsage, parse_openai_usage
from plugins.watch import panel, recent
from plugins.watch.briefing import Briefing
from plugins.watch.events import read_day
from plugins.watch.replay import Case, compare, original_refs, validate
from plugins.watch.trace import Trace, digest
from plugins.watch.watcher import Call, ModelFailure, Reply


def record(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ModelFailure("本地推理服务返回了无效对象")
    return cast(dict[str, Any], raw)


def measured(raw: object) -> ModelUsage | None:
    # 用量畸形不抹掉有效判决，也不把未知缓存当作零。只接纳一致的计数。
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    try:
        usage = parse_openai_usage(data)
    except RuntimeError:
        return None
    inputs, outputs, cached = usage.input_tokens, usage.output_tokens, usage.cached_input_tokens
    hit, miss = data.get("prompt_cache_hit_tokens"), data.get("prompt_cache_miss_tokens")
    if data.get("prompt_tokens") is None and (hit is None or miss is None):
        return None
    if inputs is None or outputs is None or (cached is not None and cached > inputs):
        return None
    total = data.get("total_tokens")
    if total is not None and (type(total) is not int or total != inputs + outputs):
        return None
    if (hit is not None and hit != cached) or (miss is not None and (hit is None or hit + miss != inputs)):
        return None
    other = data.get("cached_tokens")
    if other is not None and (type(other) is not int or other != cached):
        return None
    return usage


def local(port: int, model: str | None, messages: Sequence[Mapping[str, object]], tools: Sequence[Mapping[str, object]],
          ollama: bool = False) -> Reply:
    # 不继承代理、认证，不跟随重定向。端口必须由操作者明确提供。
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        request: dict[str, object] = {"model": model, "messages": messages, "tools": tools, "stream": False}
        if ollama:
            # Ollama 原生接口的工具参数是对象。固定上限与种子，不改服务或模型的全局配置。
            wire: list[dict[str, Any]] = json.loads(json.dumps(messages))
            names: dict[str, str] = {}
            for entry in wire:
                for call in entry.get("tool_calls", []):
                    fn = call["function"]
                    names[call["id"]] = fn["name"]
                    fn["arguments"] = json.loads(fn["arguments"])
                if entry["role"] == "tool":
                    entry["tool_name"] = names[entry["tool_call_id"]]
            request.update(messages=wire, think=False, keep_alive="1m", truncate=False,
                           options={"num_ctx": 8192, "num_predict": 1536, "temperature": 0, "seed": 42})
        else:
            request["temperature"] = 0
        client.request("POST", "/api/chat" if ollama else "/v1/chat/completions", json.dumps(request).encode(),
                       {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise ModelFailure(f"本地推理服务 HTTP {response.status}")
        body = response.read(4_000_001)
        if len(body) > 4_000_000:
            raise ModelFailure("本地推理回复过大")
        data = record(json.loads(body))
        if data.get("error"):
            raise ModelFailure("本地推理缺少有效回复")
        if ollama:
            if data.get("done") is not True or data.get("done_reason") != "stop" or data.get("prompt_eval_count", 0) >= 8192:
                raise ModelFailure("模型未完整返回或超出回放窗口")
            data["usage"] = {"prompt_tokens": data.get("prompt_eval_count"), "completion_tokens": data.get("eval_count")}
            msg = record(data["message"])
        else:
            raw_choice, = data["choices"]
            choice = record(raw_choice)
            if choice["finish_reason"] not in ("stop", "tool_calls"):
                raise ModelFailure("模型未完整返回")
            msg = record(choice["message"])
        if msg.get("role") != "assistant" or msg.get("refusal"):
            raise ModelFailure("没有有效的助手回复")
        calls: list[Call] = []
        raw_calls = msg.get("tool_calls")
        if raw_calls is not None and not isinstance(raw_calls, list):
            raise ModelFailure("模型工具调用不是数组")
        for value in cast(list[object], raw_calls if raw_calls is not None else []):
            raw = record(value)
            function = record(raw["function"])
            arguments = function["arguments"]
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    pass
            cid = raw.get("id") or f"local-{len(messages)}-{len(calls)}"
            calls.append(Call(cid, function["name"], cast(dict[str, object], arguments) if isinstance(arguments, dict) else str(arguments)))
        name = data.get("model")
        return Reply(msg.get("content") or "", tuple(calls), name if isinstance(name, str) else "",
                     measured(data.get("usage")))
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, IndexError) as exc:
        raise ModelFailure(type(exc).__name__) from exc
    finally:
        client.close()


def dialogue(path: Path | None, keys: list[str], scope: str) -> list[recent.Turn]:
    if not keys:
        return []
    if not path or not path.is_file() or any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-journal', '-shm')):
        raise ValueError('需要独立、已关闭的账本备份')
    if len(keys) > 800 or len(set(keys)) != len(keys):
        raise ValueError('消息列表无效')
    turns: list[recent.Turn] = []
    seq = -1
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        _ = db.execute('pragma trusted_schema=OFF')
        # 软删不移除消息。先从备份目录核对可见性，再读正文；不能拿仍存在的 id 代替目录授权。
        try:
            catalog = db.execute('SELECT s.key,s.attributes FROM sessions s JOIN messages m ON m.session_key=s.key '
                                 'WHERE m.id=? AND s.deleted_at IS NULL', (keys[0],)).fetchall()
            if len(catalog) != 1 or digest(catalog[0][0]) != scope:
                raise ValueError('原会话已移入回收站、缺失或范围不同')
            session, attributes = catalog[0]
            match json.loads(attributes):
                case {'visibility': 'listed'}:
                    pass
                case _:
                    raise ValueError('原会话不是可见的主对话')
        except (sqlite3.Error, json.JSONDecodeError, TypeError) as exc:
            raise ValueError('无法核对备份中的原会话目录') from exc
        for key in keys:
            rows = db.execute('SELECT id,session_key,seq,ts,author,source,body,metadata FROM messages '
                              'WHERE id=? AND session_key=?', (key, session)).fetchall()
            if len(rows) != 1 or rows[0][2] <= seq:
                raise ValueError('原始消息缺失、顺序异常或对话范围不同')
            mid, sid, seq, ts, author, source, body, meta = rows[0]
            turn = recent.project(Message(mid, sid, seq, datetime.fromisoformat(ts), author, source, decode_body(body), json.loads(meta)))
            if not turn:
                raise ValueError('原始消息不可用于还原当时的对话')
            turns.append(turn)
    return turns


def captured(args: argparse.Namespace, zone: ZoneInfo) -> Case:
    day, batch = args.day, args.batch
    base = args.trace / 'replay-inputs'
    path = base / f'{day}-{batch}.json'
    if base.is_symlink() or path.is_symlink() or path.stat().st_size > 1_000_000:
        raise ValueError('封存路径无效或过大')
    raw = json.loads(path.read_text(encoding='utf-8'))
    trace = Trace(args.trace, zone, enabled=False)
    parts = [trace.read(day + timedelta(days=i)) for i in range(2)]
    records = [r for rows, _ in parts for r in rows if r.get('batch') == batch]
    matches = [r for r in records if r.get('stage') == 'judging']
    if len(matches) != 1 or any(gaps for _, gaps in parts) or raw.get('schema') != 1 or raw['batch'] != batch:
        raise ValueError('原追踪有缺口或批次无效')
    row, ids = matches[0], raw['ids']
    tick = datetime.fromisoformat(raw['tick'])
    if (row.get('capture') != digest(raw) or row['events'] != ids or row['tick'] != raw['tick']
            or not tick.tzinfo or tick.date() != day or not all(re.fullmatch(r'e[0-9]+', key) for key in ids)):
        raise ValueError('封存内容与原始追踪不一致')
    pool = [e for i in reversed(range(15)) for e in read_day(args.root, day - timedelta(days=i)) if e.id in ids]
    if [e.id for e in pool] != ids:
        raise ValueError('事件缺失、顺序不符或有重复')
    scope, compact, refs = row.get('scope'), row.get('compact'), row.get('refs')
    if not isinstance(scope, str) or not isinstance(compact, bool) or not isinstance(refs, dict):
        raise ValueError('批次缺少作用域、输入策略或指纹')
    turns = dialogue(args.ledger, raw['messages'], scope)
    if any(t.at > tick for t in turns):
        raise ValueError('混入未来对话')
    scene = Briefing(tick, raw['memory'], raw['portrait'], raw['orders'], raw['cases'], turns, raw['states'])
    refs = cast(dict[str, str], refs)
    if not all(isinstance(k, str) and isinstance(v, str) and re.fullmatch('[a-f0-9]{64}', v) for k, v in refs.items()):
        raise ValueError('指纹格式错误')
    actual = original_refs(pool, scene, compact, refs)
    if actual != refs:
        raise ValueError('原始事件、策略或输入材料已变化，不发送请求')
    verdicts = [r['routes'] for r in records if r['stage'] == 'judged']
    committed = sum(r['stage'] == 'committed' for r in records)
    history: dict[str, str] = {}
    if committed:
        if len(verdicts) != 1 or committed != 1 or not isinstance(verdicts[0], dict):
            raise ValueError('提交证据有冲突')
        routes = cast(dict[str, object], verdicts[0])
        if set(routes) != set(ids):
            raise ValueError('已提交的事件编号不一致')
        for key, value in routes.items():
            if not isinstance(key, str) or not isinstance(value, str) or value not in ('wake', 'log', 'inbox'):
                raise ValueError('历史去向不可用')
            history[key] = value
    return Case(scene, tuple(pool), history, frozenset(args.critical).intersection(ids), batch, actual, compact)


def cases(args: argparse.Namespace) -> list[Case]:
    root, day, zone = args.root, args.day, ZoneInfo(args.timezone)
    if args.batch:
        return [captured(args, zone)]
    events = read_day(root, day)
    path = root / "events" / f"{day.isoformat()}.jsonl"
    if not events or len(events) != len(path.read_bytes().splitlines()):
        raise ValueError("样本为空或存在损坏行，不能视作完整回放")
    pool = {e.id: e for e in events}
    if len(pool) != len(events):
        raise ValueError("样本有重复编号")
    history: dict[str, list[str]] = {}
    # 文件按接纳日分片，判决按实际值班日写入；跨日积压仍只按全局事件编号关联。
    for offset in range(15):
        for tick in panel.read_ticks(root, day + timedelta(days=offset)):
            for row in cast(list[dict[str, str]], tick["verdicts"]):
                if row["id"] in pool and row["source"] == pool[row["id"]].source:
                    history.setdefault(row["id"], []).append(row["to"])
    historical = {key: r[0] for key, r in history.items() if len(r) == 1}
    if not args.scene:
        # 旧日志不含批次，按相同负载重新切块，不能伪称复原当班。
        briefing = Briefing(datetime.combine(day, time.min, zone), "", "", "", "", [], "")
        return [Case(briefing, tuple(events[i:i+40]), {e.id: historical[e.id] for e in events[i:i+40] if e.id in historical})
                for i in range(0, len(events), 40)]
    raw: dict[str, Any] = json.loads(args.scene.read_text(encoding="utf-8"))
    tick = datetime.fromisoformat(raw["tick"])
    turns = [recent.Turn(datetime.fromisoformat(t["at"]), t["kind"], t["text"], t["source"]) for t in raw["turns"]]
    if tick.tzinfo is None or any(not t.at.tzinfo or t.at > tick for t in turns):
        raise ValueError("时间无时区或混入未来对话")
    briefing = Briefing(tick, raw["memory"], raw["portrait"], raw["orders"], raw["cases"], turns, raw["states"])
    ids = raw["ids"]
    row: dict[str, Any] = {}
    if args.trace:
        trace = Trace(args.trace, zone, enabled=False)
        records, gaps = trace.read(args.trace_day or day)
        matches = [r for r in records if r.get("stage") == "judging" and r.get("batch") == raw["batch"]]
        if gaps or len(matches) != 1 or matches[0]["events"] != ids or matches[0]["tick"] != raw["tick"]:
            raise ValueError("批次、编号、时刻或追踪完整性不匹配")
        row = matches[0]
        if (not re.fullmatch("[a-f0-9]{32}", str(row.get("batch", ""))) or not isinstance(row.get("refs"), dict)
                or not isinstance(row.get("compact"), bool)):
            raise ValueError("追踪缺少批次、指纹或输入策略")
    return [Case(briefing, tuple(pool[key] for key in ids), {i: historical[i] for i in ids if i in historical},
                 frozenset(raw.get("critical", [])), row.get("batch", ""), row.get("refs", {}), row.get("compact", False))]


def shadow_batches(root: Path, trace_root: Path, day: date, zone: ZoneInfo) -> tuple[list[str], dict[str, object]]:
    """先从事件原件确定分母，而非从能跑通的封存反推覆盖率。批次不可切开补样本。"""
    log = root / 'events' / f'{day}.jsonl'
    ids = [e.id for e in read_day(root, day)]
    owned = set(ids)
    if (not ids or len(ids) != len(owned) or not all(re.fullmatch('e[0-9]+', k) for k in ids)
            or len(log.read_bytes().splitlines()) != len(ids)):
        raise ValueError('影子分拣需要完整、无重复的当日事件原件')
    trace = Trace(trace_root, zone, enabled=False)
    received: list[str] = []
    phases: dict[str, list[str]] = {}
    attempts: list[dict[str, object]] = []
    for part in (day, day + timedelta(days=1)):
        rows, gaps = trace.read(part)
        if gaps:
            raise ValueError('影子分拣遇到追踪坏行')
        for row in rows:
            stage, batch = str(row['stage']), str(row.get('batch', ''))
            if stage in ('received', 'judging'):
                events = row.get('events')
                if not isinstance(events, list) or not events or not all(isinstance(k, str) for k in cast(list[object], events)):
                    raise ValueError('追踪缺少原始事件编号')
                keys = cast(list[str], events)
                if stage == 'received':
                    received.extend(k for k in keys if part == day or k in owned)
                elif owned.intersection(keys):
                    attempts.append(row)
            if stage in ('judging', 'judged', 'failed', 'committed'):
                phases.setdefault(batch, []).append(stage)
    if received != ids:
        raise ValueError('接收追踪与原件缺失、重复或顺序不符')
    batches: list[str] = []
    committed: list[str] = []
    scopes: set[str] = set()
    failures = 0
    for row in attempts:
        batch = str(row['batch'])
        scopes.add(str(row.get('scope', '')))
        if not re.fullmatch('[a-f0-9]{32}', batch):
            raise ValueError('影子分拣的批次标识无效')
        if phases[batch] == ['judging', 'failed']:
            failures += 1
            continue
        if phases[batch] != ['judging', 'judged', 'committed']:
            raise ValueError('存在未结算或终态冲突的批次，不能跳过')
        tick = datetime.fromisoformat(str(row['tick']))
        if tick.tzinfo is None or tick.date() not in (day, day + timedelta(days=1)):
            raise ValueError('原始批次时间超出影子范围')
        committed.extend(cast(list[str], row['events']))
        batches.append(f'{tick.date()}:{batch}')
    if committed != ids or len(scopes) != 1 or not re.fullmatch('[a-f0-9]{64}', next(iter(scopes))):
        raise ValueError('存在未覆盖、重复、跨日混批或跨主对话事件，拒绝部分对照')
    return batches, {'arrival_day': str(day), 'received': len(ids), 'committed_batches': len(batches),
                     'failed_attempts': failures, 'cohort': digest([ids, batches])}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--root", type=Path, required=True)
    _ = parser.add_argument("--day", type=date.fromisoformat, required=True)
    _ = parser.add_argument("--timezone", default="Asia/Shanghai")
    _ = parser.add_argument("--scene", type=Path, action="append", help="同一负载的场景，可重复传入；不同批次交替先后顺序")
    _ = parser.add_argument("--ollama", action="store_true", help="本地原生接口，禁用思考，使用固定采样参数和 8192 窗口")
    _ = parser.add_argument("--batch", action="append", help="封存批次编号或 日期:批次，可多次提供；缺省日期为 --day")
    _ = parser.add_argument("--quiet", action="append", default=[], help="事先标注的不应叫醒事件，可多次提供")
    _ = parser.add_argument("--ledger", type=Path)
    _ = parser.add_argument("--critical", action="append", default=[], help="事先标注的关键事件编号，可多次提供")
    _ = parser.add_argument("--baseline-repo", type=Path, help="含指定旧提交的 extra Git 仓库")
    _ = parser.add_argument("--trace", type=Path, help="插件数据根目录（非 trace 子目录）")
    _ = parser.add_argument("--trace-day", type=date.fromisoformat)
    _ = parser.add_argument("--encode", action="store_true", help="额外计算首轮 messages 和 tools 的 JSON 编码量，非模型账单")
    _ = parser.add_argument("--local-port", type=int)
    _ = parser.add_argument("--model")
    _ = parser.add_argument("--kind", choices=("mock", "inference"))
    _ = parser.add_argument("--shadow", action="store_true", help="从隔离副本核对当日到达的全部事件，按原提交批次只做分拣对照")
    args = parser.parse_args()
    shadow = None
    if args.shadow:
        if (args.batch or args.scene or args.trace_day or not args.trace or not args.ledger or not args.baseline_repo
                or (args.local_port is not None and not args.ollama and args.kind != 'mock')):
            parser.error('影子分拣需要独立的 --trace、--ledger 和 --baseline-repo，不能另选样本或使用未核实的推理后端')
        args.batch, shadow = shadow_batches(args.root, args.trace, args.day, ZoneInfo(args.timezone))
    if args.ollama and (args.kind != "inference" or not args.local_port or not args.model or "cloud" in args.model.lower()):
        parser.error("仅允许明确指定的本机推理模型与端口")
    if args.batch:
        if (not all(re.fullmatch(r'(?:[0-9]{4}-[0-9]{2}-[0-9]{2}:)?[0-9a-f]{32}', b) for b in args.batch)
                or not args.trace or args.scene or args.trace_day):
            parser.error("--batch 要求合法批次和 --trace，不能混用人工材料或 --trace-day")
    elif args.ledger or args.critical or (args.trace and not args.scene):
        parser.error("--ledger 和 --critical 只用于 --batch；--trace 需要 --scene 或 --batch")
    if args.local_port is not None and not (0 < args.local_port <= 65535 and args.model and args.kind):
        parser.error("向本机发送材料须提供有效端口、模型和推理类型")
    def encode(messages: Sequence[Mapping[str, object]], tools: Sequence[Mapping[str, object]]) -> int:
        return len(codec.encode_ordinary(json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False, separators=(",", ":"))))
    async def complete(model_id: str | None, messages: Sequence[Mapping[str, object]], tools: Sequence[Mapping[str, object]]) -> Reply:
        return await asyncio.to_thread(local, args.local_port, model_id, messages, tools, args.ollama)
    baseline = load(args.baseline_repo) if args.baseline_repo else None
    experiment = uuid4().hex
    source = Path(recent.__file__).parent
    candidate = digest({name: (source / (name + '.py')).read_text(encoding='utf-8') for name in
                        ('watcher', 'events', 'recent', 'observations', 'briefing', 'replay')})
    selections: list[dict[str, object]] = []
    for key in cast(list[str], args.batch or []):
        day, _, batch = key.rpartition(":")
        selections.append({"day": date.fromisoformat(day) if day else args.day, "batch": batch})
    if not selections:
        selections = [{"scene": scene} for scene in args.scene or [None]]
    # 先核完整组，任何一批有缺口都不能发出一半的实验。
    workload = [case for item in selections for case in cases(argparse.Namespace(**{**vars(args), **item}))]
    for case in workload:
        _ = validate(case)
    all_ids = [e.id for case in workload for e in case.events]
    if shadow is not None and (any(not case.historical for case in workload) or
            digest([all_ids, [f'{case.briefing.now.date()}:{case.batch}' for case in workload]]) != shadow['cohort']):
        parser.error('影子负载与原提交记录不一致')
    if len(set(all_ids)) != len(all_ids):
        parser.error("同一实验不能重复计入相同事件编号")
    critical = {k for case in workload for k in case.critical}
    quiet = set(args.quiet)
    if (not (critical | quiet | set(args.critical)).issubset(all_ids) or critical & quiet
            or any(not case.critical.issubset(e.id for e in case.events) for case in workload)):
        parser.error("标注有冲突或不属于本次负载")
    if args.encode:
        import tiktoken
        codec = tiktoken.get_encoding("o200k_base")
    artifact = None
    if args.ollama:
        # 核对本地模型身份，不能把远程转发服务当成无外发的 Ollama 模型。
        with closing(http.client.HTTPConnection("127.0.0.1", args.local_port, timeout=10)) as connection:
            connection.request("GET", "/api/tags")
            tags = json.loads(connection.getresponse().read(4_000_000))["models"]
            matches = [m for m in tags if m.get("name") == args.model]
            if len(matches) != 1 or not re.fullmatch(r"[a-f0-9]{64}", str(matches[0].get("digest"))):
                parser.error("未找到唯一的本机模型制品")
            artifact = matches[0]["digest"]
            connection.request("POST", "/api/show", json.dumps({"model": args.model}))
            response = connection.getresponse()
            info = json.loads(response.read(8_000_000))
            if response.status != 200 or info.get("remote_host") or info.get("remote_model") or not info.get("model_info"):
                parser.error("不是可确认的本机模型")
    for n, case in enumerate(workload):
        # 指纹覆盖投影前的整份材料，包括未显示的对话摘录。报告不带正文或会话编号。
        turns: list[dict[str, object]] = [{**asdict(t), "at": t.at.isoformat()} for t in case.briefing.turns]
        scene_hash = digest({"tick": case.briefing.now.isoformat(), "events": [asdict(e) for e in case.events],
                             "memory": case.briefing.memory, "portrait": case.briefing.portrait,
                             "orders": case.briefing.orders, "cases": case.briefing.cases, "states": case.briefing.states,
                             "turns": turns})
        times: list[int] = []
        async def timed(model_id: str | None, messages: Sequence[Mapping[str, object]],
                        tools: Sequence[Mapping[str, object]]) -> Reply:
            start = perf_counter_ns()
            try:
                return await complete(model_id, messages, tools)
            finally:
                times.append(perf_counter_ns() - start)
        report = await compare(case, args.model or "", timed if args.local_port else None, encode if args.encode else None,
                               reverse=bool(n % 2), baseline=baseline)
        report.update(cost_comparable=bool(report["usage_comparable"] and report["tools_match"]
                                           and report["input_match"] and args.batch
                                           and baseline and artifact and args.kind == "inference"),
                      scene_hash=scene_hash, quiet=sorted(quiet.intersection(e.id for e in case.events)))
        for arm in (("compact", "full") if n % 2 else ("full", "compact")):
            stats = cast(dict[str, Any], report[arm])
            calls = stats["calls"]
            for step, elapsed in zip(stats["steps"], times[:calls], strict=True):
                step["request_ms"] = round(elapsed / 1e6, 3)
            stats["request_ms"] = round(sum(times[:calls]) / 1e6, 3) if calls else None
            del times[:calls]
        if times:
            raise ValueError("请求计数不符")
        report.update(kind=args.kind if args.local_port else "offline", material="captured" if args.batch else "provided" if args.scene else "events_only",
                      baseline=REF if baseline else None, experiment=experiment, candidate=candidate,
                      protocol="ollama:8192:1536:seed42:no-think" if args.ollama else "openai" if args.local_port else None,
                      artifact=artifact, batch_count=len(workload), batch_index=n,
                      encoding="o200k_base:json" if args.encode else None)
        if shadow is not None:
            report['shadow'] = shadow
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
