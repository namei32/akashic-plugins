"""手机事件的持久交接。只记录原表行号与规则指纹；不复制通知正文，不替 Watch 决定去向。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
import sqlite3
import time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .events import PhoneSubscriptionRule

GAP = 15 * 60_000
SPAN = 90 * 60_000


def install(db: sqlite3.Connection) -> None:
    # 旧库没有已确认直通的逐行凭据。只保存一次迁移高水位，不扫表也不回填原文。
    db.execute('CREATE TABLE IF NOT EXISTS watch_cutover (legacy_tail INTEGER NOT NULL)')
    db.execute('INSERT INTO watch_cutover SELECT COALESCE((SELECT MAX(id) FROM events),0) '
               'WHERE NOT EXISTS (SELECT 1 FROM watch_cutover)')
    db.execute('CREATE TABLE IF NOT EXISTS watch_reserved (row_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE)')
    db.execute('CREATE TABLE IF NOT EXISTS missing_clock (row_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE)')
    db.execute('''CREATE TABLE IF NOT EXISTS watch_pending (
        row_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
        policy TEXT NOT NULL, summary INTEGER NOT NULL, anchor INTEGER, known_time INTEGER NOT NULL)''')


def fingerprint(rule: PhoneSubscriptionRule) -> str:
    return sha256(json.dumps(rule.to_wire(), sort_keys=True).encode()).hexdigest()


def eligible(rule: PhoneSubscriptionRule, package: str, adapter: str, now: int) -> bool:
    return (rule.enabled and rule.actions.emit_watch and rule.adapter == adapter
            and (rule.expires_at is None or rule.expires_at * 1000 > now)
            and rule.matches_package(package))


def enqueue(db: sqlite3.Connection, row_id: int, rule: PhoneSubscriptionRule, known: bool) -> None:
    mode = rule.actions.media_mode
    summary = rule.adapter == 'media' and (mode == 'summary' or (mode == 'auto' and rule.id == 'media-playback'))
    db.execute('INSERT INTO watch_pending VALUES (?,?,?,NULL,?)', (row_id, fingerprint(rule), summary, known))


@dataclass(frozen=True)
class Dispatch:
    ids: tuple[int, ...]
    items: list[dict[str, object]]
    delay: float | None
    dropped: int


def _instant(row: sqlite3.Row, zone: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(row['ts_ms'] / 1000, zone)


def _context(row: sqlite3.Row) -> str:
    payload = json.loads(row['payload_json'])
    if row['adapter'] != 'notification':
        return ''
    labels = {'notification_posted': '通知发布', 'notification_updated': '通知更新', 'notification_removed': '通知移除，不能推断已读或撤回'}
    parts = [labels.get(row['event_type'], '通知快照，可能不完整')]
    for field, label in [('notification_ref','通知'), ('conversation_ref','会话'), ('order_ref','订单')]:
        ref = payload.get(field)
        if isinstance(ref, str) and re.fullmatch('[a-fA-F0-9]{16,128}', ref):
            # 一个通知槽可能被不同消息复用；相同引用只用于回查，不据此吞掉更新。
            scoped = json.dumps([row['device_id'], row['package_name'], field, ref]).encode()
            parts.append(label + '#' + sha256(scoped).hexdigest()[:16])
    return ' · '.join(parts) + '｜'


def _project(rows: list[sqlite3.Row], rule: PhoneSubscriptionRule, zone: ZoneInfo, now: int) -> dict[str, object]:
    first, last = rows[0], rows[-1]
    source = rule.actions.watch_source or f"phone.{last['adapter']}"
    at = _instant(last, zone)
    age = now - last['ts_ms']
    transit = last['received_at_ms'] - last['ts_ms']
    state = rule.actions.watch_state
    title = last['title'] or f"{last['adapter']}: {last['package_name'] or last['event_type']}"
    text = last['summary'] or last['package_name'] or last['event_type']
    key = f"phone:{last['device_id']}:{last['event_id']}"
    if first['summary_mode']:
        state = False
        key = f"phone:segment:{first['id']}:{first['event_id']}"
        title = '媒体活动片段（非当前状态）'
        begin = _instant(first, zone).isoformat(timespec='seconds')
        text = (f"{first['package_name']} {begin} 至 {at.isoformat(timespec='seconds')}，"
                f"{len(rows)} 条播放变化；非连续时长，非本人操作证明。原始记录 #{first['id']} 至 #{last['id']}")
        if rule.actions.redact == 'full':
            samples = list(dict.fromkeys(str(r['summary'])[:90] for r in rows if r['summary']))
            text += '；样本：' + ' / '.join(samples[:3])
    else:
        text = _context(last) + text
    if not last['known_time'] or transit < -5000:
        title = '【设备时间不明或偏快，不作实时依据】' + title
        state = False
    elif not first['summary_mode'] and (age > 30_000 or json.loads(last['payload_json']).get('backfill')):
        title = f'【补传或延迟，时间差{age // 1000}秒；先核实是否仍有效】' + title
        state = False
    return dict(source=source, title=title, text=text, at=at, state=state, key=key)


def prepare(db: sqlite3.Connection, rules: dict[str, PhoneSubscriptionRule], zone: ZoneInfo) -> Dispatch:
    # 单消费者；首次交接前固定分组。重启时只重交同一个稳定 key，不回扫升级前的事件。
    now = int(time.time() * 1000)
    db.execute('BEGIN IMMEDIATE')
    rows = db.execute('''SELECT e.*, p.policy, p.summary AS summary_mode, p.anchor, p.known_time
        FROM watch_pending p JOIN events e ON e.id=p.row_id ORDER BY p.summary,e.id''').fetchall()
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    fixed: dict[int, list[sqlite3.Row]] = {}
    ready: list[list[sqlite3.Row]] = []
    dropped: list[tuple[int]] = []
    delay: float | None = None
    for row in rows:
        rule = rules.get(row['rule_id'])
        if (not rule or not eligible(rule, row['package_name'], row['adapter'], now)
                or fingerprint(rule) != row['policy'] or now - row['received_at_ms'] > 86_400_000):
            dropped.append((row['id'],))
        elif not row['summary_mode']:
            ready.append([row])
        elif row['anchor'] is not None:
            fixed.setdefault(row['anchor'], []).append(row)
        else:
            group = groups.setdefault((row['device_id'], row['rule_id'], row['package_name']), [])
            if group and (not 0 <= row['ts_ms'] - group[-1]['ts_ms'] < GAP
                          or row['ts_ms'] - group[0]['ts_ms'] >= SPAN):
                ready.append(group.copy())
                group.clear()
            group.append(row)
    db.executemany('DELETE FROM watch_pending WHERE row_id=?', dropped)
    ready.extend(fixed.values())
    for group in groups.values():
        end = min(group[-1]['ts_ms'] + GAP, group[0]['ts_ms'] + SPAN, group[0]['received_at_ms'] + SPAN)
        if end <= now:
            ready.append(group)
        else:
            delay = min(delay if delay is not None else float('inf'), (end - now) / 1000)
    ids: list[int] = []
    items: list[dict[str, object]] = []
    for group in ready[:100]:
        first = group[0]
        if first['summary_mode'] and first['anchor'] is None:
            db.executemany('UPDATE watch_pending SET anchor=? WHERE row_id=?', [(first['id'], r['id']) for r in group])
        items.append(_project(group, rules[first['rule_id']], zone, now))
        ids.extend(r['id'] for r in group)
    return Dispatch(tuple(ids), items, delay, len(dropped))
