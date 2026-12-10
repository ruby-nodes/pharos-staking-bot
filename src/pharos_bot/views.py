"""Data views. Every dynamic value is rendered through pharos_bot.render."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from eth_utils import to_checksum_address

from pharos_chain.discovery import SOURCE_LABELS, SOURCES, DiscoveryResult
from pharos_chain.results import Ok, Result, Reverted, Unavailable
from pharos_chain.state import PositionRead, WalletRead, legacy_claimable, v5_claimable

from .render import (
    UNAVAILABLE,
    Html,
    ago,
    as_of,
    esc,
    fmt_rate,
    fmt_time,
    fmt_wei,
    full_hex,
    h,
    join,
    short_hex,
    untrusted,
)

STATUS_TEXT = {
    "active": "active",
    "pending_exit": "pending exit",
    "pending_add": "pending add",
    "bootstrapping": "bootstrapping",
    "inactive": "inactive",
    "not_found": "not found",
}
CLASS_TEXT = {
    "active": "active stake",
    "pending_only": "pending stake only",
    "withdrawal_only": "withdrawals only",
    "rewards_only": "unclaimed rewards only",
    "empty": "empty",
    "unavailable": "could not be read",
}
ADD_POOL_HINT = "Missing a pool? Add it manually: /addpool &lt;wallet&gt; &lt;pool_id&gt;"
ALERT_LABELS = {
    "epoch_close": "Epoch-close digest",
    "validator_status": "Validator status",
    "validator_stake": "Validator stake",
    "position_change": "Wallet position changes",
}


@dataclass
class ChainContext:
    gate_open: bool = False
    gate_reason: str | None = None
    upgrade_block: int | None = None
    halted: bool = False
    stale: bool = True
    paused: bool | None = None
    commission_scale: int | None = None
    current_epoch: int | None = None
    epoch_duration_ms: int | None = None
    global_row: dict[str, Any] | None = None
    worker: dict[str, Any] = field(default_factory=dict)


def banner(ctx: ChainContext, block: int | None, t: datetime | None) -> Html:
    lines = [as_of(block, t)]
    if ctx.halted:
        lines.append(Html("⚠️ <b>Indexing halted</b> (integrity check); data may be stale."))
    elif not ctx.gate_open:
        if ctx.upgrade_block:
            lines = [h("<i>as of block {}; contract upgraded, verification pending</i>",
                       f"{block:,}" if block is not None else UNAVAILABLE)]
        else:
            lines.append(Html("⚠️ Contract implementation not approved; data may be stale."))
    if ctx.stale:
        lines.append(Html("⚠️ <b>Chain data unavailable</b> right now (RPC); showing last known values only."))
    return join(lines)


def _field(row: dict[str, Any] | None, name: str, fmt: Any, ctx: ChainContext, stale_ok: bool = False) -> Html:
    if row is None:
        return Html(UNAVAILABLE)
    avail = row.get("availability", {}).get(name)
    if avail == "ok" and (not ctx.stale or stale_ok):
        return esc(fmt(row[name]))
    reason = UNAVAILABLE
    if avail == "reverted" and ctx.paused:
        reason = "unavailable while staking is paused"
    lk = (row.get("last_known") or {}).get(name)
    if lk is not None:
        try:
            val = _from_json(lk["value"], row.get(name))
            return h("{} <i>(last known {} at block {})</i>", reason, fmt(val), f"{lk['block']:,}")
        except (KeyError, TypeError, ValueError):
            pass
    return esc(reason)


def _from_json(v: Any, sample: Any) -> Any:
    if isinstance(v, str) and v.startswith("0x"):
        return bytes.fromhex(v[2:])
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return v


def _status(v: str | None) -> str:
    return STATUS_TEXT.get(v or "", v or UNAVAILABLE)


def _bool(v: bool | None, yes: str = "yes", no: str = "no") -> str:
    return UNAVAILABLE if v is None else (yes if v else no)


def validators_list(rows: list[dict[str, Any]], ctx: ChainContext, query: str | None, page: int, per_page: int = 20) -> Html:
    if not rows:
        if query:
            return h("No validator description matches <code>{}</code> in the indexed pools.", query[:40])
        return Html("Validator data unavailable: no pools have been indexed yet.")
    newest = max(rows, key=lambda r: r["as_of_block"])
    total = len(rows)
    start = page * per_page
    lines = [h("<b>Validators</b> ({} pools{})", total, f", matching “{query[:40]}”" if query else ""),
             banner(ctx, newest["as_of_block"], newest["as_of_time"]), Html("")]
    for r in rows[start : start + per_page]:
        lines.append(h("{}. {} — {} — {}", r["ref"], untrusted(r.get("description") if r["availability"].get("description") == "ok" else None, 32),
                       _field(r, "derived_status", _status, ctx), _field(r, "total_stake", fmt_wei, ctx)))
    lines.append(Html(""))
    lines.append(Html("Open one with /validator &lt;number, pool id or name&gt;. Status is contract status, not node uptime."))
    return join(lines)


def validator_view(row: dict[str, Any] | None, ref: int | None, ctx: ChainContext, refreshed: bool = False) -> Html:
    if row is None:
        return Html("Validator data unavailable: this pool has not been read yet.")
    scale = ctx.commission_scale
    rate = lambda v: fmt_rate(v, scale)  # noqa: E731
    lines = [
        h("<b>Validator #{}</b> {}", ref if ref is not None else "?", untrusted(
            row.get("description") if row["availability"].get("description") == "ok" else None, 64)),
        banner(ctx, row["as_of_block"], row["as_of_time"]) if not refreshed else as_of(row["as_of_block"], row["as_of_time"]),
        Html(""),
        h("Pool ID: <code>{}</code>", full_hex(row["pool_id"])),
        h("Status (contract): <b>{}</b>", _field(row, "derived_status", _status, ctx)),
        h("Total stake: {}", _field(row, "total_stake", fmt_wei, ctx)),
        h("Stake snapshot: {}", _field(row, "stake_snapshot", fmt_wei, ctx)),
        h("Commission: {}", _field(row, "commission_rate", rate, ctx)),
    ]
    pc_ok = row["availability"].get("pending_commission_rate") == "ok" and not ctx.stale
    if pc_ok and (row.get("pending_commission_epoch") or 0) > 0:
        lines.append(h("Pending commission change: {} from epoch {}", rate(row["pending_commission_rate"]),
                       row["pending_commission_epoch"]))
    elif not pc_ok:
        lines.append(h("Pending commission change: {}", _field(row, "pending_commission_rate", rate, ctx)))
    else:
        lines.append(Html("Pending commission change: none"))
    lines += [
        h("Delegation: {}", _field(row, "delegation_enabled", lambda v: _bool(v, "enabled", "disabled"), ctx)),
        h("Delegators: {} (contract count), {} listed", _field(row, "delegator_count", str, ctx),
          _field(row, "listed_delegator_count", str, ctx)),
        h("Owner: <code>{}</code>", _field(row, "owner", lambda v: to_checksum_address(v), ctx)),
        h("Owner unclaimed rewards (commission + self-stake): {}", _field(row, "owner_reward", fmt_wei, ctx)),
        h("Pending update: {}", _field(row, "is_pending_update", _bool, ctx)),
        h("Pending withdraw stake: {}", _field(row, "pending_withdraw_stake", fmt_wei, ctx)),
        h("Endpoint: {}", untrusted(row.get("endpoint") if row["availability"].get("endpoint") == "ok" else None, 80)),
    ]
    return join(lines)


def delegators_view(pool_id: bytes, stakes: list[tuple[str, Result]], block: int, block_time: datetime,
                    start: int, total: int) -> Html:
    lines = [h("<b>Delegators</b> for <code>{}</code>", full_hex(pool_id)), as_of(block, block_time)]
    if not stakes:
        lines.append(Html("The contract lists no delegators for this pool."))
    else:
        lines.append(h("Effective stake · showing {}–{} of {} listed", start + 1, start + len(stakes), total))
        lines.extend(h("<code>{}</code> — {}", address, fmt_wei(stake.value) if isinstance(stake, Ok) else UNAVAILABLE)
                     for address, stake in stakes)
    lines.append(Html("The contract list may include zero-stake or withdrawal-only addresses."))
    return join(lines)


def epoch_view(ctx: ChainContext, last_boundary: dict[str, Any] | None, now: datetime | None = None) -> Html:
    now = now or datetime.now(UTC)
    g = ctx.global_row
    if g is None:
        return Html("Epoch data unavailable: chain state has not been read yet.")
    lines = [Html("<b>Epoch</b>"), banner(ctx, g["as_of_block"], g["as_of_time"]), Html("")]
    lines.append(h("Current epoch: <b>{}</b>", _field(g, "current_epoch", str, ctx)))
    cur = g.get("current_epoch") if g["availability"].get("current_epoch") == "ok" else None
    dur_ms = g.get("epoch_duration_ms") if g["availability"].get("epoch_duration_ms") == "ok" else None
    if last_boundary and last_boundary.get("boundary_block") and (cur is None or last_boundary["epoch_number"] == cur):
        lines.append(h("Last boundary: epoch {} at block {} · {}", last_boundary["epoch_number"],
                       f"{last_boundary['boundary_block']:,}", fmt_time(last_boundary["boundary_timestamp"])))
        if dur_ms and not ctx.stale:
            nxt = last_boundary["boundary_timestamp"] + timedelta(milliseconds=dur_ms)
            if nxt <= now:
                lines.append(Html("Next boundary: expected any moment (≈ estimated)"))
            else:
                mins = int((nxt - now).total_seconds() // 60)
                lines.append(h("Next boundary: ≈ {} (in about {} h {} min, ≈ estimated)", fmt_time(nxt), mins // 60, mins % 60))
        else:
            lines.append(Html("Next boundary: unavailable"))
    else:
        lines.append(Html("Last boundary: unknown (indexing started mid-epoch; known after the next boundary)"))
        lines.append(Html("Next boundary: unavailable"))
    lines.append(h("Epoch duration: {}", _field(g, "epoch_duration_ms", lambda v: f"{v // 1000:,} s", ctx)))
    return join(lines)


def _res(r: Result, fmt: Any, ctx: ChainContext) -> Html:
    if isinstance(r, Ok):
        return esc(fmt(r.value))
    if isinstance(r, Reverted) and ctx.paused:
        return Html("unavailable while staking is paused")
    return Html(UNAVAILABLE)


def coverage_line(sources: dict[str, dict[str, Any]] | None, block: int | None, probed: int | None = None) -> Html:
    if not sources:
        return Html("Sources checked: none yet (discovery has not run for this wallet).")
    parts = []
    for key in SOURCES:
        s = sources.get(key)
        label = SOURCE_LABELS[key]
        if key == "s5" and probed is not None:
            label = f"{label} ({probed} pools)"
        mark = "✓" if s and s.get("status") == "ok" else f"✗ {s.get('status') if s else 'not run'}"
        parts.append(h("{} {}", label, mark))
    return h("Sources checked at block {}: {}", f"{block:,}" if block else UNAVAILABLE, Html(" · ".join(parts)))


def _position_lines(pos: PositionRead, pool_names: dict[bytes, str | None], ctx: ChainContext) -> list[Html]:
    name = pool_names.get(pos.pool_id)
    lines = [h("<b>{}</b> {} — {}", short_hex(pos.pool_id), untrusted(name, 32) if name else Html(""),
               CLASS_TEXT.get(pos.classification(), pos.classification()))]
    lines.append(h("  Effective stake: {}", _res(pos.effective_stake, fmt_wei, ctx)))
    pend = pos.pending_stake
    if not isinstance(pend, Ok):
        lines.append(h("  Pending stake: {}", _res(pend, fmt_wei, ctx)))
    elif pend.value > 0:
        epoch = pos.pending.value.activation_epoch if isinstance(pos.pending, Ok) else None
        lines.append(h("  Pending stake (not yet effective): {}, activation epoch {}", fmt_wei(pend.value), epoch))
    label = "Unclaimed rewards (owner: commission + self-stake)" if pos.is_owner else "Unclaimed rewards"
    lines.append(h("  {}: {}", label, _res(pos.reward, fmt_wei, ctx)))
    cur = pos.current_epoch.value if isinstance(pos.current_epoch, Ok) else None
    if not isinstance(pos.v5_ids, Ok):
        lines.append(h("  V5 withdrawals: {}", _res(pos.v5_ids, str, ctx)))
    for req in pos.v5_requests:
        if isinstance(req.result, Ok):
            w = req.result.value
            claim = UNAVAILABLE if cur is None else ("claimable" if v5_claimable(w, cur) else f"locked until epoch {w.unlock_epoch}")
            lines.append(h("  V5 request #{}: {}, unlock epoch {} — {}", req.request_id, fmt_wei(w.amount), w.unlock_epoch, claim))
        else:
            lines.append(h("  V5 request #{}: {}", req.request_id, _res(req.result, str, ctx)))
    if not isinstance(pos.legacy, Ok):
        lines.append(h("  Legacy withdrawals: {}", _res(pos.legacy, str, ctx)))
    elif pos.legacy.value:
        for e in pos.legacy.value:
            claim = UNAVAILABLE if cur is None else ("claimable" if legacy_claimable(e, cur) else f"locked until epoch {e.unlock_epoch}")
            lines.append(h("  Legacy request {}: {}, unlock epoch {} — {}", e.index, fmt_wei(e.amount), e.unlock_epoch, claim))
        lines.append(Html("  Note: legacy requests must be claimed before new V5 withdrawals in this pool."))
    return lines


def positions_view(
    address: str,
    label: str | None,
    wallet: WalletRead | Unavailable | None,
    block_time: datetime | None,
    ctx: ChainContext,
    pool_names: dict[bytes, str | None],
    discovery: dict[str, Any] | None,
) -> Html:
    title = h("<b>Positions</b> for <code>{}</code>{}", address, h(" ({})", label) if label else "")
    lines: list[Html] = [title]
    if isinstance(wallet, WalletRead):
        lines.append(as_of(wallet.block, block_time))
        if not ctx.gate_open:
            lines.append(Html("⚠️ Contract upgraded, verification pending."))
    lines.append(Html(""))
    if wallet is None:
        lines.append(Html("No pools are known for this wallet yet."))
    elif isinstance(wallet, Unavailable):
        lines.append(h("Positions could not be read ({}). This does not mean the wallet is empty.", wallet.detail or wallet.kind))
    else:
        shown = [p for p in wallet.positions.values() if p.classification() != "empty"]
        for pos in sorted(shown, key=lambda p: p.pool_id):
            lines.extend(_position_lines(pos, pool_names, ctx))
        if not shown:
            all_ok = bool(discovery) and all(s.get("status") == "ok" for s in discovery["sources"].values())
            lines.append(Html("No positions found in the checked sources." if all_ok else
                              "No positions could be confirmed; some sources were not readable."))
    lines.append(Html(""))
    lines.append(coverage_line(discovery["sources"] if discovery else None,
                               discovery["as_of_block"] if discovery else None,
                               discovery.get("probed") if discovery else None))
    lines.append(Html(ADD_POOL_HINT))
    return join(lines)


def discovery_view(result: DiscoveryResult, block_time: datetime | None, ctx: ChainContext,
                   pool_names: dict[bytes, str | None]) -> Html:
    lines = [h("<b>Wallet discovery</b> for <code>{}</code>", result.address), as_of(result.block, block_time), Html("")]
    if not result.any_ok:
        lines.append(Html("Positions could not be read: no discovery source answered. This does not mean the wallet is empty."))
    elif result.wallet is not None:
        found = [p for p in result.wallet.positions.values() if p.classification() != "empty"]
        for pos in sorted(found, key=lambda p: p.pool_id):
            lines.extend(_position_lines(pos, pool_names, ctx))
        if not found:
            lines.append(Html("No positions found in the checked sources." if result.all_ok else
                              "No positions could be confirmed; some sources were not readable."))
    else:
        lines.append(Html("No positions found in the checked sources." if result.all_ok else
                          "No positions could be confirmed; some sources were not readable."))
    lines.append(Html(""))
    lines.append(coverage_line({k: {"status": v.status} for k, v in result.sources.items()}, result.block, result.probed_pools))
    if result.prompt_manual:
        lines.append(Html("If you stake in a pool that is not listed above, please add it: "
                          "/addpool &lt;wallet&gt; &lt;pool_id&gt;"))
    else:
        lines.append(Html(ADD_POOL_HINT))
    return join(lines)


def status_view(ctx: ChainContext, cursor: dict[str, Any] | None, baseline: dict[str, Any] | None, bot_breaker: str,
                gate_impl: bytes | None, now: datetime | None = None, *, title: str = "Status") -> Html:
    now = now or datetime.now(UTC)
    w = ctx.worker or {}
    d = w.get("details") or {}
    lines = [h("<b>{}</b>", title)]
    lines.append(h("Indexed block: {}", f"{cursor['last_block']:,} · {fmt_time(cursor['block_timestamp'])}" if cursor else UNAVAILABLE))
    lines.append(h("Chain head: {} · finalized: {}", d.get("head") or UNAVAILABLE, d.get("finalized") or UNAVAILABLE))
    lines.append(h("Lag: {}", f"{d['lag_blocks']} blocks" if d.get("lag_blocks") is not None else UNAVAILABLE))
    gate = "open" if ctx.gate_open else f"closed ({ctx.gate_reason or 'not approved'})"
    if ctx.halted:
        gate = "halted (integrity incident)"
    lines.append(h("Upgrade gate: {} · implementation {}", gate, short_hex(gate_impl, 6) if gate_impl else UNAVAILABLE))
    beat = w.get("beat_at")
    lines.append(h("Worker heartbeat: {}", f"{int((now - beat).total_seconds())} s ago" if beat else UNAVAILABLE))
    lines.append(h("RPC: {} (worker breaker {}, bot breaker {})", "unavailable" if ctx.stale else "ok",
                   d.get("breaker", UNAVAILABLE), bot_breaker))
    lines.append(h("Unknown events stored: {}", d.get("unknown_events", UNAVAILABLE)))
    if baseline:
        lines.append(h("Baseline: block {} — nothing before it is indexed.", f"{baseline['block_number']:,}"))
    return join(lines)


def _endpoints_line(endpoints: Any) -> str:
    if not isinstance(endpoints, list) or not endpoints:
        return UNAVAILABLE
    # RPC URLs may contain API keys: show their position in RPC_URLS only.
    return ", ".join(f"#{int(e.get('url', 0)) + 1} {e.get('breaker', UNAVAILABLE)}" for e in endpoints
                     if isinstance(e, dict))


def admin_status_view(ctx: ChainContext, cursor: dict[str, Any] | None, baseline: dict[str, Any] | None,
                      bot_breaker: str, gate_impl: bytes | None, backlog: int, oldest: datetime | None,
                      pending: list[dict[str, Any]] | None = None, decisions: list[dict[str, Any]] | None = None
                      ) -> Html:
    now = datetime.now(UTC)
    worker = ctx.worker.get("details") or {}
    if worker.get("state") == "rpc_unavailable":
        ctx = replace(ctx, stale=True)
    lines = [
        status_view(ctx, cursor, baseline, bot_breaker, gate_impl, now, title="Admin status"),
        h("Worker RPC requests: {} · rate-limited: {}", worker.get("rpc_requests", UNAVAILABLE),
          worker.get("rpc_rate_limited", UNAVAILABLE)),
        h("Worker RPC URLs (by position, breaker): {}", _endpoints_line(worker.get("rpc_endpoints"))),
        h("Outbox backlog: {} (pending, retry, sending)", f"{backlog:,}"),
        h("Oldest outstanding: {}", f"{fmt_time(oldest)} ({ago(oldest, now)})" if oldest else "none"),
    ]
    if pending is None:
        return join(lines)
    if not pending:
        lines.append(Html("Pending implementations: none"))
    for row in pending:
        address = to_checksum_address(row["address"])
        verdict = (row.get("conformance_report") or {}).get("verdict", "not probed")
        first = row.get("first_seen_block")
        lines.append(h("Pending implementation: <code>{}</code> · status {} · probe verdict {} · first seen at block {}",
                       address, row["gate_status"], verdict, f"{first:,}" if first is not None else UNAVAILABLE))
        lines.append(h("Approve: /approve_impl {} · Reject: /reject_impl {}", address, address))
    for d in decisions or []:
        lines.append(h("Recorded, waiting for the worker: {} <code>{}</code> ({})", d["decision"],
                       to_checksum_address(d["address"]), fmt_time(d["created_at"])))
    return join(lines)


def alerts_view(rows: list[dict[str, Any]], start: int, total: int, default_bps: int) -> Html:
    lines = [Html("<b>Alerts</b>"), Html("Alerts apply to validators and wallets you track.")]
    for i, row in enumerate(rows, start + 1):
        kind = row["alert_type"]
        scope = ""
        if row["scope_type"] == "pool":
            scope = f" — validator #{row['ref']}" if row["ref"] is not None else f" — pool {short_hex(row['scope_id'])}"
        elif row["scope_type"] == "wallet":
            address = short_hex(row["scope_id"])
            scope = f" — {row['label']} ({address})" if row["label"] else f" — {address}"
        threshold = ""
        if kind in ("validator_stake", "position_change"):
            if row["abs_wei"] is not None:
                threshold = " · " + fmt_wei(int(row["abs_wei"]), max_frac=18)
            else:
                threshold = f" · {row['bps'] if row['bps'] is not None else default_bps} bps"
        lines.append(h("{}. {}{}: <b>{}</b>{}", i, ALERT_LABELS[kind], scope,
                       "on" if row["enabled"] else "off", threshold))
    lines.append(h("Showing {}–{} of {}.", start + 1, start + len(rows), total))
    return join(lines)
