"""Opt-in Atlantic staking test. This tool is separate from the read-only bot."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import rlp
from eth_abi import encode
from eth_account import Account
from eth_keys.exceptions import BadSignature
from eth_utils import keccak, to_checksum_address
from eth_utils.exceptions import ValidationError
from requests import RequestException
from web3 import HTTPProvider, Web3
from web3.exceptions import TransactionNotFound, Web3Exception, Web3RPCError
from web3.logs import DISCARD

ROOT = Path(__file__).resolve().parents[1]
RPC = "https://atlantic.dplabs-internal.com"
CHAIN_ID = 688689
PROXY = "0x4100000000000000000000000000000000000000"
IMPLEMENTATION = "0xc23417b7De6552e047A55216eC3bBB9Af5430eEE"
ABI_HASH = "ebda028504f88e623fee4a974edc1fb92a57a3e6c68bfc6d7bc7dcdee9f10360"
ZERO = "0x0000000000000000000000000000000000000000"
PROS = 10**18
DEPOSIT = PROS
PARTIAL = PROS // 2
FEE_BUDGET = PROS // 10
CONFIRMATIONS = 30
POLL_SECONDS = 20
CONFIG_ABI = [{
    "type": "function", "name": "getConfig", "stateMutability": "view",
    "inputs": [{"name": "key", "type": "string"}], "outputs": [{"name": "", "type": "string"}],
}]


class RunnerError(Exception):
    pass


class RateLimitedProvider(HTTPProvider):
    def __init__(self) -> None:
        super().__init__(RPC, request_kwargs={"timeout": 20}, exception_retry_configuration=None)
        self.next_request = 0.0

    def make_request(self, method: Any, params: Any) -> Any:
        delay = self.next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_request = time.monotonic() + 4
        return super().make_request(method, params)


def parse_hex(value: str, size: int) -> bytes:
    if not value.startswith("0x") or len(value) != 2 + size * 2:
        raise RunnerError(f"expected a nonzero 0x-prefixed {size}-byte hex value")
    try:
        result = bytes.fromhex(value[2:])
    except ValueError:
        raise RunnerError(f"expected a nonzero 0x-prefixed {size}-byte hex value") from None
    if len(result) != size or not any(result):
        raise RunnerError(f"expected a nonzero 0x-prefixed {size}-byte hex value")
    return result


def load_abi() -> list[dict[str, Any]]:
    raw = (ROOT / "pharos_staking.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != ABI_HASH:
        raise RunnerError("staking ABI hash mismatch")
    abi = json.loads(raw)
    if not isinstance(abi, list):
        raise RunnerError("staking ABI is not a list")
    return abi


def make_plan(wallet: str, pool: str, user_id: int) -> dict[str, Any]:
    address = to_checksum_address(parse_hex(wallet, 20))
    pool_id = "0x" + parse_hex(pool, 32).hex()
    if not 0 < user_id < 2**63:
        raise RunnerError("Telegram user ID must be a positive signed 64-bit integer")
    load_abi()
    return {
        "version": 1, "chain_id": CHAIN_ID, "proxy": PROXY, "implementation": IMPLEMENTATION,
        "abi_sha256": ABI_HASH, "wallet": address, "pool": pool_id, "user_id": user_id,
        "deployment": "pharos-atlantic", "delegations_wei": [str(DEPOSIT), str(DEPOSIT)],
        "withdrawal_stake_wei": str(PARTIAL), "total_gas_cap_wei": str(FEE_BUDGET),
        "claim": False,
    }


def plan_bytes(plan: dict[str, Any]) -> bytes:
    return json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("ascii")


def fingerprint(plan: dict[str, Any]) -> str:
    return hashlib.sha256(plan_bytes(plan)).hexdigest()


def calldata(stage: int, pool: bytes) -> bytes:
    if stage in (0, 1):
        return keccak(text="delegate(bytes32)")[:4] + encode(["bytes32"], [pool])
    if stage == 2:
        return keccak(text="undelegatePartial(bytes32,uint256)")[:4] + encode(["bytes32", "uint256"], [pool, PARTIAL])
    raise RunnerError("invalid action stage")


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunnerError(f"state directory must be owned by you and private: {path}")


def private_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RunnerError(f"file must be a private, regular file owned by you: {path}")


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Journal:
    """One durable journal and a non-expiring process lock per wallet."""

    def __init__(self, base: Path, plan: dict[str, Any]) -> None:
        private_directory(base)
        self.directory = base / plan["wallet"].lower()
        private_directory(self.directory)
        lock_path = self.directory / "run.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "r+")
        try:
            private_file(lock_path)
        except BaseException:
            self.lock.close()
            raise
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RunnerError("another runner is using this wallet") from None
        marker, db = self.directory / "registered", self.directory / "journal.sqlite3"
        registered, exists = marker.exists(), db.exists()
        if registered != exists:
            self.lock.close()
            raise RunnerError("wallet journal is missing or incomplete; stop and reconcile manually")
        if registered:
            private_file(marker)
            private_file(db)
            if marker.read_text().strip() != fingerprint(plan):
                self.lock.close()
                raise RunnerError("this wallet is bound to another run; do not create a replacement journal")
        else:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as out:
                out.write(fingerprint(plan) + "\n")
                out.flush()
                os.fsync(out.fileno())
            fsync_directory(self.directory)
            fd = os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            fsync_directory(self.directory)
        old_umask = os.umask(0o077)
        try:
            self.db = sqlite3.connect(db)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=DELETE")
            self.db.execute("PRAGMA synchronous=FULL")
            if self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RunnerError("wallet journal failed integrity check; reconcile manually")
            if not registered:
                with self.db:
                    self.db.execute("CREATE TABLE metadata (plan TEXT NOT NULL)")
                    self.db.execute("INSERT INTO metadata VALUES (?)", (plan_bytes(plan).decode(),))
                    self.db.execute(
                        "CREATE TABLE actions (stage INTEGER PRIMARY KEY, nonce INTEGER NOT NULL UNIQUE, "
                        "raw BLOB NOT NULL, tx_hash BLOB NOT NULL UNIQUE, liability INTEGER NOT NULL, "
                        "change_marker INTEGER NOT NULL, block_number INTEGER, block_hash BLOB, event TEXT)"
                    )
            elif self.db.execute("SELECT plan FROM metadata").fetchone()[0] != plan_bytes(plan).decode():
                raise RunnerError("journal plan mismatch; reconcile manually")
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.lock.close()
            raise
        finally:
            os.umask(old_umask)

    def close(self) -> None:
        self.db.close()
        self.lock.close()

    def actions(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM actions ORDER BY stage"))

    def reserve(self, stage: int, nonce: int, raw: bytes, tx_hash: bytes, liability: int, marker: int) -> None:
        with self.db:
            self.db.execute("INSERT INTO actions (stage,nonce,raw,tx_hash,liability,change_marker) VALUES (?,?,?,?,?,?)",
                            (stage, nonce, raw, tx_hash, liability, marker))

    def confirm(self, stage: int, block: int, block_hash: bytes, event: dict[str, int]) -> None:
        with self.db:
            self.db.execute("UPDATE actions SET block_number=?, block_hash=?, event=? WHERE stage=?",
                            (block, block_hash, json.dumps(event), stage))


def validate_actions(rows: list[sqlite3.Row], plan: dict[str, Any]) -> None:
    total = 0
    previous_nonce = None
    for stage, row in enumerate(rows):
        if stage > 2 or row["stage"] != stage or (stage and rows[stage - 1]["event"] is None):
            raise RunnerError("journal action sequence is invalid; reconcile manually")
        raw = bytes(row["raw"])
        try:
            fields = rlp.decode(raw)
            if not isinstance(fields, list) or len(fields) != 9 or rlp.encode(fields) != raw:
                raise ValueError("invalid transaction")
            nonce, gas_price, gas, to, value, data, v, _, _ = fields
            number = lambda x: int.from_bytes(x, "big")
            nonce, gas_price, gas, value, v = map(number, (nonce, gas_price, gas, value, v))
            sender = Account.recover_transaction(raw)
        except (ValueError, TypeError, rlp.exceptions.RLPException, BadSignature, ValidationError):
            raise RunnerError("journal contains an invalid signed transaction; reconcile manually") from None
        liability = gas * gas_price
        if (keccak(raw) != bytes(row["tx_hash"]) or sender != plan["wallet"]
                or to != bytes.fromhex(PROXY[2:]) or (v - 35) // 2 != CHAIN_ID or v not in (2 * CHAIN_ID + 35, 2 * CHAIN_ID + 36)
                or nonce != row["nonce"] or (previous_nonce is not None and nonce != previous_nonce + 1)
                or value != (DEPOSIT if stage < 2 else 0) or data != calldata(stage, bytes.fromhex(plan["pool"][2:]))
                or liability != row["liability"] or liability <= 0):
            raise RunnerError("journal transaction does not match the approved plan; reconcile manually")
        total += liability
        previous_nonce = nonce
    if total > FEE_BUDGET:
        raise RunnerError("journal exceeds the approved gas budget; reconcile manually")


def checker(plan: dict[str, Any], action: sqlite3.Row | None = None, *, claimable: bool = False) -> dict[str, Any]:
    cmd = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "--env-file", str(ROOT / ".env.atlantic"),
           "-p", "pharos-atlantic", "exec", "-T", "worker", "python", "-", "--wallet", plan["wallet"],
           "--pool", plan["pool"], "--user-id", str(plan["user_id"])]
    if action is not None:
        cmd += ["--tx-hash", "0x" + bytes(action["tx_hash"]).hex(),
                "--after-change-id", str(action["change_marker"])]
    if claimable:
        cmd.append("--claimable")
    env = os.environ.copy()
    env["PHAROS_ENV_FILE"] = str(ROOT / ".env.atlantic")
    try:
        result = subprocess.run(cmd, input=(ROOT / "scripts" / "atlantic_check.py").read_text(),
                                text=True, capture_output=True, timeout=180, env=env)
    except subprocess.TimeoutExpired:
        raise RunnerError("bot checker timed out; retry with the same journal") from None
    if result.returncode not in (0, 1):
        raise RunnerError("bot checker could not run; check the isolated Compose deployment")
    try:
        report = json.loads(result.stdout)
        checks = report["checks"]
        if (not isinstance(checks, list) or not checks
                or any(not isinstance(c, dict) or not isinstance(c.get("check"), str)
                       or type(c.get("passed")) is not bool or not isinstance(c.get("detail"), str) for c in checks)):
            raise ValueError("invalid checks")
        names = [c["check"] for c in checks]
        required = {"atlantic_chain", "upgrade_gate", "implementation", "worker_heartbeat", "bot_heartbeat",
                    "indexing_lag", "wallet_watch", "position_alert", "epoch_digest",
                    "change_marker", "position_snapshot"}
        if action is not None:
            required.update(("transaction_event", "transaction_alert"))
        if claimable:
            required.add("withdrawal_claimable")
        if len(set(names)) != len(names) or (result.returncode == 0 and not required.issubset(names)):
            raise ValueError("incomplete or duplicate checks")
        if (result.returncode == 0) != all(c["passed"] for c in checks):
            raise ValueError("inconsistent status")
    except (ValueError, KeyError, TypeError):
        raise RunnerError("bot checker returned invalid output") from None
    return {"ok": result.returncode == 0, "checks": checks}


def marker_from(report: dict[str, Any]) -> int:
    for check in report["checks"]:
        if check.get("check") == "change_marker" and check.get("passed") is True:
            prefix = "latest state_change ID: "
            detail = check.get("detail", "")
            if detail.startswith(prefix) and detail[len(prefix):].isascii() and detail[len(prefix):].isdecimal():
                return int(detail[len(prefix):])
    raise RunnerError("bot checker did not provide a valid change marker")


def failed_checks(report: dict[str, Any]) -> str:
    return ", ".join(f"{check['check']}: {check['detail']}" for check in report["checks"] if not check["passed"])


def config_int(contract: Any, key: str) -> int:
    value = contract.functions.getConfig(key).call()
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 78:
        raise RunnerError(f"invalid on-chain configuration: {key}")
    return int(value)


def chain_gates(w3: Web3, contract: Any, plan: dict[str, Any], stage: int, *, pristine: bool) -> None:
    if w3.eth.chain_id != CHAIN_ID or contract.functions.getImplAddress().call() != IMPLEMENTATION:
        raise RunnerError("wrong chain or unreviewed staking implementation")
    code = bytes(w3.eth.get_code(IMPLEMENTATION))
    if any(keccak(text=s)[:4] not in code for s in ("delegate(bytes32)", "undelegatePartial(bytes32,uint256)")):
        raise RunnerError("reviewed implementation lacks a required write selector")
    if w3.eth.get_code(plan["wallet"]):
        raise RunnerError("test wallet must be an externally owned account")
    pool = bytes.fromhex(plan["pool"][2:])
    if contract.functions.paused().call():
        raise RunnerError("staking is paused")
    validator = contract.functions.getValidator(pool).call()
    if bytes(validator[7]) != pool or to_checksum_address(validator[9]) == plan["wallet"]:
        raise RunnerError("pool not found or test wallet is the pool owner")
    pending_exit = contract.functions.isValidatorPendingExit(pool).call()
    if pending_exit or not (contract.functions.isValidatorActive(pool).call()
                            or contract.functions.isValidatorPendingAdd(pool).call()):
        raise RunnerError("pool is not eligible for delegation")
    if not contract.functions.delegationEnabledMapping(pool).call() or contract.functions.getDelegationApprover(pool).call() != ZERO:
        raise RunnerError("pool is closed or requires an approver")
    cfg = w3.eth.contract(address=contract.functions.cfg().call(), abi=CONFIG_ABI)
    minimum = config_int(cfg, "staking.min_delegator_stake")
    capacity = config_int(cfg, "staking.max_staking_pool_value")
    if minimum > DEPOSIT or 2 * DEPOSIT - PARTIAL < minimum:
        raise RunnerError("configured minimum makes this fixed-budget scenario infeasible")
    required_capacity = 2 * DEPOSIT if pristine else DEPOSIT
    if stage < 2 and validator[8] + required_capacity > capacity:
        raise RunnerError("pool lacks capacity for the planned delegation")
    delegator = contract.functions.getDelegator(pool, plan["wallet"]).call()
    pending = contract.functions.getPendingStakeInfo(pool, plan["wallet"]).call()
    if pristine:
        ids = contract.functions.getActiveWithdrawalRequestIdsV5(pool, plan["wallet"]).call()
        legacy = contract.functions.getUserPendingUndelegations(plan["wallet"]).call()
        if (delegator[1] or pending[0] or delegator[5] or ids
                or any(bytes(item[1]) == pool and not item[5] for item in legacy)):
            raise RunnerError("test wallet already has stake, pending stake, or withdrawals in this pool")
        if w3.eth.get_balance(plan["wallet"]) < 2 * DEPOSIT + FEE_BUDGET:
            raise RunnerError("wallet needs 2 PROS plus the maximum 0.1 PROS fee budget")


def activated(contract: Any, plan: dict[str, Any], required: int) -> bool:
    pool = bytes.fromhex(plan["pool"][2:])
    d = contract.functions.getDelegator(pool, plan["wallet"]).call()
    pending = contract.functions.getPendingStakeInfo(pool, plan["wallet"]).call()
    effective = d[1] + (pending[0] if pending[2] else 0)
    return (pending[0] == 0 or pending[2]) and effective >= required


def sign_action(w3: Web3, contract: Any, account: Any, plan: dict[str, Any], journal: Journal,
                stage: int, report: dict[str, Any]) -> None:
    rows = journal.actions()
    validate_actions(rows, plan)
    if len(rows) != stage:
        raise RunnerError("journal stage changed; reconcile manually")
    chain_gates(w3, contract, plan, stage, pristine=stage == 0)
    latest = w3.eth.get_transaction_count(plan["wallet"], "latest")
    pending = w3.eth.get_transaction_count(plan["wallet"], "pending")
    if latest != pending or (rows and latest != rows[-1]["nonce"] + 1):
        raise RunnerError("wallet nonce is in use or changed externally; reconcile manually")
    pool = bytes.fromhex(plan["pool"][2:])
    fn = contract.functions.delegate(pool) if stage < 2 else contract.functions.undelegatePartial(pool, PARTIAL)
    value = DEPOSIT if stage < 2 else 0
    call = {"from": plan["wallet"], "value": value}
    fn.call(call)
    estimate = fn.estimate_gas(call)
    gas = (estimate * 120 + 99) // 100
    gas_price = w3.eth.gas_price
    liability = gas * gas_price
    used = sum(row["liability"] for row in rows)
    if gas <= 0 or gas > 2_000_000 or gas_price <= 0 or liability + used > FEE_BUDGET:
        raise RunnerError("estimated transaction exceeds the fixed total gas budget")
    if w3.eth.get_balance(plan["wallet"]) < value + liability:
        raise RunnerError("wallet balance is insufficient for the transaction and maximum fee")
    tx = fn.build_transaction({"from": plan["wallet"], "value": value, "nonce": latest,
                               "gas": gas, "gasPrice": gas_price, "chainId": CHAIN_ID})
    signed = account.sign_transaction(tx)
    raw = bytes(signed.raw_transaction)
    journal.reserve(stage, latest, raw, keccak(raw), liability, marker_from(report))
    validate_actions(journal.actions(), plan)


def confirm_action(w3: Web3, contract: Any, plan: dict[str, Any], journal: Journal, row: sqlite3.Row) -> bool:
    tx_hash = bytes(row["tx_hash"])
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound:
        if w3.eth.get_transaction_count(plan["wallet"], "latest") > row["nonce"]:
            raise RunnerError("transaction nonce consumed without a receipt; reconcile manually") from None
        try:
            sent_hash = bytes(w3.eth.send_raw_transaction(bytes(row["raw"])))
            if sent_hash != tx_hash:
                raise RunnerError("RPC returned a different transaction hash; reconcile manually")
        except Web3RPCError as exc:
            if "already known" not in str(exc).lower():
                raise RunnerError("broadcast was not confirmed; inspect the hash and resume the same journal") from None
        return False
    if bytes(receipt["transactionHash"]) != tx_hash or receipt["status"] != 1:
        raise RunnerError("transaction failed or receipt hash differs; do not retry")
    block = receipt["blockNumber"]
    block_hash = bytes(receipt["blockHash"])
    if bytes(w3.eth.get_block(block)["hash"]) != block_hash:
        raise RunnerError("receipt block is not canonical; reconcile manually")
    head = w3.eth.get_block("latest")["number"]
    finalized = w3.eth.get_block("finalized")["number"]
    if min(head, finalized) - CONFIRMATIONS < block:
        return False
    stage = row["stage"]
    logs = (contract.events.StakeDelegated().process_receipt(receipt, errors=DISCARD) if stage < 2
            else contract.events.WithdrawalQueuedV5().process_receipt(receipt, errors=DISCARD))
    pool = bytes.fromhex(plan["pool"][2:])
    matches = [event["args"] for event in logs
               if to_checksum_address(event["address"]) == PROXY
               and to_checksum_address(event["args"]["delegator" if stage < 2 else "user"]) == plan["wallet"]
               and bytes(event["args"]["poolId"]) == pool]
    if len(matches) != 1:
        raise RunnerError("successful receipt lacks exactly one expected staking event")
    event = matches[0]
    if stage < 2:
        if event["amount"] != DEPOSIT:
            raise RunnerError("delegation accepted a different amount; do not retry")
        saved = {"amount": event["amount"], "effective_epoch": event["effectiveEpoch"]}
    else:
        if event["stakeAmount"] != PARTIAL:
            raise RunnerError("withdrawal event has an unexpected stake amount; do not retry")
        saved = {"request_id": event["requestId"], "unlock_epoch": event["unlockEpoch"],
                 "amount": event["amount"]}
    journal.confirm(stage, block, block_hash, saved)
    return True


def confirmed_canonical(w3: Web3, row: sqlite3.Row) -> None:
    if row["event"] is None or row["block_number"] is None or row["block_hash"] is None:
        raise RunnerError("incomplete confirmed journal entry; reconcile manually")
    if bytes(w3.eth.get_block(row["block_number"])["hash"]) != bytes(row["block_hash"]):
        raise RunnerError("a confirmed receipt block changed; reconcile manually")


def keystore_account(path: Path, wallet: str) -> Any:
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(ROOT):
        raise RunnerError("keep the encrypted keystore outside this repository")
    private_file(path)
    if path.stat().st_size > 1_000_000:
        raise RunnerError("keystore is unexpectedly large")
    if not sys.stdin.isatty():
        raise RunnerError("keystore password requires an interactive terminal")
    try:
        data = json.loads(path.read_text())
        password = getpass.getpass("Test wallet keystore password: ")
        key = Account.decrypt(data, password)
        account = Account.from_key(key)
    except (ValueError, KeyError, TypeError):
        raise RunnerError("could not decrypt the encrypted keystore") from None
    if account.address != wallet:
        raise RunnerError("keystore address does not match the approved wallet")
    return account


def create_wallet(path: Path) -> str:
    if not path.is_absolute():
        raise RunnerError("keystore path must be absolute")
    target = path.resolve(strict=False)
    if target.is_relative_to(ROOT):
        raise RunnerError("keep the encrypted keystore outside this repository")
    if not sys.stdin.isatty():
        raise RunnerError("keystore password requires an interactive terminal")
    private_directory(target.parent)
    password = getpass.getpass("New test wallet password: ")
    if not password or password != getpass.getpass("Repeat password: "):
        raise RunnerError("password is empty or passwords do not match")
    account = Account.create()
    encrypted = Account.encrypt(account.key, password)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(encrypted, out)
        out.flush()
        os.fsync(out.fileno())
    fsync_directory(target.parent)
    return account.address


def execute(plan: dict[str, Any], keystore: Path, wait_seconds: int) -> int:
    report = checker(plan)
    if not report["ok"]:
        raise RunnerError("bot preflight failed: " + failed_checks(report))
    w3 = Web3(RateLimitedProvider())
    contract = w3.eth.contract(address=PROXY, abi=load_abi())
    base = Path.home() / ".local" / "state" / "pharos-atlantic-runner"
    journal = Journal(base, plan)
    try:
        rows = journal.actions()
        validate_actions(rows, plan)
        chain_gates(w3, contract, plan, min(len(rows), 2), pristine=not rows)
        account = keystore_account(keystore, plan["wallet"])
        deadline = time.monotonic() + wait_seconds
        last_message = ""
        while True:
            rows = journal.actions()
            validate_actions(rows, plan)
            for row in rows:
                if row["event"] is not None:
                    confirmed_canonical(w3, row)
            if rows and rows[-1]["event"] is None:
                row = rows[-1]
                chain_gates(w3, contract, plan, row["stage"], pristine=False)
                if confirm_action(w3, contract, plan, journal, row):
                    continue
                message = f"Waiting for transaction 0x{bytes(row['tx_hash']).hex()} and confirmations."
            elif rows and not (report := checker(plan, rows[-1]))["ok"]:
                message = "Waiting for bot checks: " + failed_checks(report)
            elif len(rows) in (1, 2) and not activated(contract, plan, len(rows) * DEPOSIT):
                message = "Waiting for delegated stake to become effective."
            elif len(rows) == 3:
                event = json.loads(rows[-1]["event"])
                request = contract.functions.getWithdrawalRequestV5(
                    bytes.fromhex(plan["pool"][2:]), plan["wallet"], event["request_id"],
                ).call()
                epoch = contract.functions.currentEpoch().call()
                if not request[4] or request[3] != event["unlock_epoch"] or request[0] != event["amount"]:
                    raise RunnerError("withdrawal request differs from the confirmed event; reconcile manually")
                if epoch >= event["unlock_epoch"] and checker(plan, rows[-1], claimable=True)["ok"]:
                    print("Completed: chain and bot checks passed. Verify the Telegram messages manually.")
                    print("No claim transaction was sent; the remaining stake and withdrawal need manual handling.")
                    return 0
                message = f"Waiting for withdrawal unlock epoch {event['unlock_epoch']} and its alert."
            else:
                report = checker(plan)
                if not report["ok"]:
                    message = "Waiting for bot checks: " + failed_checks(report)
                else:
                    sign_action(w3, contract, account, plan, journal, len(rows), report)
                    continue
            if message != last_message:
                print(message, file=sys.stderr)
                last_message = message
            if time.monotonic() >= deadline:
                print("Pending: rerun the same command with the same wallet and approval to resume.", file=sys.stderr)
                return 3
            time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
    finally:
        journal.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("create-wallet", "plan", "run"),
                        help="create-wallet creates a keystore; plan is read-only; run broadcasts")
    parser.add_argument("--wallet", help="dedicated public test wallet address")
    parser.add_argument("--pool", help="32-byte validator pool ID")
    parser.add_argument("--user-id", type=int, help="numeric Telegram user ID")
    parser.add_argument("--keystore", type=Path, help="private encrypted wallet keystore outside the repository")
    parser.add_argument("--approve", help="exact plan fingerprint printed by the plan command")
    parser.add_argument("--wait-seconds", type=int, default=3600, help="maximum wait per invocation (default 3600)")
    args = parser.parse_args()
    try:
        if args.command == "create-wallet":
            if args.keystore is None:
                raise RunnerError("create-wallet requires --keystore")
            print(f"Created encrypted test wallet: {create_wallet(args.keystore)}")
            return
        if args.wallet is None or args.pool is None or args.user_id is None:
            raise RunnerError("plan and run require --wallet, --pool, and --user-id")
        plan = make_plan(args.wallet, args.pool, args.user_id)
        digest = fingerprint(plan)
        if args.command == "plan":
            print(json.dumps({"plan": plan, "approval_sha256": digest}, indent=2))
            return
        if args.approve != digest or args.keystore is None:
            raise RunnerError("run requires --keystore and the exact --approve fingerprint from plan")
        if not 0 <= args.wait_seconds <= 86400:
            raise RunnerError("--wait-seconds must be between 0 and 86400")
        raise SystemExit(execute(plan, args.keystore, args.wait_seconds))
    except RunnerError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, sqlite3.Error, Web3Exception, RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"Stopped: {type(exc).__name__}; inspect the deployment and resume the same journal.", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
