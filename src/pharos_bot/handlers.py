from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from secrets import token_hex
from typing import Any

from eth_utils import to_checksum_address
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from pharos_chain.results import Unavailable
from pharos_common.logs import hash_user_id
from pharos_store.rows import ts

from . import views
from .render import Html, esc, h, join, paginate
from .service import THRESHOLD_ALERTS, BotService, DelegatorList, UserError, parse_address, parse_label, parse_pool_id

log = logging.getLogger(__name__)

PER_PAGE = 20
ALERTS_PER_PAGE = 8
CALLBACK_RE = re.compile(r"(vl|v|r|w\+|w-|ap):([0-9]{1,9})")
ALERT_CALLBACK_RE = re.compile(r"(at|ae):([0-9]{1,19})")
DELEGATORS_CALLBACK_RE = re.compile(r"dp:([0-9a-f]{16}):([0-9]{1,9})")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

START_TEXT = Html(
    "Track validators and wallets on Pharos native staking. Values come from direct contract reads "
    "and always show the block they were read at.\n\n"
    "/validators — browse or search validators\n"
    "/validator &lt;number, pool id or name&gt; — validator details\n"
    "/delegators &lt;number, pool id or name&gt; — listed delegators and effective stake\n"
    "/watch, /unwatch — validator watchlist\n"
    "/alerts — configure alert toggles and stake thresholds\n"
    "/wallet add &lt;address&gt; [label] — track a wallet and discover its positions\n"
    "/positions [wallet] — stake, pending stake, rewards and withdrawals\n"
    "/addpool &lt;wallet&gt; &lt;pool id&gt; — add a pool discovery missed\n"
    "/epoch — current epoch and next boundary\n"
    "/status — indexing and RPC status\n"
    "/help — what the data means\n"
    "/stop — delete all your data\n\n"
    "This bot never asks for keys and cannot move funds."
)

HELP_TEXT = Html(
    "<b>What the data means</b>\n\n"
    "• <b>Contract status is not node uptime.</b> Status comes from the staking contract "
    "(pending exit, active, pending add, bootstrapping, inactive). It says nothing about whether a node is online.\n"
    "• <b>The contract source is unverified.</b> The staking contract is an upgradeable proxy whose source is not "
    "published on the explorer. This bot uses the ABI supplied by the Pharos team; the current implementation is "
    "approved on structural evidence pending confirmation from Pharos. After a contract upgrade, data stays "
    "frozen and is labelled “verification pending” until the new implementation is approved.\n"
    "• Every value is a direct contract read and shows “as of block N”. If a read fails, it says "
    "<i>unavailable</i> — never zero or empty.\n"
    "• Rewards are the current unclaimed rewards reported by the contract. The bot does not compute "
    "per-epoch earnings and never treats stake changes as rewards.\n"
    "• Effective stake includes pending stake only once it can be activated. V5 withdrawals are claimable "
    "when the current epoch reaches the unlock epoch.\n"
    "• Wallet discovery checks several sources and lists them. It can miss pools, so you can always add one "
    "with /addpool.\n"
    "• Estimates, such as the next epoch boundary, are marked ≈.\n"
    "• History before the indexing baseline is not available.\n\n"
    "/stop deletes everything the bot stores about you."
)


def start_text(chain_id: int) -> Html:
    network = {1672: "mainnet", 688689: "Atlantic testnet"}.get(chain_id, f"chain ID {chain_id}")
    return h("<b>Pharos Staking Bot</b> ({}, read-only)\n\n{}", network, START_TEXT)


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    for row in rows:
        for _, data in row:
            if len(data.encode()) > 64 or not any(p.fullmatch(data) for p in (
                CALLBACK_RE, ALERT_CALLBACK_RE, DELEGATORS_CALLBACK_RE,
            )):
                raise ValueError("invalid callback data")
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


