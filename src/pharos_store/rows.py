"""Map chain reads to snapshot rows. Shared by the worker (DB writes) and the bot (on-demand views)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from eth_utils import to_bytes, to_checksum_address

from pharos_chain.events import jsonable
from pharos_chain.results import Ok, Result, status_of
from pharos_chain.state import GlobalRead, PoolRead, PositionRead

POOL_COMPARE = (
    "derived_status", "total_stake", "stake_snapshot", "pending_withdraw_stake", "commission_rate",
    "pending_commission_rate", "pending_commission_epoch", "delegation_enabled", "delegator_count", "owner",
    "pending_owner", "is_pending_update", "description", "endpoint",
)
GLOBAL_COMPARE = ("current_epoch", "paused", "total_stake", "epoch_duration_ms", "implementation")
POSITION_COMPARE = ("effective_stake", "pending_amount", "unclaimed_reward", "stake", "principal_stake")


def addr_bytes(address: str) -> bytes:
    return to_bytes(hexstr=to_checksum_address(address))


def addr_str(raw: bytes | None) -> str | None:
    return to_checksum_address(raw) if raw is not None else None


def ts(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _put(row: dict[str, Any], avail: dict[str, str], field: str, res: Result, value: Any) -> None:
    st = status_of(res)
    avail[field] = st
    row[field] = value if st == "ok" else None


def pool_row(pr: PoolRead, as_of_time: datetime) -> dict[str, Any]:
    row: dict[str, Any] = {"pool_id": pr.pool_id, "as_of_block": pr.block, "as_of_time": as_of_time}
    avail: dict[str, str] = {}
    f = pr.fields
    v = f["validator"]
    vi = v.value if isinstance(v, Ok) else None
    _put(row, avail, "description", v, vi.description if vi else None)
    _put(row, avail, "endpoint", v, vi.endpoint if vi else None)
    _put(row, avail, "owner", v, addr_bytes(vi.owner) if vi else None)
    _put(row, avail, "raw_status", v, vi.status if vi else None)
    _put(row, avail, "total_stake", v, vi.total_stake if vi else None)
    _put(row, avail, "stake_snapshot", v, vi.stake_snapshot if vi else None)
    _put(row, avail, "pending_withdraw_stake", v, vi.pending_withdraw_stake if vi else None)
    _put(row, avail, "pending_withdraw_window", v, vi.pending_withdraw_window if vi else None)
    _put(row, avail, "pending_owner", v, addr_bytes(vi.pending_owner) if vi else None)
    _put(row, avail, "derived_status", pr.status, pr.status.value if isinstance(pr.status, Ok) else None)
    _put(row, avail, "is_pending_update", f["pending_update"], getattr(f["pending_update"], "value", None))
    _put(row, avail, "commission_rate", f["commission_rate"], getattr(f["commission_rate"], "value", None))
    pc = f["pending_commission"]
    _put(row, avail, "pending_commission_rate", pc, pc.value.new_rate if isinstance(pc, Ok) else None)
    _put(row, avail, "pending_commission_epoch", pc, pc.value.effective_epoch if isinstance(pc, Ok) else None)
    _put(row, avail, "delegation_enabled", f["delegation_enabled"], getattr(f["delegation_enabled"], "value", None))
    _put(row, avail, "delegator_count", f["delegator_count"], getattr(f["delegator_count"], "value", None))
    dl = f["delegators"]
    _put(row, avail, "listed_delegator_count", dl, len(dl.value) if isinstance(dl, Ok) else None)
    _put(row, avail, "owner_reward", f["owner_reward"], getattr(f["owner_reward"], "value", None))
    row["availability"] = avail
    return row


def global_row(g: GlobalRead, as_of_time: datetime, implementation: str | None) -> dict[str, Any]:
    row: dict[str, Any] = {"id": 1, "as_of_block": g.block, "as_of_time": as_of_time}
    avail: dict[str, str] = {}
    f = g.fields
    _put(row, avail, "current_epoch", f["current_epoch"], getattr(f["current_epoch"], "value", None))
    _put(row, avail, "paused", f["paused"], getattr(f["paused"], "value", None))
    _put(row, avail, "total_stake", f["total_stake"], getattr(f["total_stake"], "value", None))
    _put(row, avail, "commission_scale", f["commission_scale"], getattr(f["commission_scale"], "value", None))
    _put(row, avail, "epoch_duration_ms", f["epoch_duration_ms"], getattr(f["epoch_duration_ms"], "value", None))
    cfg = f["cfg"]
    _put(row, avail, "chain_config", cfg, addr_bytes(cfg.value) if isinstance(cfg, Ok) else None)
    row["implementation"] = addr_bytes(implementation) if implementation else None
    avail["implementation"] = "ok" if implementation else "unavailable"
    row["availability"] = avail
    return row


def position_row(pos: PositionRead, as_of_time: datetime) -> dict[str, Any]:
    row: dict[str, Any] = {
        "address": addr_bytes(pos.address),
        "pool_id": pos.pool_id,
        "as_of_block": pos.block,
        "as_of_time": as_of_time,
    }
    avail: dict[str, str] = {}
    d, p = pos.delegator, pos.pending
    _put(row, avail, "stake", d, d.value.stake if isinstance(d, Ok) else None)
    _put(row, avail, "principal_stake", d, d.value.principal_stake if isinstance(d, Ok) else None)
    _put(row, avail, "pending_amount", pos.pending_stake, getattr(pos.pending_stake, "value", None))
    _put(row, avail, "activation_epoch", p, p.value.activation_epoch if isinstance(p, Ok) else None)
    _put(row, avail, "can_activate_now", p, p.value.can_activate_now if isinstance(p, Ok) else None)
    eff = pos.effective_stake
    _put(row, avail, "effective_stake", eff, getattr(eff, "value", None))
    _put(row, avail, "unclaimed_reward", pos.reward, getattr(pos.reward, "value", None))
    cls = pos.classification()
    row["classification"] = cls
    avail["classification"] = "ok" if cls != "unavailable" else "unavailable"
    row["availability"] = avail
    return row


def json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return jsonable(value)
