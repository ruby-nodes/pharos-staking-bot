from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from eth_account import Account
from eth_utils import keccak
from web3.exceptions import TransactionNotFound

from scripts import atlantic_runner as r

ACCOUNT = Account.from_key(bytes.fromhex("01" * 32))
POOL = bytes.fromhex("22" * 32)
PLAN = r.make_plan(ACCOUNT.address, "0x" + POOL.hex(), 123)


def signed(stage: int, nonce: int = 0, *, chain_id: int = r.CHAIN_ID, value: int | None = None):
    return ACCOUNT.sign_transaction({
        "chainId": chain_id, "nonce": nonce, "to": r.PROXY,
        "value": (r.DEPOSIT if stage < 2 else 0) if value is None else value,
        "gas": 100_000, "gasPrice": 10_000_000_000, "data": r.calldata(stage, POOL),
    })


def reserve(journal: r.Journal, stage: int, nonce: int = 0, **kwargs):
    tx = signed(stage, nonce, **kwargs)
    journal.reserve(stage, nonce, bytes(tx.raw_transaction), bytes(tx.hash), 10**15, 17)
    return tx


def test_plan_binds_all_identities_and_fixed_budget():
    assert r.fingerprint(PLAN) != r.fingerprint(r.make_plan(ACCOUNT.address, "0x" + POOL.hex(), 124))
    assert r.fingerprint(PLAN) != r.fingerprint(r.make_plan(ACCOUNT.address, "0x" + "33" * 32, 123))
    assert PLAN["delegations_wei"] == [str(r.PROS), str(r.PROS)]
    assert PLAN["withdrawal_stake_wei"] == str(r.PROS // 2)
    assert PLAN["total_gas_cap_wei"] == str(r.PROS // 10) and PLAN["claim"] is False


def test_journal_persists_transaction_and_excludes_concurrent_runner(tmp_path: Path):
    base = tmp_path / "state"
    first = r.Journal(base, PLAN)
    tx = reserve(first, 0)
    r.validate_actions(first.actions(), PLAN)
    with pytest.raises(r.RunnerError, match="another runner"):
        r.Journal(base, PLAN)
    first.close()
    second = r.Journal(base, PLAN)
    assert bytes(second.actions()[0]["tx_hash"]) == bytes(tx.hash)
    assert bytes(second.actions()[0]["raw"]) == bytes(tx.raw_transaction)
    second.close()


def test_journal_rejects_lost_or_changed_plan(tmp_path: Path):
    base = tmp_path / "state"
    journal = r.Journal(base, PLAN)
    directory = journal.directory
    journal.close()
    other_plan = r.make_plan(ACCOUNT.address, "0x" + POOL.hex(), 124)
    with pytest.raises(r.RunnerError, match="bound to another run"):
        r.Journal(base, other_plan)
    (directory / "journal.sqlite3").unlink()
    with pytest.raises(r.RunnerError, match="missing or incomplete"):
        r.Journal(base, PLAN)


@pytest.mark.parametrize("kwargs", [
    {"chain_id": 1672},
    {"value": 2 * r.PROS},
])
def test_journal_rejects_wrong_chain_and_excess_value(tmp_path: Path, kwargs):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        reserve(journal, 0, **kwargs)
        with pytest.raises(r.RunnerError, match="does not match"):
            r.validate_actions(journal.actions(), PLAN)
    finally:
        journal.close()


def test_journal_rejects_gaps_and_excess_liability(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        tx = signed(1)
        journal.reserve(1, 0, bytes(tx.raw_transaction), bytes(tx.hash), 10**15, 0)
        with pytest.raises(r.RunnerError, match="sequence"):
            r.validate_actions(journal.actions(), PLAN)
    finally:
        journal.close()
    journal = r.Journal(tmp_path / "other", PLAN)
    try:
        tx = ACCOUNT.sign_transaction({
            "chainId": r.CHAIN_ID, "nonce": 0, "to": r.PROXY, "value": r.DEPOSIT,
            "gas": 100_000, "gasPrice": 1_000_000_000_001, "data": r.calldata(0, POOL),
        })
        journal.reserve(0, 0, bytes(tx.raw_transaction), bytes(tx.hash), 100_000 * 1_000_000_000_001, 0)
        with pytest.raises(r.RunnerError, match="gas budget"):
            r.validate_actions(journal.actions(), PLAN)
    finally:
        journal.close()


def test_journal_rejects_invalid_signature(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        raw = r.rlp.encode([b"", b"\x01", b"\x01", bytes.fromhex(r.PROXY[2:]),
                            b"", b"", (2 * r.CHAIN_ID + 35).to_bytes(3, "big"), b"", b""])
        journal.reserve(0, 0, raw, keccak(raw), 1, 0)
        with pytest.raises(r.RunnerError, match="invalid signed transaction"):
            r.validate_actions(journal.actions(), PLAN)
    finally:
        journal.close()


class Event:
    def __init__(self, args):
        self.args = args

    def process_receipt(self, receipt, errors=None):
        return [{"address": r.PROXY, "args": self.args}]


class FakeEth:
    def __init__(self):
        self.sent = []
        self.receipt = None
        self.latest_nonce = 0
        self.head = 4000
        self.block_hash = b"\x55" * 32

    def get_transaction_receipt(self, tx_hash):
        if self.receipt is None:
            raise TransactionNotFound("not found")
        return self.receipt

    def get_transaction_count(self, wallet, tag):
        return self.latest_nonce

    def send_raw_transaction(self, raw):
        self.sent.append(bytes(raw))
        return keccak(raw)

    def get_block(self, block):
        return {"number": self.head, "hash": self.block_hash}


def test_ambiguous_submission_rebroadcasts_only_identical_bytes(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        tx = reserve(journal, 0)
        eth = FakeEth()
        w3 = SimpleNamespace(eth=eth)
        assert not r.confirm_action(w3, None, PLAN, journal, journal.actions()[0])
        journal.close()
        journal = r.Journal(tmp_path / "state", PLAN)
        assert not r.confirm_action(w3, None, PLAN, journal, journal.actions()[0])
        assert eth.sent == [bytes(tx.raw_transaction), bytes(tx.raw_transaction)]
        eth.latest_nonce = 1
        with pytest.raises(r.RunnerError, match="nonce consumed"):
            r.confirm_action(w3, None, PLAN, journal, journal.actions()[0])
        assert len(eth.sent) == 2
    finally:
        journal.close()


def test_confirm_requires_success_canonical_event_and_confirmations(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        tx = reserve(journal, 0)
        eth = FakeEth()
        eth.receipt = {"transactionHash": bytes(tx.hash), "status": 1, "blockNumber": 3980,
                       "blockHash": eth.block_hash}
        event = {"delegator": ACCOUNT.address, "poolId": POOL, "amount": r.DEPOSIT, "effectiveEpoch": 12}
        contract = SimpleNamespace(events=SimpleNamespace(StakeDelegated=lambda: Event(event)))
        w3 = SimpleNamespace(eth=eth)
        assert not r.confirm_action(w3, contract, PLAN, journal, journal.actions()[0])
        eth.head = 4020
        eth.receipt["blockHash"] = b"\x77" * 32
        with pytest.raises(r.RunnerError, match="not canonical"):
            r.confirm_action(w3, contract, PLAN, journal, journal.actions()[0])
        eth.receipt["blockHash"] = eth.block_hash
        event["amount"] = r.DEPOSIT - 1
        with pytest.raises(r.RunnerError, match="different amount"):
            r.confirm_action(w3, contract, PLAN, journal, journal.actions()[0])
        event["amount"] = r.DEPOSIT
        assert r.confirm_action(w3, contract, PLAN, journal, journal.actions()[0])
        assert json.loads(journal.actions()[0]["event"])["effective_epoch"] == 12
        eth.block_hash = b"\x66" * 32
        with pytest.raises(r.RunnerError, match="block changed"):
            r.confirmed_canonical(w3, journal.actions()[0])
    finally:
        journal.close()


def test_reverted_receipt_is_not_retried(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        tx = reserve(journal, 0)
        eth = FakeEth()
        eth.receipt = {"transactionHash": bytes(tx.hash), "status": 0}
        with pytest.raises(r.RunnerError, match="failed"):
            r.confirm_action(SimpleNamespace(eth=eth), None, PLAN, journal, journal.actions()[0])
        assert eth.sent == []
    finally:
        journal.close()


def test_receipt_rejects_lookalike_event_from_another_contract(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        tx = reserve(journal, 0)
        eth = FakeEth()
        eth.receipt = {"transactionHash": bytes(tx.hash), "status": 1, "blockNumber": 3000,
                       "blockHash": eth.block_hash}
        event = {"delegator": ACCOUNT.address, "poolId": POOL, "amount": r.DEPOSIT, "effectiveEpoch": 12}
        fake_event = SimpleNamespace(process_receipt=lambda *args, **kwargs: [
            {"address": "0x" + "44" * 20, "args": event},
        ])
        contract = SimpleNamespace(events=SimpleNamespace(StakeDelegated=lambda: fake_event))
        with pytest.raises(r.RunnerError, match="exactly one expected"):
            r.confirm_action(SimpleNamespace(eth=eth), contract, PLAN, journal, journal.actions()[0])
    finally:
        journal.close()


def test_claimability_request_zero_is_valid(tmp_path: Path):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        for stage in range(3):
            tx = reserve(journal, stage, stage)
            if stage < 2:
                journal.confirm(stage, 3000 + stage, b"\x55" * 32, {"effective_epoch": 10})
        eth = FakeEth()
        eth.receipt = {"transactionHash": bytes(tx.hash), "status": 1, "blockNumber": 3002,
                       "blockHash": eth.block_hash}
        event = {"user": ACCOUNT.address, "poolId": POOL, "stakeAmount": r.PARTIAL,
                 "requestId": 0, "unlockEpoch": 20, "amount": r.PARTIAL + 5}
        contract = SimpleNamespace(events=SimpleNamespace(WithdrawalQueuedV5=lambda: Event(event)))
        assert r.confirm_action(SimpleNamespace(eth=eth), contract, PLAN, journal, journal.actions()[-1])
        assert json.loads(journal.actions()[-1]["event"]) == {
            "request_id": 0, "unlock_epoch": 20, "amount": r.PARTIAL + 5,
        }
    finally:
        journal.close()


class Call:
    def __init__(self, value):
        self.value = value

    def call(self, *args):
        return self.value


def test_chain_preflight_rejects_wrong_chain_and_existing_stake():
    validator = [""] * 14
    validator[7], validator[8], validator[9] = POOL, 0, "0x" + "44" * 20
    values = {
        "getImplAddress": r.IMPLEMENTATION, "paused": False, "getValidator": validator,
        "isValidatorPendingExit": False, "isValidatorActive": True,
        "isValidatorPendingAdd": False, "delegationEnabledMapping": True,
        "getDelegationApprover": r.ZERO, "cfg": "0x" + "55" * 20,
        "getDelegator": [0] * 9, "getPendingStakeInfo": [0, 0, False],
        "getActiveWithdrawalRequestIdsV5": [], "getUserPendingUndelegations": [],
    }

    class Functions:
        def __getattr__(self, name):
            return lambda *args: Call(values[name])

    class Config:
        functions = SimpleNamespace(getConfig=lambda key: Call(
            str(r.PROS if key == "staking.min_delegator_stake" else 100 * r.PROS)
        ))

    code = r.keccak(text="delegate(bytes32)")[:4] + r.keccak(text="undelegatePartial(bytes32,uint256)")[:4]
    eth = SimpleNamespace(chain_id=r.CHAIN_ID, get_code=lambda addr: code if addr == r.IMPLEMENTATION else b"",
                          get_balance=lambda addr: 3 * r.PROS, contract=lambda **kwargs: Config())
    contract = SimpleNamespace(functions=Functions())
    r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 0, pristine=True)
    eth.chain_id = 1672
    with pytest.raises(r.RunnerError, match="wrong chain"):
        r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 0, pristine=True)
    eth.chain_id = r.CHAIN_ID
    validator[8] = 99 * r.PROS
    with pytest.raises(r.RunnerError, match="capacity"):
        r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 0, pristine=True)
    r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 1, pristine=False)
    validator[8] = 0
    values["getDelegator"][1] = r.PROS
    with pytest.raises(r.RunnerError, match="already has"):
        r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 0, pristine=True)
    values["getDelegator"][1] = 0
    values["getDelegationApprover"] = "0x" + "77" * 20
    with pytest.raises(r.RunnerError, match="approver"):
        r.chain_gates(SimpleNamespace(eth=eth), contract, PLAN, 0, pristine=True)


def test_new_wallet_is_encrypted_and_never_overwritten(tmp_path: Path, monkeypatch):
    path = tmp_path / "private" / "wallet.json"
    monkeypatch.setattr(r.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(r.getpass, "getpass", lambda prompt: "test-password")
    address = r.create_wallet(path)
    data = json.loads(path.read_text())
    assert Account.from_key(Account.decrypt(data, "test-password")).address == address
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        r.create_wallet(path)
    assert path.read_bytes() == original


def test_checker_rejects_success_without_required_checks(monkeypatch):
    output = json.dumps({"checks": [{"check": "change_marker", "passed": True, "detail": "latest state_change ID: 0"}]})
    monkeypatch.setattr(r.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=output))
    with pytest.raises(r.RunnerError, match="invalid output"):
        r.checker(PLAN)


def test_failed_simulation_does_not_reserve_transaction(tmp_path: Path, monkeypatch):
    journal = r.Journal(tmp_path / "state", PLAN)
    try:
        def revert(values):
            raise ValueError("simulation reverted")

        contract = SimpleNamespace(functions=SimpleNamespace(
            delegate=lambda pool: SimpleNamespace(call=revert),
        ))
        eth = SimpleNamespace(get_transaction_count=lambda wallet, tag: 0)
        monkeypatch.setattr(r, "chain_gates", lambda *args, **kwargs: None)
        with pytest.raises(ValueError, match="simulation reverted"):
            r.sign_action(SimpleNamespace(eth=eth), contract, ACCOUNT, PLAN, journal, 0, {})
        assert journal.actions() == []
    finally:
        journal.close()


@pytest.mark.parametrize("alert_delivered", [False, True])
def test_waits_for_bot_evidence_and_effective_stake(tmp_path: Path, monkeypatch, alert_delivered):
    base = tmp_path / ".local" / "state" / "pharos-atlantic-runner"
    journal = r.Journal(base, PLAN)
    reserve(journal, 0)
    journal.confirm(0, 3000, b"\x55" * 32, {"effective_epoch": 10})
    journal.close()
    initial = {"ok": True, "checks": [{"check": "change_marker", "passed": True, "detail": "latest state_change ID: 0"}]}
    pending = {"ok": False, "checks": [{"check": "transaction_alert", "passed": False, "detail": "not sent"}]}
    eth = FakeEth()
    eth.contract = lambda **kwargs: object()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(r, "Web3", lambda provider: SimpleNamespace(eth=eth))
    monkeypatch.setattr(r, "RateLimitedProvider", lambda: None)
    monkeypatch.setattr(r, "keystore_account", lambda path, wallet: ACCOUNT)
    monkeypatch.setattr(r, "checker", lambda plan, action=None, **kw: initial if action is None or alert_delivered else pending)
    monkeypatch.setattr(r, "chain_gates", lambda *args, **kwargs: None)
    monkeypatch.setattr(r, "activated", lambda *args: False)
    assert r.execute(PLAN, tmp_path / "unused", 0) == 3
    journal = r.Journal(base, PLAN)
    try:
        assert len(journal.actions()) == 1
        assert eth.sent == []
    finally:
        journal.close()


@pytest.mark.parametrize("interrupt_after_broadcast", [False, True])
def test_full_simulated_lifecycle_and_restart_are_idempotent(tmp_path: Path, monkeypatch, interrupt_after_broadcast):
    class ActionCall:
        def __init__(self, stage):
            self.stage = stage

        def call(self, values):
            return None

        def estimate_gas(self, values):
            return 100_000

        def build_transaction(self, values):
            return {**values, "to": r.PROXY, "data": r.calldata(self.stage, POOL)}

    class Functions:
        def delegate(self, pool):
            return ActionCall(0)

        def undelegatePartial(self, pool, amount):
            return ActionCall(2)

        def getWithdrawalRequestV5(self, pool, wallet, request_id):
            return Call((r.PARTIAL + 5, r.PARTIAL, 5, 20, True))

        def currentEpoch(self):
            return Call(20)

    stake = {"delegator": ACCOUNT.address, "poolId": POOL, "amount": r.DEPOSIT, "effectiveEpoch": 12}
    withdrawal = {"user": ACCOUNT.address, "poolId": POOL, "stakeAmount": r.PARTIAL,
                  "requestId": 0, "unlockEpoch": 20, "amount": r.PARTIAL + 5}
    contract = SimpleNamespace(functions=Functions(), events=SimpleNamespace(
        StakeDelegated=lambda: Event(stake), WithdrawalQueuedV5=lambda: Event(withdrawal),
    ))

    class Eth(FakeEth):
        gas_price = 10_000_000_000

        def __init__(self):
            super().__init__()
            self.receipts = {}
            self.interrupt = interrupt_after_broadcast

        def contract(self, **kwargs):
            return contract

        def get_balance(self, wallet):
            return 10 * r.PROS

        def get_transaction_receipt(self, tx_hash):
            if tx_hash not in self.receipts:
                raise TransactionNotFound("not found")
            return self.receipts[tx_hash]

        def send_raw_transaction(self, raw):
            tx_hash = super().send_raw_transaction(raw)
            self.latest_nonce += 1
            self.receipts[tx_hash] = {"transactionHash": tx_hash, "status": 1,
                                      "blockNumber": 3000 + self.latest_nonce, "blockHash": self.block_hash}
            if self.interrupt:
                self.interrupt = False
                raise r.RequestException("simulated lost response")
            return tx_hash

    eth = Eth()
    report = {"ok": True, "checks": [{"check": "change_marker", "passed": True,
                                       "detail": "latest state_change ID: 0"}]}
    calls = []

    def checker(plan, action=None, *, claimable=False):
        calls.append((action is not None, claimable))
        return report

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(r, "Web3", lambda provider: SimpleNamespace(eth=eth))
    monkeypatch.setattr(r, "RateLimitedProvider", lambda: None)
    monkeypatch.setattr(r, "keystore_account", lambda path, wallet: ACCOUNT)
    monkeypatch.setattr(r, "checker", checker)
    monkeypatch.setattr(r, "chain_gates", lambda *args, **kwargs: None)
    monkeypatch.setattr(r, "activated", lambda *args: True)
    monkeypatch.setattr(r.time, "sleep", lambda _: None)
    if interrupt_after_broadcast:
        with pytest.raises(r.RequestException):
            r.execute(PLAN, tmp_path / "unused", 60)
        assert len(eth.sent) == 1
    assert r.execute(PLAN, tmp_path / "unused", 60) == 0
    assert len(eth.sent) == 3 and calls[-1] == (True, True)
    assert r.execute(PLAN, tmp_path / "unused", 60) == 0
    assert len(eth.sent) == 3
