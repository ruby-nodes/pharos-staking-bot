from __future__ import annotations

from dataclasses import dataclass, field

from eth_utils import to_checksum_address

from .reader import ChainReader
from .results import Ok, Result, Reverted, Unavailable
from .state import WalletRead, read_positions

SOURCES = ("s1", "s2", "s3", "s4", "s5", "s6")
SOURCE_LABELS = {
    "s1": "user validators",
    "s2": "V5 withdrawal pools",
    "s3": "legacy undelegations",
    "s4": "indexed participants",
    "s5": "pool probe",
    "s6": "manual pools",
}
V5_PAGE_SIZE = 100
V5_MAX_PAGES = 20


@dataclass
class SourceOutcome:
    status: str
    pools: set[bytes] = field(default_factory=set)
    detail: str = ""

    @classmethod
    def from_result(cls, result: Result, pools: set[bytes] | None = None) -> SourceOutcome:
        if isinstance(result, Ok):
            return cls("ok", pools or set())
        if isinstance(result, Reverted):
            return cls("reverted", set(), result.reason[:120])
        return cls("unavailable", set(), result.kind)


@dataclass
class DiscoveryResult:
    address: str
    block: int
    sources: dict[str, SourceOutcome]
    candidates: list[bytes]
    wallet: WalletRead | None
    classifications: dict[bytes, str]
    probed_pools: int = 0
    impl_changed: bool = False
    implementation: str | None = None

    @property
    def any_ok(self) -> bool:
        return any(s.status == "ok" for s in self.sources.values())

    @property
    def all_ok(self) -> bool:
        return all(s.status == "ok" for s in self.sources.values())

    @property
    def found(self) -> dict[bytes, str]:
        return {p: c for p, c in self.classifications.items() if c != "empty"}

    @property
    def prompt_manual(self) -> bool:
        found = self.found
        if not found or not self.all_ok:
            return True
        return all(c in ("pending_only", "withdrawal_only") for c in found.values())


def probe_hit(delegator: Result, pending: Result, ids: Result, reward: Result) -> bool:
    if isinstance(delegator, Ok):
        d = delegator.value
        if d.stake or d.principal_stake or d.pending_stake or d.pending_withdraw_stake or d.rewards:
            return True
    if isinstance(pending, Ok) and pending.value.pending_amount:
        return True
    if isinstance(ids, Ok) and ids.value:
        return True
    return isinstance(reward, Ok) and reward.value > 0


async def discover(
    reader: ChainReader,
    address: str,
    block: int,
    expected_impl: str | None,
    registry: list[bytes],
    indexed: SourceOutcome,
    manual: set[bytes],
    owner_pools: set[bytes] | None = None,
) -> DiscoveryResult:
    address = to_checksum_address(address)
    calls = [
        reader.call("getUserValidators", address),
        reader.call("getUserActiveWithdrawalPoolsV5", address, 0, V5_PAGE_SIZE),
        reader.call("getUserPendingUndelegations", address),
    ]
    for pid in registry:
        calls += [
            reader.call("getDelegator", pid, address),
            reader.call("getPendingStakeInfo", pid, address),
            reader.call("getActiveWithdrawalRequestIdsV5", pid, address),
            reader.call("getDelegatorReward", pid, address),
        ]
    batch = await reader.read_many(calls, block, expected_impl)
    block = batch.block
    impl_changed = batch.impl_changed
    implementation = batch.implementation
    s1_res, s2_res, s3_res = batch.results[:3]
    sources: dict[str, SourceOutcome] = {}

    sources["s1"] = SourceOutcome.from_result(s1_res, set(s1_res.value.pool_ids) if isinstance(s1_res, Ok) else None)

    s2_pools: set[bytes] = set()
    s2_final: Result = s2_res
    if isinstance(s2_res, Ok):
        page = s2_res.value
        s2_pools.update(page.pool_ids)
        cursor, pages = 0, 1
        while len(s2_pools) < page.total and page.pool_ids and page.next_cursor > cursor and pages < V5_MAX_PAGES:
            cursor = page.next_cursor
            nb = await reader.read_many([reader.call("getUserActiveWithdrawalPoolsV5", address, cursor, V5_PAGE_SIZE)], block, expected_impl)
            res = nb.results[0]
            if nb.impl_changed:
                impl_changed = True
                implementation = nb.implementation
                s2_final = Unavailable("gate_closed", "implementation changed")
                break
            if not isinstance(res, Ok) or nb.block != block:
                s2_final = res if not isinstance(res, Ok) else Unavailable("header_not_found", "block moved")
                break
            page = res.value
            s2_pools.update(page.pool_ids)
            pages += 1
        if isinstance(s2_final, Ok) and len(s2_pools) < page.total:
            s2_final = Unavailable("decode_error", f"paging stopped at {len(s2_pools)} of {page.total}")
    sources["s2"] = SourceOutcome.from_result(s2_final, s2_pools)
    if isinstance(s2_final, Unavailable) and s2_pools:
        sources["s2"].pools = s2_pools

    if isinstance(s3_res, Ok):
        sources["s3"] = SourceOutcome("ok", {e.pool_id for e in s3_res.value if not e.processed})
    else:
        sources["s3"] = SourceOutcome.from_result(s3_res)

    sources["s4"] = indexed

    probe_pools: set[bytes] = set()
    probe_failures = 0
    rest = batch.results[3:]
    for i, pid in enumerate(registry):
        d, p, ids, r = rest[4 * i : 4 * i + 4]
        if not all(isinstance(x, Ok) for x in (d, p, ids, r)):
            probe_failures += 1
        if probe_hit(d, p, ids, r):
            probe_pools.add(pid)
    if not registry:
        sources["s5"] = SourceOutcome("unavailable", set(), "pool registry empty")
    elif probe_failures:
        first_bad = next(x for x in rest if not isinstance(x, Ok))
        sources["s5"] = SourceOutcome.from_result(first_bad)
        sources["s5"].pools = probe_pools
        sources["s5"].detail = f"{probe_failures} of {len(registry)} pools not read ({sources['s5'].detail})"
    else:
        sources["s5"] = SourceOutcome("ok", probe_pools)

    sources["s6"] = SourceOutcome("ok", set(manual))

    candidates: list[bytes] = []
    for key in SOURCES:
        for pid in sorted(sources[key].pools):
            if pid not in candidates:
                candidates.append(pid)

    wallet: WalletRead | None = None
    classifications: dict[bytes, str] = {}
    if candidates and not impl_changed:
        wallet = await read_positions(reader, address, candidates, block, expected_impl or batch.implementation, owner_pools)
        if wallet.impl_changed:
            impl_changed = True
            implementation = wallet.implementation
            wallet = None
            classifications = {pid: "unavailable" for pid in candidates}
        else:
            for pid, pos in wallet.positions.items():
                classifications[pid] = pos.classification()
    elif candidates:
        classifications = {pid: "unavailable" for pid in candidates}
    return DiscoveryResult(address, block, sources, candidates, wallet, classifications,
                           probed_pools=len(registry), impl_changed=impl_changed, implementation=implementation)
