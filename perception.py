"""Bounded, read-only projections of device reports. No inferred time beyond a sample."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .events import PhoneEventStore

Row = dict[str, Any]
_ADAPTERS = ("foreground", "media", "location", "device")
_FRESH_S = {"foreground": 300, "media": 300, "location": 1800, "device": 900}


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and -1e16 < value < 1e16:
        return float(value)
    return None


def report_origin(p: Row) -> str:
    source = str(p.get("source", "")).lower()
    display = p.get("display_id", p.get("displayId"))
    tags = " ".join(
        str(p.get(k, "")).lower()
        for k in ("source", "actor", "display", "display_type", "display_scope", "origin")
    )
    if (
        (display is not None and str(display) != "0")
        or any(word in tags for word in ("virtual", "agent", "automation", "akashic"))
        or any(
            p.get(k)
            for k in (
                "agent_foreground_overlap",
                "virtual_display_match",
                "virtual_display",
                "is_virtual",
                "is_virtual_display",
                "agent",
                "is_agent",
                "agent_generated",
            )
        )
    ):
        return "excluded"
    if p.get("display_scope", "default") not in ("default", "main", "physical"):
        return "unknown"
    # ShellHelper.checkForegroundChange samples Display.DEFAULT_DISPLAY; UsageStats does not identify a display.
    return "main_display" if source == "uid2000_observer" else "unknown"


def _sample(e: Row, now: int) -> Row:
    age = (now - e["ts_ms"]) / 1000
    status = "observed" if age <= _FRESH_S[e["adapter"]] else "stale"
    delayed = bool(e["payload"].get("backfill")) or abs(e["clock_delta_ms"]) > 30_000
    return {
        "record_id": e["record_id"],
        "received_at_ms": e["received_at_ms"],
        "clock_delta_ms": e["clock_delta_ms"],
        "possible_backfill": delayed,
        "event_id": e["event_id"],
        "at": e["ts_iso"],
        "age_s": round(age, 1),
        "status": "delayed" if delayed and status == "observed" else status,
    }


def _apps(rows: list[Row], cutoff: int, now: int) -> Row:
    totals: dict[str, float] = defaultdict(float)
    omitted: dict[str, int] = defaultdict(int)
    sessions: list[Row] = []
    covered_until = cutoff
    for e in rows:
        p, pkg = e["payload"], e["package_name"]
        origin = report_origin(p)
        if origin != "main_display":
            omitted[origin] += 1
            continue
        if e["event_type"] != "app_session":
            continue
        end = _number(p.get("exited_at_ms", e["ts_ms"]))
        duration = _number(p.get("duration_s"))
        start = _number(p.get("entered_at_ms"))
        if start is None and end is not None and duration is not None:
            start = end - duration * 1000
        if not pkg or start is None or end is None or not (0 < start < end <= now) or end <= cutoff:
            omitted["invalid_or_outside"] += 1
            continue
        seconds = round(max(0, end - max(covered_until, start)) / 1000, 3)
        covered_until = max(end, covered_until)
        if seconds:
            totals[pkg] += seconds
            sessions.append({**_sample(e, now), "package_name": pkg, "seconds": seconds})
        else:
            omitted["overlap"] += 1
    return {
        "main_display_seconds": {k: round(v, 3) for k, v in totals.items()},
        "sessions": sessions[::-1],
        "omitted_events": dict(omitted),
    }


def _media(rows: list[Row], now: int) -> list[Row]:
    last: dict[str, Row] = {}
    sessions: list[Row] = []
    for e in rows:
        pkg, p, ts = e["package_name"], e["payload"], e["ts_ms"]
        if report_origin(p) == "excluded":
            last.pop(pkg, None)
            continue
        group = last.get(pkg)
        if not pkg or not group or ts - group["last_ms"] >= 900_000 or ts - group["first_ms"] >= 5_400_000:
            group = {"package_name": pkg, "first_ms": ts, "started_at": e["ts_iso"], "tracks": []}
            sessions.append(group)
            last[pkg] = group
        track = {k: str(p.get(k) or "")[:160] for k in ("title", "artist", "album")}
        tracks = group["tracks"]
        if not tracks or tracks[-1]["metadata"] != track:
            tracks.append({"metadata": track, "changes": []})
        state = str(p.get("state") or e["event_type"].removeprefix("media_"))[:40]
        tracks[-1]["changes"].append(
            {"record_id": e["record_id"], "at": e["ts_iso"], "state": state, "event_id": e["event_id"]}
        )
        group.update(
            last_ms=ts,
            last_state=state,
            actor="unknown",
            latest=_sample(e, now),
            span_s=(ts - group["first_ms"]) / 1000,
        )
    return sorted(sessions, key=lambda s: s["last_ms"], reverse=True)


def _point(p: Row) -> tuple[float, float, float] | None:
    lat, lon, acc = (_number(p.get(k)) for k in ("lat", "lon", "accuracy_m"))
    if lat is None or lon is None or acc is None or abs(lat) > 90 or abs(lon) > 180 or not 0 < acc <= 150:
        return None
    return math.radians(lat), math.radians(lon), acc


def _places(rows: list[Row], now: int) -> list[Row]:
    samples: list[Row] = []
    previous = None
    for e in rows:
        p = e["payload"]
        point = _point(p)
        item = {
            **_sample(e, now),
            "accuracy_m": _number(p.get("accuracy_m")),
            "change": "isolated" if point else "unreliable",
        }
        if previous and point and 0 < (gap := e["ts_ms"] - previous[0]) <= 1_800_000:
            lat, lon, acc = point
            a, b, err = previous[1]
            h = math.sin((a - lat) / 2) ** 2 + math.cos(lat) * math.cos(a) * math.sin((b - lon) / 2) ** 2
            distance = 12_742_000 * math.asin(math.sqrt(min(1, h)))
            change = "uncertain"
            if distance - acc - err >= 200:
                change = "possible_departure_or_move"
            elif distance + acc + err <= 200 and gap >= 300_000:
                change = "possible_stay"
            item.update(
                change=change,
                distance_m=round(distance),
                gap_s=gap / 1000,
                from_event_id=previous[2],
                from_accuracy_m=err,
            )
        samples.append(item)
        previous = (e["ts_ms"], point, e["event_id"]) if point else None
    return samples[::-1]


def _signals(rows: list[Row], now: int) -> Row:
    signals: Row = {}
    for e in sorted(rows, key=lambda row: (row["ts_ms"], row["record_id"])):
        if e["event_type"] == "audio_becoming_noisy":
            signals["audio_becoming_noisy"] = {**_sample(e, now), "value": True}
        for k in (
            "screen",
            "charging",
            "transport",
            "interruption_filter",
            "ringer_mode",
            "bridge_connected",
            "audio_mode",
            "music_active",
        ):
            if k in ("audio_mode", "music_active") and report_origin(e["payload"]) == "excluded":
                continue
            value = e["payload"].get(k)
            if isinstance(value, (str, int)):
                signals[k] = {**_sample(e, now), "value": value[:64] if isinstance(value, str) else value}
    return signals


def _coincidence(
    signals: Row, groups: list[Row], locations: list[Row], foreground: list[Row], now: int
) -> Row:
    candidates: Row = dict(signals)
    if groups:
        g = groups[0]
        candidates["media"] = {**g["latest"], "value": g["last_state"]}
    if locations and locations[0]["change"] != "unreliable":
        candidates["location"] = {**locations[0], "value": locations[0]["change"]}
    if foreground:
        e = foreground[-1]
        if e["event_type"] == "app_foreground" and report_origin(e["payload"]) == "main_display":
            candidates["foreground"] = {**_sample(e, now), "value": e["package_name"]}
    return {k: v for k, v in candidates.items() if v["age_s"] <= 300 and v["status"] == "observed"}


def annotate_state(state: Row, view: Row) -> None:
    """Keep legacy slots, but do not present delayed, suspect or unmatched rows as fresh."""
    for device, slots in state["devices"].items():
        latest = view["devices"].get(device, {}).get("latest_by_adapter", {})
        for kind, slot in slots.items():
            evidence = latest.get(kind)
            if not evidence or evidence["at"] != slot["observed_at_iso"]:
                if slot["status"] != "stale":
                    slot["status"] = "unverified"
                continue
            slot["status"] = evidence["status"]
            if kind in ("foreground", "media") and report_origin(slot["payload"]) == "excluded":
                slot["status"] = "excluded"
            elif kind == "location" and not _point(slot["payload"]):
                slot["status"] = "unreliable"
            elif kind == "foreground" and slot["status"] == "observed":
                if report_origin(slot["payload"]) != "main_display" or evidence["event_type"] != "app_foreground":
                    slot["status"] = "historical"
    if state["devices"] and not any(
        slot["status"] == "observed" for slots in state["devices"].values() for slot in slots.values()
    ):
        state["status"] = "unknown"


def project(
    store: PhoneEventStore,
    *,
    device_id: str | None,
    package_name: str | None,
    adapter: str | None,
    since_hours: float,
    limit: int,
    online: set[str] | None,
) -> Row:
    instant = datetime.now(UTC)
    now = int(instant.timestamp() * 1000)
    cutoff = now - int(since_hours * 3600000)
    by_device: dict[str, dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
    capped: list[str] = []
    rejected = 0
    for kind in _ADAPTERS:
        if adapter and kind != adapter:
            continue
        result = store.query_recent_events(
            adapter=kind, device_id=device_id, since_hours=since_hours, package_name=package_name, limit=100
        )
        events = cast(list[Row], result["events"])
        if len(events) == 100:
            capped.append(kind)
        for e in reversed(events):
            if e["clock_known"] and e["device_id"] and cutoff <= e["ts_ms"] <= now:
                by_device[e["device_id"]][kind].append(e)
            else:
                rejected += 1
    devices: Row = {}
    ids = {device_id} if device_id else set(by_device).union(online or ())
    for dev in sorted(ids):
        streams = by_device[dev]
        media = _media(streams["media"], now)
        locations = _places(streams["location"], now)
        signals = _signals([e for rows in streams.values() for e in rows], now)
        apps = _apps(streams["foreground"], cutoff, now)
        apps["sessions"] = apps["sessions"][:limit]
        latest_media = streams["media"][-1] if streams["media"] else None
        current_media = media if latest_media and report_origin(latest_media["payload"]) != "excluded" else []
        devices[dev] = {
            "excluded_media_records": [
                e["record_id"] for e in streams["media"] if report_origin(e["payload"]) == "excluded"
            ],
            "bridge_online": None if online is None else dev in online,
            "latest_by_adapter": {
                k: {**_sample(v[-1], now), "event_type": v[-1]["event_type"]}
                for k, v in streams.items() if v
            },
            "media_sessions": media[:limit],
            "apps": apps,
            "locations": locations[:limit],
            "device_signals": signals,
            "within_5min": _coincidence(signals, current_media, locations, streams["foreground"], now),
        }
    return {
        "queried_at": instant.isoformat(),
        "since_hours": since_hours,
        "devices": devices,
        "possibly_capped_adapters": capped,
        "ignored_clock_or_device": rejected,
        "fresh_for_s": _FRESH_S,
        "limits": "每类最多扫描100条，时长仅统计窗口内已结束主屏会话，重叠只计一次；不是本人使用证明。"
        "媒体来源未知，不归因本人；跨度非播放时长；位置仅比较半小时内相邻点，不能证明路线、持续停留或当前所在地。"
        "同窗信号不代表因果、本人在场或睡眠；连接仅为查询时桥接快照，null 未核，不刷新旧事件。补传和漏报均可能。"
        "bridge_connected 是事件入队时信号，delayed 表示补传或时钟偏差；按 device_id + event_id 用 recent_events 核对；健康另查 user_information_list/query。",
    }
