from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from eth_utils import to_checksum_address

from .manifest import NON_CRITICAL_EVENTS, Manifest
from .reader import ChainReader
from .results import Ok, Result, Reverted, Unavailable
from .state import EPOCH_DURATION_KEY

SMOKE_POOLS = 3


@dataclass
class ConformanceReport:
    implementation: str
    block: int
    abi_sha256: str
    missing_selectors: list[str] = field(default_factory=list)
    missing_topics: list[str] = field(default_factory=list)
    noncritical_missing: list[str] = field(default_factory=list)
    smoke: dict[str, str] = field(default_factory=dict)
    shape_errors: list[str] = field(default_factory=list)
    inconclusive_reasons: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.missing_selectors or self.missing_topics or self.shape_errors:
            return "rejected"
        if self.inconclusive_reasons:
            return "inconclusive"
        if any(v != "ok" and not v.startswith("reverted while paused") for v in self.smoke.values()):
            return "rejected"
        return "structurally_ok"

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["verdict"] = self.verdict
        return out


def bytecode_probe(code: bytes, manifest: Manifest) -> tuple[list[str], list[str], list[str]]:
    missing_sel = sorted(k for k, sel in manifest.staking_selectors().items() if sel not in code)
    missing_topics: list[str] = []
    noncritical: list[str] = []
    for name, topic in manifest.event_topics().items():
        if topic not in code:
            (noncritical if name in NON_CRITICAL_EVENTS else missing_topics).append(name)
    return missing_sel, sorted(missing_topics), sorted(noncritical)


def _record(report: ConformanceReport, name: str, res: Result, paused: bool) -> bool:
    if isinstance(res, Ok):
        report.smoke[name] = "ok"
        return True
    if isinstance(res, Reverted):
        report.smoke[name] = ("reverted while paused: " if paused else "reverted: ") + res.reason[:120]
        return False
    if res.kind == "decode_error":
        report.smoke[name] = f"decode_error: {res.detail[:160]}"
        report.shape_errors.append(f"{name}: decode error")
        return False
    report.smoke[name] = f"unavailable: {res.kind}"
    report.inconclusive_reasons.append(f"{name}: {res.kind}")
    return False


async def smoke_decodes(reader: ChainReader, report: ConformanceReport, block: int) -> None:
    impl = report.implementation
    g = await reader.read_many(
        [
            reader.call("currentEpoch"),
            reader.call("getBlockchainInfo"),
            reader.call("paused"),
            reader.call("totalStake"),
            reader.call("COMMISSION_SCALE"),
            reader.call("cfg"),
            reader.call("getAllValidators"),
        ],
        block,
        impl,
    )
    if g.impl_changed:
        report.inconclusive_reasons.append("implementation changed during probe")
        return
    block = g.block
    report.block = block
    names = ("currentEpoch", "getBlockchainInfo", "paused", "totalStake", "COMMISSION_SCALE", "cfg", "getAllValidators")
    res = dict(zip(names, g.results))
    paused = bool(res["paused"].value) if isinstance(res["paused"], Ok) else False
    for n in names:
        _record(report, n, res[n], paused)
    if isinstance(res["currentEpoch"], Ok) and isinstance(res["getBlockchainInfo"], Ok):
        info = res["getBlockchainInfo"].value
        if info.current_epoch != res["currentEpoch"].value:
            report.shape_errors.append("getBlockchainInfo.currentEpoch != currentEpoch()")
        if abs(info.current_block - block) > 1:
            report.shape_errors.append(f"getBlockchainInfo.currentBlock {info.current_block} far from block {block}")
    if isinstance(res["cfg"], Ok):
        reader.chain_config_address = to_checksum_address(res["cfg"].value)
        c = await reader.read_many([reader.call("getConfig", EPOCH_DURATION_KEY)], block, impl)
        if _record(report, "getConfig", c.results[0], paused) and c.results[0].value <= 0:
            report.shape_errors.append("chain.epoch_duration is not positive")
    pools: tuple[bytes, ...] = res["getAllValidators"].value if isinstance(res["getAllValidators"], Ok) else ()
    if isinstance(res["getAllValidators"], Ok) and not pools:
        report.shape_errors.append("getAllValidators returned no pools")
    scale = res["COMMISSION_SCALE"].value if isinstance(res["COMMISSION_SCALE"], Ok) else None
    sample = list(pools[:SMOKE_POOLS])
    pool_fns = (
        "getValidator", "isValidatorPendingExit", "isValidatorActive", "isValidatorPendingAdd",
        "isValidatorBootstrapping", "isValidatorPendingUpdate", "getCommissionRate", "pendingCommissionRates",
        "delegationEnabledMapping", "delegatorCounts", "getPoolDelegators",
    )
    pb = await reader.read_many([reader.call(fn, pid) for pid in sample for fn in pool_fns], block, impl)
    holders: list[tuple[bytes, str]] = []
    for i, pid in enumerate(sample):
        r = dict(zip(pool_fns, pb.results[i * len(pool_fns) : (i + 1) * len(pool_fns)]))
        for fn, v in r.items():
            _record(report, fn, v, paused)
        v = r["getValidator"]
        if isinstance(v, Ok):
            if v.value.pool_id != pid:
                report.shape_errors.append(f"getValidator(0x{pid.hex()[:8]}).poolId mismatch")
            holders.append((pid, v.value.owner))
        cr = r["getCommissionRate"]
        if isinstance(cr, Ok) and scale is not None and cr.value > scale:
            report.shape_errors.append("commission rate above COMMISSION_SCALE")
        dl = r["getPoolDelegators"]
        if isinstance(dl, Ok) and dl.value:
            holders.append((pid, dl.value[0]))
    if not holders:
        return
    pos_calls = []
    for pid, who in holders:
        pos_calls += [
            reader.call("getDelegator", pid, who),
            reader.call("getPendingStakeInfo", pid, who),
            reader.call("getDelegatorReward", pid, who),
            reader.call("getActiveWithdrawalRequestIdsV5", pid, who),
            reader.call("getWithdrawalRequestV5", pid, who, 0),
            reader.call("getUserPendingUndelegations", who),
            reader.call("getUserValidators", who),
            reader.call("getUserActiveWithdrawalPoolsV5", who, 0, 100),
        ]
    ps = await reader.read_many(pos_calls, block, impl)
    fns = ("getDelegator", "getPendingStakeInfo", "getDelegatorReward", "getActiveWithdrawalRequestIdsV5",
           "getWithdrawalRequestV5", "getUserPendingUndelegations", "getUserValidators", "getUserActiveWithdrawalPoolsV5")
    for i in range(len(holders)):
        for fn, v in zip(fns, ps.results[i * len(fns) : (i + 1) * len(fns)]):
            _record(report, fn, v, paused)


async def probe_implementation(reader: ChainReader, implementation: str, block: int) -> ConformanceReport:
    impl = to_checksum_address(implementation)
    report = ConformanceReport(implementation=impl, block=block, abi_sha256=reader.bundle.sha256)
    code = await reader.get_code(impl, block)
    if not isinstance(code, Ok):
        report.inconclusive_reasons.append(f"eth_getCode: {code.kind if isinstance(code, Unavailable) else 'reverted'}")
        return report
    if not code.value:
        report.shape_errors.append("implementation has no bytecode")
        return report
    report.missing_selectors, report.missing_topics, report.noncritical_missing = bytecode_probe(code.value, reader.manifest)
    await smoke_decodes(reader, report, block)
    return report
