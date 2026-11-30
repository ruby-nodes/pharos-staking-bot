"""Decoders, probes and derivations against recorded Pharos mainnet fixtures."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from eth_utils import to_checksum_address

from fakechain import BUNDLE, MANIFEST, NEW_IMPL, OLD_IMPL
from pharos_chain.abi import StrictDecodeError
from pharos_chain.conformance import bytecode_probe
from pharos_chain.events import decode_log
from pharos_chain.manifest import NON_CRITICAL_EVENTS, ValidatorInfo
from pharos_chain.results import Ok
from pharos_chain.state import PositionRead, V5Request, v5_claimable

FIX = Path(__file__).resolve().parents[1] / "fixtures"


def load(name: str) -> dict:
    p = FIX / name
    if p.suffix == ".gz":
        return json.loads(gzip.decompress(p.read_bytes()))
    return json.loads(p.read_text())


def decode_call(rec: dict):  # noqa: ANN201
    return MANIFEST.fn(rec["key"]).decode(bytes.fromhex(rec["result"][2:]))


def test_abi_pinned_and_manifest_complete() -> None:
    assert BUNDLE.sha256 == "ebda028504f88e623fee4a974edc1fb92a57a3e6c68bfc6d7bc7dcdee9f10360"
    assert len(BUNDLE.functions) == 125 and len(BUNDLE.events_by_name) == 37
    assert set(MANIFEST.events) >= {"EpochChange", "Upgraded", "WithdrawalQueuedV5"}


def test_abi_hash_mismatch_rejected(tmp_path: Path) -> None:
    from pharos_chain.abi import AbiHashMismatch, load_abi

    p = tmp_path / "abi.json"
    p.write_text((FIX.parents[1] / "pharos_staking.json").read_text() + " ")
    with pytest.raises(AbiHashMismatch):
        load_abi(p, BUNDLE.sha256)


@pytest.mark.parametrize("impl", [OLD_IMPL, NEW_IMPL])
def test_bytecode_probe_on_both_implementations(impl: str) -> None:
    fx = load("implementations.json.gz")
    codes = {to_checksum_address(k): v for k, v in fx["code"].items()}
    code = bytes.fromhex(codes[to_checksum_address(impl)][2:])
    missing_sel, missing_topics, noncritical = bytecode_probe(code, MANIFEST)
    assert missing_sel == []
    assert missing_topics == []
    assert set(noncritical) == NON_CRITICAL_EVENTS


def test_all_team_abi_selectors_present_in_both_bytecodes() -> None:
    fx = load("implementations.json.gz")
    for code_hex in fx["code"].values():
        code = bytes.fromhex(code_hex[2:])
        missing = [f.signature for f in BUNDLE.functions.values() if f.selector not in code]
        assert missing == []


def test_upgraded_window_fixture() -> None:
    fx = load("upgrade_window.json")
    assert fx["impl_before"] == OLD_IMPL
    assert to_checksum_address(fx["impl_after"]) == NEW_IMPL
    events = [decode_log(BUNDLE, raw) for raw in fx["logs"]]
    upgraded = [e for e in events if e.name == "Upgraded"]
    assert len(upgraded) == 1
    assert upgraded[0].block_number == 24_449_559
    assert to_checksum_address(upgraded[0].args["implementation"]) == NEW_IMPL
    assert all(e.name != "unknown" for e in events)


@pytest.mark.parametrize("epoch", [2118, 2119])
def test_epoch_change_fixture(epoch: int) -> None:
    fx = load("epoch_changes.json")[str(epoch)]
    events = [decode_log(BUNDLE, raw) for raw in fx["logs"]]
    ec = [e for e in events if e.name == "EpochChange"]
    assert len(ec) == 1
    a = ec[0].args
    assert a["epochNumber"] == epoch
    assert a["blockNumber"] == fx["block"] == ec[0].block_number
    assert a["timestamp"] == int(fx["timestamp"], 16)  # seconds, not milliseconds
    assert decode_call(fx["current_epoch_before"]) == epoch - 1
    assert decode_call(fx["current_epoch_at"]) == epoch
    rewards = [e for e in events if e.name == "ValidatorReward"]
    assert 40 <= len(rewards) <= 60
    for r in rewards:
        assert r.args["epochNumber"] == epoch - 1  # rewards for the epoch that just closed
        assert r.args["totalReward"] == r.args["baseReward"] + r.args["feeReward"]
    assert len(a["activeValidators"]) > 0


def test_pool_reads_fixture_decode_strictly() -> None:
    fx = load("pool_reads.json")
    pool = bytes.fromhex(fx["pool"][2:])
    out = {rec["key"]: decode_call(rec) for rec in fx["calls"]}
    v: ValidatorInfo = out["getValidator"]
    assert v.pool_id == pool and not v.is_empty
    assert out["getBlockchainInfo"].current_epoch == out["currentEpoch"]
    assert out["COMMISSION_SCALE"] == 10_000
    assert out["getConfig"] == 14_400_000
    assert out["delegatorCounts"] >= 0 and isinstance(out["getPoolDelegators"], tuple)
    assert to_checksum_address(out["getImplAddress"]) == NEW_IMPL
    for rec in fx["calls"]:
        raw = bytes.fromhex(rec["result"][2:])
        fn = MANIFEST.fn(rec["key"])
        with pytest.raises(StrictDecodeError):
            fn.decode(raw + b"\x00" * 32)
        with pytest.raises(StrictDecodeError):
            fn.decode(raw[:-1])


def test_v5_only_wallet_with_request_id_zero() -> None:
    fx = load("v5_only_wallet.json")
    pool = bytes.fromhex(fx["pool"][2:])
    out: dict = {}
    reqs: dict[int, object] = {}
    for rec in fx["calls"]:
        val = decode_call(rec)
        if rec["key"] == "getWithdrawalRequestV5":
            reqs[int(rec["args"][2])] = val
        else:
            out[rec["key"]] = val
    assert pool not in out["getUserValidators"].pool_ids  # S1 misses it
    assert pool in out["getUserActiveWithdrawalPoolsV5"].pool_ids  # S2 finds it
    assert 0 in out["getActiveWithdrawalRequestIdsV5"]
    req0 = reqs[0]
    assert req0.exists and req0.amount == req0.principal_amount + req0.reward_amount
    block = fx["block"]
    pos = PositionRead(
        pool, fx["address"], block,
        Ok(out["getDelegator"], block), Ok(out["getPendingStakeInfo"], block), Ok(out["getDelegatorReward"], block),
        Ok(out["getActiveWithdrawalRequestIdsV5"], block),
        [V5Request(i, Ok(r, block)) for i, r in reqs.items()],
        legacy=Ok(tuple(e for e in out["getUserPendingUndelegations"] if e.pool_id == pool and not e.processed), block),
        current_epoch=Ok(out["currentEpoch"], block),
    )
    assert pos.effective_stake.value == 0
    assert pos.classification() == "withdrawal_only"
    assert v5_claimable(req0, out["currentEpoch"]) == (out["currentEpoch"] >= req0.unlock_epoch)
