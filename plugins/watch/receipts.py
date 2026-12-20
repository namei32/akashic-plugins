"""只读回执核验。消息入账、调用成功、渠道送达是三件事。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from plugins.delivery.contract import DeliveryHistory


def phase(history: DeliveryHistory, mid: str, channel: str, recipient: str) -> str:
    return checked_phase(history.status(mid, channel), mid, channel, recipient)


def checked_phase(row: Mapping[str, object] | None, mid: str, channel: str, recipient: str) -> str:
    if not row:
        return "missing"
    if row.get("message_id") != mid or row.get("channel") != channel or row.get("recipient") != recipient:
        return "mismatch"
    status = row.get("status")
    if status in ("prepared", "started"):
        return str(status)
    receipt = row.get("receipt")
    if (status in ("delivered", "failed", "rejected") and isinstance(receipt, Mapping)
            and cast(Mapping[str, object], receipt).get("status") == status):
        return str(status)
    return "unconfirmed"
