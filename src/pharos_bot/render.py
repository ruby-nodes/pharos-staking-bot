"""The single HTML rendering boundary. Every dynamic value passes through `h()`/`esc()` exactly once."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime

TG_LIMIT = 4096
WEI = 10**18
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
UNAVAILABLE = "unavailable"


class Html(str):
    """A string that is already safe HTML."""


def esc(value: object) -> Html:
    if isinstance(value, Html):
        return value
    return Html(html.escape(str(value), quote=True))


def h(template: str, *args: object, **kwargs: object) -> Html:
    """Format a trusted template, escaping every argument that is not already Html."""
    return Html(template.format(*(esc(a) for a in args), **{k: esc(v) for k, v in kwargs.items()}))


def join(parts: list[Html], sep: str = "\n") -> Html:
    return Html(sep.join(esc(p) for p in parts))


def untrusted(value: str | None, max_len: int = 64) -> Html:
    """Contract-decoded strings: strip control characters, truncate, escape, and keep them out of links."""
    if value is None:
        return Html(UNAVAILABLE)
    clean = _CONTROL.sub("", value).strip()
    if not clean:
        return Html("<i>(empty)</i>")
    if len(clean) > max_len:
        clean = clean[: max_len - 1] + "…"
    return h("<code>{}</code>", clean)


def fmt_wei(value: int | None, symbol: str = "PROS", max_frac: int = 6) -> str:
    if value is None:
        return UNAVAILABLE
    if value < 0:
        raise ValueError("negative amount")
    whole, frac = divmod(value, WEI)
    frac_s = f"{frac:018d}"[:max_frac].rstrip("0")
    if value and whole == 0 and not frac_s:
        return f"<0.{'0' * (max_frac - 1)}1 {symbol}"
    body = f"{whole:,}" + (f".{frac_s}" if frac_s else "")
    return f"{body} {symbol}"


def fmt_rate(rate: int | None, scale: int | None) -> str:
    if rate is None or not scale:
        return UNAVAILABLE
    hundredths = rate * 10_000 // scale
    return f"{hundredths // 100}.{hundredths % 100:02d}%"


def short_hex(raw: bytes | None, n: int = 8) -> str:
    if raw is None:
        return UNAVAILABLE
    hx = raw.hex()
    return f"0x{hx[:n]}…{hx[-4:]}"


def full_hex(raw: bytes | None) -> str:
    return UNAVAILABLE if raw is None else "0x" + raw.hex()


def fmt_time(t: datetime | None) -> str:
    if t is None:
        return UNAVAILABLE
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def ago(t: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    secs = int((now - t).total_seconds())
    if secs < 0:
        return "in the future"
    if secs < 60:
        return "just now"
    mins = secs // 60
    if mins < 120:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours} h ago"
    return f"{hours // 24} d ago"


def as_of(block: int | None, t: datetime | None, now: datetime | None = None) -> Html:
    if block is None or t is None:
        return Html("<i>as of: unavailable</i>")
    return h("<i>as of block {} · {} ({})</i>", f"{block:,}", fmt_time(t), ago(t, now))


@dataclass(frozen=True)
class Rendered:
    html: str
    plain: str


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def paginate(body: Html, limit: int = TG_LIMIT) -> list[Rendered]:
    """Split on line boundaries so that no message exceeds the Telegram limit."""
    pages: list[str] = []
    cur = ""
    for line in str(body).split("\n"):
        while len(line) > limit:
            pages.append(cur) if cur else None
            cur = ""
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            pages.append(line[:cut])
            line = line[cut:]
        candidate = f"{cur}\n{line}" if cur else line
        if len(candidate) > limit:
            pages.append(cur)
            cur = line
        else:
            cur = candidate
    if cur or not pages:
        pages.append(cur)
    return [Rendered(p, to_plain(p)) for p in pages]
