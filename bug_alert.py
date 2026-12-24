"""Báo lỗi (bug) của bot về Telegram cho chủ bot: có chống spam, che token / key, không bao giờ làm hỏng vòng lặp gọi nó."""
from __future__ import annotations

import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from db import get_db_connection
from repository import get_radar_setting, set_radar_setting
from telegram_cleanup import track_sent

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECS = 3600
MAX_DETAIL_CHARS = 700
_SETTING_PREFIX = "bug_alert_last_"

_SECRET_PATTERNS = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]+"), "bot<TOKEN>"),
    (re.compile(r"AIza[A-Za-z0-9._-]+"), "<KEY>"),
    (re.compile(r"(?i)(api[_-]?key|token|password|secret)=([^&\s]+)"), r"\1=<ẨN>"),
)


def mask_secrets(text: str) -> str:
    """Che token Telegram, key Gemini và các cặp key=value nhạy cảm trước khi đưa vào tin báo lỗi."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def cooldown_secs() -> int:
    """Khoảng cách tối thiểu giữa 2 tin báo cùng một loại lỗi (env LAMQUET_BUG_ALERT_COOLDOWN_SECS, 0 = tắt báo lỗi)."""
    raw = os.getenv("LAMQUET_BUG_ALERT_COOLDOWN_SECS", "").strip()
    if not raw:
        return DEFAULT_COOLDOWN_SECS
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_COOLDOWN_SECS
    return max(0, min(n, 7 * 86400))


def format_bug_text(title: str, detail: str = "", now: datetime | None = None, ok: bool = False) -> str:
    now_vn = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=7)))
    safe_title = html.escape(mask_secrets(title).strip()[:200])
    head = "✅ <b>[LAMQUET] " if ok else "🐞 <b>[LAMQUET BUG] "
    lines = [f"{head}{safe_title}</b>"]
    detail = mask_secrets(detail).strip()
    if detail:
        if len(detail) > MAX_DETAIL_CHARS:
            detail = detail[:MAX_DETAIL_CHARS] + "…"
        lines.append(f"<code>{html.escape(detail)}</code>")
    lines.append(f"🕒 {now_vn.strftime('%d/%m %H:%M')} (giờ VN)")
    return "\n".join(lines)


def _due(db_path: Any, key: str, cooldown: int, now_ts: float) -> bool:
    conn = get_db_connection(db_path)
    try:
        try:
            last = float(get_radar_setting(conn, _SETTING_PREFIX + key, default="0"))
        except ValueError:
            last = 0.0
        return now_ts - last >= cooldown
    finally:
        conn.close()


def _mark(db_path: Any, key: str, now_ts: float) -> None:
    conn = get_db_connection(db_path)
    try:
        set_radar_setting(conn, _SETTING_PREFIX + key, str(now_ts))
    finally:
        conn.close()


async def send_bug_alert(
    bot: Any,
    db_path: Any,
    chat_ids: Iterable[int],
    key: str,
    title: str,
    detail: str = "",
    cooldown: int | None = None,
    now_ts: float | None = None,
    ok: bool = False,
) -> bool:
    """Gửi 1 tin báo lỗi cho các chat chủ bot, tối đa 1 tin / loại lỗi (key) / khoảng cooldown. Trả True nếu đã gửi.

    Cooldown lưu trong DB nên khởi động lại bot không gửi lại. Mọi lỗi bên trong đều được nuốt (chỉ ghi log).
    """
    try:
        cd = cooldown_secs() if cooldown is None else max(0, int(cooldown))
        if cd <= 0:
            return False
        now_ts = time.time() if now_ts is None else now_ts
        chats = [int(c) for c in chat_ids if c]
        if not chats or not _due(db_path, key, cd, now_ts):
            return False
        text = format_bug_text(title, detail, ok=ok)
        sent_any = False
        for chat_id in chats:
            try:
                msg = await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
                track_sent(db_path, chat_id, msg, "bug")
                sent_any = True
            except Exception as err:  # chat chặn bot, mất mạng...: bỏ qua chat đó
                logger.warning(f"Không gửi được tin báo lỗi tới {chat_id}: {mask_secrets(str(err))}")
        if sent_any:
            _mark(db_path, key, now_ts)
        return sent_any
    except Exception as err:
        logger.warning(f"send_bug_alert lỗi: {mask_secrets(str(err))}")
        return False