async def send(update: Update, body: Html, markup: InlineKeyboardMarkup | None = None) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    pages = paginate(body)
    for i, page in enumerate(pages):
        rm = markup if i == len(pages) - 1 else None
        try:
            await chat.send_message(page.html, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW, reply_markup=rm)
        except BadRequest as exc:
            if "parse" not in str(exc).lower() and "entit" not in str(exc).lower():
                raise
            log.warning("HTML rejected, sending plain text")
            await chat.send_message(page.plain, link_preview_options=NO_PREVIEW, reply_markup=rm)


async def private_only(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None or chat.type == ChatType.PRIVATE:
        return
    try:
        if update.effective_message is not None:
            await update.effective_message.reply_text("This bot works only in private chats.")
        await context.bot.leave_chat(chat.id)
    except TelegramError:
        pass
    raise ApplicationHandlerStop


Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


class BotHandlers:
    def __init__(self, service: BotService) -> None:
        self.svc = service

    def wrap(self, name: str, fn: Handler) -> Handler:
        async def inner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            uid = update.effective_user.id if update.effective_user else None
            log.info("command", extra={"command": name, "user": hash_user_id(uid)})
            try:
                if self.own_private_chat(update):
                    # Any private interaction shows that the user can receive messages again.
                    await self.svc.set_blocked(self.uid(update), False)
                await fn(update, context)
            except UserError as exc:
                await send(update, esc(str(exc)))
            except Exception:
                log.exception("handler failed", extra={"command": name, "user": hash_user_id(uid)})
                await send(update, Html("Something went wrong. Please try again later."))

        return inner

    def register(self, app: Application) -> None:
        app.add_handler(TypeHandler(Update, private_only), group=-1)
        private = filters.ChatType.PRIVATE
        for name, fn in [
            ("start", self.start), ("help", self.help), ("validators", self.validators), ("validator", self.validator),
            ("epoch", self.epoch), ("watch", self.watch), ("unwatch", self.unwatch), ("wallet", self.wallet),
            ("positions", self.positions), ("addpool", self.addpool), ("status", self.status), ("stop", self.stop),
            ("alerts", self.alerts), ("delegators", self.delegators), ("admin", self.admin),
            ("approve_impl", self.approve_impl), ("reject_impl", self.reject_impl),
        ]:
            app.add_handler(CommandHandler(name, self.wrap(name, fn), filters=private))
        app.add_handler(CallbackQueryHandler(self.wrap("callback", self.callback)))
        app.add_handler(MessageHandler(private & filters.TEXT & filters.REPLY & ~filters.COMMAND,
                                       self.wrap("alert_reply", self.alert_reply)))
        app.add_handler(ChatMemberHandler(self.my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    async def my_chat_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Track blocks and unblocks of the bot in private chats; the chat ID equals the user ID there."""
        change = update.my_chat_member
        if change is None or change.chat.type != ChatType.PRIVATE:
            return
        status = change.new_chat_member.status
        if status not in (ChatMemberStatus.BANNED, ChatMemberStatus.MEMBER):
            return
        log.info("bot membership", extra={"status": status, "user": hash_user_id(change.chat.id)})
        try:
            await self.svc.set_blocked(change.chat.id, status == ChatMemberStatus.BANNED)
        except Exception:
            log.exception("membership update failed", extra={"user": hash_user_id(change.chat.id)})

    @staticmethod
    def uid(update: Update) -> int:
        assert update.effective_user is not None
        return update.effective_user.id

    @staticmethod
    def own_private_chat(update: Update) -> bool:
        chat, user = update.effective_chat, update.effective_user
        return chat is not None and user is not None and chat.type == ChatType.PRIVATE and chat.id == user.id

    # ------------------------------------------------------------ commands

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.svc.ensure_user(self.uid(update))
        await send(update, start_text(self.svc.settings.chain_id))

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await send(update, HELP_TEXT)

    async def validators(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = " ".join(context.args or []).strip() or None
        if query and len(query) > 64:
            raise UserError("Search text is too long.")
        if context.user_data is not None:
            context.user_data["vq"] = query
        await self._validators_page(update, query, 0)

    async def _validators_page(self, update: Update, query: str | None, page: int) -> None:
        rows = await self.svc.list_validators(query)
        ctx = await self.svc.context()
        body = views.validators_list(rows, ctx, query, page, PER_PAGE)
        nav = []
        if page > 0:
            nav.append(("‹ Prev", f"vl:{page - 1}"))
        if (page + 1) * PER_PAGE < len(rows):
            nav.append(("Next ›", f"vl:{page + 1}"))
        await send(update, body, keyboard([nav]) if nav else None)

    async def _resolve_one(self, update: Update, arg: str) -> dict[str, Any] | None:
        matches = await self.svc.resolve_pool(arg)
        if not matches:
            await send(update, h("No indexed pool matches <code>{}</code>. Try /validators.", arg[:64]))
            return None
        if len(matches) > 1:
            lines = [Html("Several pools match; pick one by number:")]
            for r in matches:
                lines.append(h("{}. {}", r["ref"], views.untrusted(r.get("description"), 32)))
            await send(update, join(lines))
            return None
        return matches[0]

    async def validator(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        arg = " ".join(context.args or []).strip()
        if not arg:
            raise UserError("Usage: /validator <number, pool id or name>")
        match = await self._resolve_one(update, arg)
        if match is None:
            return
        await self._show_validator(update, match["pool_id"], match["ref"])

    async def _show_validator(self, update: Update, pool_id: bytes, ref: int | None) -> None:
        row = await self.svc.validator_snapshot(pool_id)
        ctx = await self.svc.context()
        if ref is None:
            await send(update, h("Pool <code>{}</code> is not in the indexed registry yet.", "0x" + pool_id.hex()))
            return
        markup = keyboard([[("🔄 Refresh", f"r:{ref}"), ("👁 Watch", f"w+:{ref}")]])
        await send(update, views.validator_view(row, ref, ctx), markup)

    async def delegators(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.own_private_chat(update):
            return
        arg = " ".join(context.args or []).strip()
        if not arg:
            raise UserError("Usage: /delegators <number, pool id or name>")
        if context.user_data is not None:
            context.user_data.pop("delegators_page", None)
        match = await self._resolve_one(update, arg)
        if match is None:
            return
        listing = await self.svc.delegators(match["pool_id"])
        if isinstance(listing, Unavailable):
            await send(update, h("Delegator list unavailable ({}).", listing.detail) if listing.kind == "gate_closed"
                       else Html("Delegator list unavailable. Try again later."))
            return
        token = token_hex(8)
        if context.user_data is not None:
            context.user_data["delegators_page"] = (self.uid(update), token, listing)
        await self._delegators_page(update, listing, token, 0)

    async def _delegators_page(self, update: Update, listing: DelegatorList, token: str, page: int) -> None:
        start = page * PER_PAGE
        total = len(listing.addresses)
        if page > 0 and start >= total:
            return
        stakes = await self.svc.delegator_stakes(listing, start, PER_PAGE)
        if isinstance(stakes, Unavailable):
            await send(update, h("Delegator stakes unavailable ({}).", stakes.detail or stakes.kind))
            return
        nav = []
        if page > 0:
            nav.append(("‹ Prev", f"dp:{token}:{page - 1}"))
        if start + PER_PAGE < total:
            nav.append(("Next ›", f"dp:{token}:{page + 1}"))
        body = views.delegators_view(listing.pool_id, stakes, listing.header.number, ts(listing.header.timestamp),
                                     start, total)
        await send(update, body, keyboard([nav]) if nav else None)

    async def epoch(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        from pharos_store import repo

        ctx = await self.svc.context()
        async with self.svc.engine.connect() as conn:
            last = await repo.latest_event_epoch(conn)
        await send(update, views.epoch_view(ctx, last))

    async def watch(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = self.uid(update)
        arg = " ".join(context.args or []).strip()
        if not arg:
            await self._watchlist(update, uid)
            return
        match = await self._resolve_one(update, arg)
        if match is None or match["ref"] is None:
            return
        await self._watch(update, uid, match["pool_id"])

    async def _watch(self, update: Update, uid: int, pool_id: bytes) -> None:
        await self.svc.ensure_user(uid)
        res = await self.svc.watch(uid, pool_id)
        text = {
            "added": Html("Added to your watchlist."),
            "already": Html("Already on your watchlist."),
            "cap": h("Your watchlist is full ({} validators). Remove one with /unwatch.", self.svc.settings.max_watch_validators),
        }[res]
        await send(update, text)

    async def _watchlist(self, update: Update, uid: int) -> None:
        items = await self.svc.watched(uid)
        if not items:
            await send(update, Html("Your watchlist is empty. Add a validator with /watch &lt;number, pool id or name&gt;."))
            return
        lines = [Html("<b>Watched validators</b>")]
        for r in items:
            lines.append(h("{}. {}", r["ref"] if r["ref"] is not None else "?", views.untrusted(r.get("description"), 32)))
        await send(update, join(lines))

    async def unwatch(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = self.uid(update)
        arg = " ".join(context.args or []).strip()
        if arg:
            match = await self._resolve_one(update, arg)
            if match is None:
                return
            ok = await self.svc.unwatch(uid, match["pool_id"])
            await send(update, Html("Removed from your watchlist." if ok else "That validator was not on your watchlist."))
            return
        items = [r for r in await self.svc.watched(uid) if r["ref"] is not None]
        if not items:
            await send(update, Html("Your watchlist is empty."))
            return
        rows = [[(f"✖ {r['ref']}. {(r.get('description') or '')[:20]}", f"w-:{r['ref']}")] for r in items]
        await send(update, Html("Tap a validator to stop watching it:"), keyboard(rows))

    async def wallet(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = self.uid(update)
        args = context.args or []
        if not args:
            items = await self.svc.wallets(uid)
            if not items:
                await send(update, Html("No wallets yet. Add one with /wallet add &lt;address&gt; [label]."))
                return
            lines = [Html("<b>Your wallets</b>")]
            for w in items:
                lines.append(h("<code>{}</code>{}", to_checksum_address(w["address"]), h(" ({})", w["label"]) if w["label"] else ""))
            lines.append(Html("Remove one with /wallet remove &lt;address&gt;."))
            await send(update, join(lines))
            return
        sub = args[0].lower()
        if sub == "add" and len(args) >= 2:
            address = parse_address(args[1])
            label = parse_label(" ".join(args[2:]) if len(args) > 2 else None)
            await self.svc.ensure_user(uid)
            res = await self.svc.add_wallet(uid, address, label)
            if res == "cap":
                await send(update, h("You can track up to {} wallets. Remove one first.", self.svc.settings.max_watch_wallets))
                return
            await send(update, Html("Wallet added. Discovering positions…" if res == "added" else "Wallet already tracked. Re-running discovery…"))
            await self._discover(update, uid, address)
        elif sub == "remove" and len(args) == 2:
            ok = await self.svc.remove_wallet(uid, parse_address(args[1]))
            await send(update, Html("Wallet removed." if ok else "That wallet was not tracked."))
        else:
            raise UserError("Usage: /wallet, /wallet add <address> [label], /wallet remove <address>")

    async def _discover(self, update: Update, uid: int, address: bytes) -> None:
        res = await self.svc.run_discovery(uid, address)
        if isinstance(res, str):
            await send(update, esc(res))
            return
        if isinstance(res, Unavailable):
            await send(update, h("Positions could not be read ({}). This does not mean the wallet is empty. "
                                 "You can add pools manually with /addpool &lt;wallet&gt; &lt;pool_id&gt;.", res.detail or res.kind))
            return
        result, block_time = res
        ctx = await self.svc.context()
        names = await self.svc.pool_names(result.candidates)
        await send(update, views.discovery_view(result, block_time, ctx, names))

    async def positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = self.uid(update)
        args = context.args or []
        wallets = await self.svc.wallets(uid)
        if args:
            address = parse_address(args[0])
            targets = [w for w in wallets if w["address"] == address] or [{"address": address, "label": None}]
        else:
            targets = wallets
        if not targets:
            await send(update, Html("No wallets yet. Add one with /wallet add &lt;address&gt; [label]."))
            return
        ctx = await self.svc.context()
        for w in targets[: self.svc.settings.max_watch_wallets]:
            wr, bt = await self.svc.read_wallet(uid, w["address"])
            names = await self.svc.pool_names(list(wr.positions) if wr is not None and not isinstance(wr, Unavailable) else [])
            disc = await self.svc.last_discovery(w["address"])
            await send(update, views.positions_view(to_checksum_address(w["address"]), w["label"], wr, bt, ctx, names, disc))

    async def addpool(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        args = context.args or []
        if len(args) != 2:
            raise UserError("Usage: /addpool <wallet address> <pool id (64 hex characters)>")
        uid = self.uid(update)
        address, pool_id = parse_address(args[0]), parse_pool_id(args[1])
        await self.svc.ensure_user(uid)
        res = await self.svc.add_manual_pool(uid, address, pool_id)
        if res == "cap":
            await send(update, h("You can track up to {} wallets. Remove one first.", self.svc.settings.max_watch_wallets))
            return
        await send(update, h("Pool <code>{}</code> added for this wallet. Use /positions to read it.", "0x" + pool_id.hex()))

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self.own_private_chat(update) and self.svc.is_admin(self.uid(update)):
            await self._admin_status(update)
            return
        ctx = await self.svc.context()
        cur, base, impl = await self.svc.status_data()
        await send(update, views.status_view(ctx, cur, base, self.svc.reader.rpc.breaker_state, impl))

    async def admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.own_private_chat(update):
            return
        if context.args != ["status"]:
            raise UserError("Usage: /admin status")
        await self._admin_status(update)

    async def _admin_status(self, update: Update) -> None:
        st = await self.svc.admin_status(self.uid(update))
        ctx = await self.svc.context()
        cur, base, impl = await self.svc.status_data()
        await send(update, views.admin_status_view(ctx, cur, base, self.svc.reader.rpc.breaker_state, impl, st.backlog,
                                                   st.oldest, st.pending, st.decisions))

    async def approve_impl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._decide(update, context, "approved")

    async def reject_impl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._decide(update, context, "rejected")

    async def _decide(self, update: Update, context: ContextTypes.DEFAULT_TYPE, decision: str) -> None:
        if not self.own_private_chat(update):
            return
        uid = self.uid(update)
        if not self.svc.is_admin(uid):
            raise UserError("This command is restricted to configured admins.")
        args = context.args or []
        if len(args) != 1:
            raise UserError(f"Usage: /{'approve_impl' if decision == 'approved' else 'reject_impl'} <implementation address>")
        await send(update, esc(await self.svc.decide_implementation(uid, args[0], decision)))

    async def alerts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.own_private_chat(update):
            return
        if context.user_data is not None:
            context.user_data.pop("alert_reply", None)
        await self._alerts_page(update, self.uid(update), 0)

    async def _alerts_page(self, update: Update, uid: int, page: int, selected: int | None = None) -> None:
        rows = await self.svc.alerts(uid)
        if selected is not None:
            page = next((i // ALERTS_PER_PAGE for i, r in enumerate(rows) if r["id"] == selected), 0)
        page = min(page, (len(rows) - 1) // ALERTS_PER_PAGE)
        start = page * ALERTS_PER_PAGE
        shown = rows[start : start + ALERTS_PER_PAGE]
        buttons = []
        for i, row in enumerate(shown, start + 1):
            controls = [(f"{i}. Toggle", f"at:{row['id']}")]
            if row["alert_type"] in THRESHOLD_ALERTS:
                controls.append((f"{i}. Set threshold", f"ae:{row['id']}"))
            buttons.append(controls)
        nav = []
        if page > 0:
            nav.append(("‹ Prev", f"ap:{page - 1}"))
        if start + ALERTS_PER_PAGE < len(rows):
            nav.append(("Next ›", f"ap:{page + 1}"))
        if nav:
            buttons.append(nav)
        await send(update, views.alerts_view(shown, start, len(rows), self.svc.settings.alert_default_bps), keyboard(buttons))

    async def _alert_action(self, update: Update, context: ContextTypes.DEFAULT_TYPE, action: str, sub_id: int) -> None:
        uid = self.uid(update)
        if action == "at":
            if not await self.svc.toggle_alert(uid, sub_id):
                raise UserError("This alert is no longer available to you.")
            await self._alerts_page(update, uid, 0, selected=sub_id)
        elif context.user_data is not None:
            if not await self.svc.alert_threshold_editable(uid, sub_id):
                raise UserError("This alert threshold is no longer available to you.")
            prompt = await update.effective_chat.send_message(
                "Reply to this message with a threshold, e.g. 12.5 PROS or 100 bps (1%).",
                reply_markup=ForceReply(),
            )
            context.user_data["alert_reply"] = (uid, sub_id, prompt.message_id)

    async def alert_reply(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.own_private_chat(update) or context.user_data is None:
            return
        message = update.effective_message
        pending = context.user_data.get("alert_reply")
        if not pending or message is None or message.reply_to_message is None or message.text is None:
            return
        uid, sub_id, message_id = pending
        if uid != self.uid(update) or message.reply_to_message.message_id != message_id:
            return
        saved = await self.svc.set_alert_threshold(uid, sub_id, message.text)
        context.user_data.pop("alert_reply", None)
        if not saved:
            raise UserError("This alert threshold is no longer available to you.")
        await send(update, Html("Alert threshold saved."))
        await self._alerts_page(update, uid, 0, selected=sub_id)

    async def stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.svc.delete_user(self.uid(update))
        if context.user_data is not None:
            context.user_data.clear()
        await send(update, Html("Your watchlist, wallets, manual pools and alert preferences have been deleted. "
                                "Send /start to begin again."))

    # ------------------------------------------------------------ callbacks

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if q is None:
            return
        await q.answer()
        if not self.own_private_chat(update):
            return
        data = q.data if isinstance(q.data, str) else ""
        delegators = DELEGATORS_CALLBACK_RE.fullmatch(data)
        if delegators:
            pending = context.user_data.get("delegators_page") if context.user_data is not None else None
            if not pending or pending[:2] != (self.uid(update), delegators[1]):
                raise UserError("This page has expired. Reopen /delegators.")
            await self._delegators_page(update, pending[2], delegators[1], int(delegators[2]))
            return
        alert = ALERT_CALLBACK_RE.fullmatch(data)
        if alert:
            sub_id = int(alert[2])
            if 0 < sub_id < 2**63:
                await self._alert_action(update, context, alert[1], sub_id)
            return
        m = CALLBACK_RE.fullmatch(data)
        if m is None:
            return
        kind, num = m.group(1), int(m.group(2))
        uid = self.uid(update)
        if kind == "ap":
            await self._alerts_page(update, uid, num)
            return
        if kind == "vl":
            query = context.user_data.get("vq") if context.user_data is not None else None
            await self._validators_page(update, query, num)
            return
        pool = await self.svc.pool_by_ref(num)
        if pool is None:
            await send(update, Html("That validator is no longer available."))
            return
        if kind == "v":
            await self._show_validator(update, pool["pool_id"], num)
        elif kind == "w+":
            await self._watch(update, uid, pool["pool_id"])
        elif kind == "w-":
            ok = await self.svc.unwatch(uid, pool["pool_id"])
            await send(update, Html("Removed from your watchlist." if ok else "That validator was not on your watchlist."))
        elif kind == "r":
            res = await self.svc.refresh_validator(uid, pool["pool_id"])
            if isinstance(res, str):
                await send(update, esc(res))
                return
            ctx = await self.svc.context()
            ctx.stale = False
            await send(update, views.validator_view(res, num, ctx, refreshed=True))
