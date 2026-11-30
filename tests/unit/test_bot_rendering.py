from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pharos_bot.handlers import CALLBACK_RE, HELP_TEXT, keyboard, private_only, start_text
from pharos_bot.render import Html, as_of, esc, fmt_rate, fmt_wei, h, paginate, untrusted
from pharos_bot.service import UserError, parse_address, parse_label, parse_pool_id
from pharos_bot.views import ChainContext, validator_view


@pytest.mark.parametrize(
    "wei,text",
    [
        (0, "0 PROS"),
        (10**18, "1 PROS"),
        (1234567 * 10**18 + 5 * 10**17, "1,234,567.5 PROS"),
        (10**18 // 3, "0.333333 PROS"),
        (1, "<0.000001 PROS"),
        (2**256 - 1, "115,792,089,237,316,195,423,570,985,008,687,907,853,269,984,665,640,564,039,457.584007 PROS"),
        (None, "unavailable"),
    ],
)
def test_fmt_wei_integer_only(wei: int | None, text: str) -> None:
    assert fmt_wei(wei) == text


def test_fmt_rate() -> None:
    assert fmt_rate(500, 10_000) == "5.00%"
    assert fmt_rate(1, 10_000) == "0.01%"
    assert fmt_rate(None, 10_000) == "unavailable"


def test_escaping_boundary() -> None:
    assert h("<b>{}</b>", "<script>&") == "<b>&lt;script&gt;&amp;</b>"
    assert h("{}", Html("<i>x</i>")) == "<i>x</i>"
    assert esc('"q"') == "&quot;q&quot;"


def test_untrusted_strings_escaped_truncated_never_links() -> None:
    out = untrusted('<a href="https://evil.example">click</a>\u202e\x00' + "x" * 100, 40)
    assert out.startswith("<code>") and out.endswith("</code>")
    assert "<a" not in out and "&lt;a href=" in out
    assert "\u202e" not in out and "\x00" not in out
    assert len(out) < 40 + 60
    assert untrusted(None) == "unavailable"


def test_as_of_label() -> None:
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    label = as_of(24_000_000, now - timedelta(minutes=3), now)
    assert "as of block 24,000,000 · 2026-11-30 11:57 UTC (3 min ago)" in label


def test_paginate_respects_limit() -> None:
    body = Html("\n".join(f"line {i} " + "y" * 50 for i in range(300)))
    pages = paginate(body)
    assert len(pages) > 1 and all(len(p.html) <= 4096 for p in pages)
    assert "".join(p.html.replace("\n", "") for p in pages) == str(body).replace("\n", "")


def test_callback_data_limits() -> None:
    keyboard([[("ok", "r:123456789")]])
    for bad in ("r:" + "1" * 10, "x:1", "r:1;drop", "r:" + "9" * 70):
        with pytest.raises(ValueError):
            keyboard([[("bad", bad)]])
    assert not CALLBACK_RE.match("v:abc")


@pytest.mark.parametrize("bad", ["0x123", "zz" * 20, "0x" + "g" * 40, "", "0x" + "a" * 41])
def test_address_validation(bad: str) -> None:
    with pytest.raises(UserError):
        parse_address(bad)


def test_input_parsers() -> None:
    assert parse_address("0x" + "Ab" * 20) == bytes.fromhex("ab" * 20)
    assert parse_pool_id("cd" * 32) == bytes.fromhex("cd" * 32)
    with pytest.raises(UserError):
        parse_pool_id("0x" + "a" * 63)
    assert parse_label("  my wallet ") == "my wallet"
    with pytest.raises(UserError):
        parse_label("<b>x</b>")


def test_help_states_unverified_source_and_uptime() -> None:
    assert "not node uptime" in HELP_TEXT
    assert "source is unverified" in HELP_TEXT


@pytest.mark.parametrize(("chain_id", "label"), [(1672, "mainnet"), (688689, "Atlantic testnet"), (123, "chain ID 123")])
def test_start_labels_configured_network(chain_id: int, label: str) -> None:
    message = start_text(chain_id)
    assert f"({label}, read-only)" in message
    assert "/validator &lt;number" in message


def test_validator_view_unavailable_fields_never_zero() -> None:
    row = {
        "pool_id": b"\x01" * 32, "as_of_block": 100, "as_of_time": datetime.now(UTC),
        "availability": {k: "unavailable" for k in ("description", "derived_status", "total_stake", "stake_snapshot",
                                                   "commission_rate", "pending_commission_rate", "delegation_enabled",
                                                   "delegator_count", "listed_delegator_count", "owner", "owner_reward",
                                                   "is_pending_update", "pending_withdraw_stake", "endpoint")},
        "last_known": {},
    }
    ctx = ChainContext(gate_open=True, stale=False, commission_scale=10_000)
    out = validator_view(row, 1, ctx)
    assert "0 PROS" not in out and "unavailable" in out
    assert out.count("unavailable") >= 10


def test_paused_reverts_are_labelled() -> None:
    row = {"pool_id": b"\x01" * 32, "as_of_block": 100, "as_of_time": datetime.now(UTC),
           "availability": {"derived_status": "reverted", "description": "ok"}, "description": "x", "last_known": {}}
    out = validator_view(row, 1, ChainContext(gate_open=True, stale=False, paused=True))
    assert "unavailable while staking is paused" in out


async def test_private_only_replies_and_leaves_groups() -> None:
    from telegram.ext import ApplicationHandlerStop

    calls: list[str] = []

    async def reply_text(text: str) -> None:
        calls.append(text)

    async def leave_chat(chat_id: int) -> None:
        calls.append(f"leave {chat_id}")

    update = SimpleNamespace(effective_chat=SimpleNamespace(type="group", id=-5),
                             effective_message=SimpleNamespace(reply_text=reply_text))
    ctx = SimpleNamespace(bot=SimpleNamespace(leave_chat=leave_chat))
    with pytest.raises(ApplicationHandlerStop):
        await private_only(update, ctx)  # type: ignore[arg-type]
    assert calls == ["This bot works only in private chats.", "leave -5"]
    await private_only(SimpleNamespace(effective_chat=SimpleNamespace(type="private")), ctx)  # type: ignore[arg-type]
