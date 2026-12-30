"""Module Radar chuyên sâu: Quét toan bộ (FULL) các lô bật lửa có lượt bid kết thúc hôm nay trên Yahoo Auctions."""
from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Any

import httpx

from config import load_config
from db import get_db_connection
from parser import count_listed_brands, extract_actual_lighter_count, fetch_yahoo_auction_info, verify_yahoo_lighter_lot
from repository import save_lot_audit_log

logger = logging.getLogger(__name__)

# Regex loại trừ hàng không phải bật lửa (IQOS, vape, quần áo, rượu, đồng hồ, kính, trang sức, túi xách...)
_NON_LIGHTER_EXCLUDE_RE = re.compile(
    r"(アイコス|iqos|iluma|イルマ|glo|グロー|ploom|プルーム|ベイプ|vape|電子タバコ|電子たばこ|加熱式タバコ|加熱式|ポッド|relx|"
    r"ドクターベイプ|dr\.vape|myblu|juul|シーシャ|shisha|リキッド|ニコチン|アトマイザー|"
    r"靴下|ソックス|時計|ウォッチ|腕時計|バッグ|財布|コインケース|小銭入れ|名刺入れ|カードケース|パスケース|マネークリップ|"
    r"ネクタイ|カフス|タイピン|タイバー|香水|フレグランス|洋酒|古酒|ウイスキー|ブランデー|"
    r"万年筆|ボールペン|ペン先|シャツ|ジャケット|コート|シューズ|ベルト|マフラー|スカーフ|ハンカチ|スーツ|"
    # 'リング' (nhẫn) không được khớp nhầm 'スターリング' (bạc sterling), 'Oリング/オーリング' (gioăng), 'スプリング' (lò xo)
    r"メガネ|眼鏡|サングラス|めがね|(?<!スター)(?<!オー)(?<![OoＯｏ])(?<!スプ)リング|指輪|ネックレス|ブレスレット|ペンダント|ピアス|イヤリング|ブローチ|"
    r"キーリング|キーケース|キーホルダー|灰皿|アッシュトレイ|シガーカッター|葉巻カッター|熱収縮チューブ|ハンダ|配線修理|ガスボンベ|フリントのみ|替え芯のみ)",
    re.IGNORECASE,
)

# Nhóm loại trừ tuyệt đối: thuốc lá điện tử / thuốc lá nung nóng, chỉ bán đá lửa / bấc (loại kể cả khi tiêu đề có chữ ライター)
_HARD_NON_LIGHTER_RE = re.compile(
    r"(アイコス|iqos|iluma|イルマ|glo|グロー|ploom|プルーム|ベイプ|vape|電子タバコ|電子たばこ|加熱式タバコ|加熱式|ポッド|relx|"
    r"ドクターベイプ|dr\.vape|myblu|juul|シーシャ|shisha|リキッド|ニコチン|アトマイザー|フリントのみ|替え芯のみ|"
    r"洋書|写真集|フィールドガイド|ガイドブック|図鑑)",
    re.IGNORECASE,
)


def _is_non_lighter_title(title: str) -> bool:
    """Tiêu đề thuộc hàng không phải bật lửa?

    - Thuốc lá điện tử / chỉ bán đá lửa, bấc: luôn loại.
    - Từ chỉ món khác (đồng hồ, gạt tàn, bút, bình gas...): chỉ loại khi tiêu đề KHÔNG có chữ ライター thật
      (không tính 'ライター用'), vì lô bật lửa hay ghi kèm món phụ, ví dụ 'ZIPPO 4点まとめ ... 懐中時計 ... オイルライター'.
    """
    if not title:
        return False
    if _HARD_NON_LIGHTER_RE.search(title):
        return True
    if _NON_LIGHTER_EXCLUDE_RE.search(title):
        return not re.search(r"ライター(?!用)", title)
    return False

# Regex chỉ báo bật lửa / phụ kiện châm lửa hoặc các nhãn hiệu bật lửa danh tiếng
_LIGHTER_INDICATOR_RE = re.compile(
    r"(ライター|zippo|ジッポ|dupont|デュポン|dunhill|ダンヒル|cartier|カルティエ|ronson|ロンソン|maruman|マルマン|オイル|ガス|喫煙|着火|火花|パイプ)",
    re.IGNORECASE,
)

# Regex nhận diện dấu hiệu bán theo lô / nhiều cây
_LOT_KEYWORDS_RE = re.compile(
    r"(まとめ(?:売り)?|大量|セット|アソート|ジャンク|\d+\s*(?:点|本|個|台)|詰め合わせ|詰合せ|遺品整理|遺品|蔵出し|蔵出|引き取り品|引取品|実家|ガラクタ|当時物|旧家|"
    r"複数(?!出品)|多数(?!出品)|色々|いろいろ|一括)",
    re.IGNORECASE,
)

# Regex loại trừ nếu chỉ là 1 cây đơn chiếc
_SINGLE_ITEM_EXCLUDE_RE = re.compile(r"(\b1点のみ\b|単品|単体|1本のみ)", re.IGNORECASE)

# Regex chỉ bán phụ kiện, vỏ hộp rỗng, linh kiện/ruột
_ACCESSORY_ONLY_TITLE_RE = re.compile(
    r"(?:^|[\s/・_])(?:箱のみ|ケースのみ|空箱|元箱のみ|木箱のみ|インサイドユニット|インナーユニット|ユニットのみ|部品のみ|パーツのみ|フリントのみ|発火石のみ|替え芯のみ|ガスボンベのみ|ガス缶のみ)(?:$|[\s/・_])"
    r"|(?:空箱|ケースのみ|箱のみ|インサイドユニット)\s*\d+\s*(?:個|点|個まとめ|点セット)",
    re.IGNORECASE,
)

# Regex bán chọn món, giá từng cây
_PER_PIECE_CHOICE_TITLE_RE = re.compile(
    r"(?:どれか1つ|どれか1点|お選び(?:ください|頂|願)?|1つお選び|ご希望の(?:番号|品|種類|カラー|ものを)|好きなものを|"
    r"(?:各1個|各1本|各1点|1個|1本|1点|単品)(?:あたり)?(?:の)?(?:価格|値段|金額|お値段)|単品価格)",
    re.IGNORECASE,
)

# Danh mục truy vấn quét sâu toàn bộ danh mục lô bật lửa Yahoo Auctions
LOT_SEARCH_QUERIES = [
    # Bật lửa nói chung & từ khóa bán gom
    "ライター まとめ売り",
    "ライター まとめて",
    "ライター 大量",
    "ライター セット",
    "ライター 大量まとめ",
    "ライター ジャンク まとめ",
    # Dòng bật lửa
    "オイルライター まとめ",
    "ガスライター まとめ",
    "オイルライター セット",
    "ガスライター セット",
    # Các thương hiệu danh tiếng
    "ZIPPO まとめ",
    "ジッポ まとめ",
    "ジッポー セット",
    "デュポン まとめ",
    "ダンヒル ライター セット",
    "ダンヒル まとめ",
    "カルティエ ライター まとめ",
    "カルティエ まとめ",
    "ロンソン まとめ",
    # Dấu hiệu số lượng cụ thể
    "ライター 2個",
    "ライター 3個",
    "ライター 5本",
    "ライター 10点",
    "ライター 複数",
    "ライター 着火未確認 まとめ",
    "ライター 現状品 まとめて",
    # Săn hàng Di vật dọn nhà / Dọn kho cổ gia truyền (Hidden Gems)
    "遺品整理 ライター",
    "蔵出し ライター",
    "引き取り品 ライター",
    "実家 片付け ライター",
    "ガラクタ ライター まとめて",
    "当時物 ライター セット",
    "喫煙具 大量 放出",
    # Lô rất nhiều món nhưng chưa ai bid
    "ライター 多数",
    "ZIPPO 大量",
]


def is_lot_title(title: str) -> bool:
    """Kiểm tra chính xác tiêu đề có phải là LÔ BẬT LỬA hay không (100% precision)."""
    if not title:
        return False
    title_clean = title.strip()

    # 1. Loại trừ hàng phụ kiện, trang sức, rượu, đồng hồ, tất vớ
    if _is_non_lighter_title(title_clean):
        return False

    # 2. Loại trừ nếu chỉ bán hộp rỗng hoặc linh kiện/ruột
    if _ACCESSORY_ONLY_TITLE_RE.search(title_clean) and not any(k in title_clean for k in ["ライター", "オイルライター", "ガスライター"]):
        return False

    # 3. Loại trừ nếu bán chọn món hoặc giá tính theo từng cây
    if _PER_PIECE_CHOICE_TITLE_RE.search(title_clean):
        return False

    # 4. Loại trừ nếu người bán ghi rõ là bán 1 cây lẻ (trừ khi có từ まとめ/大量 đi kèm)
    if _SINGLE_ITEM_EXCLUDE_RE.search(title_clean) and "まとめ" not in title_clean and "大量" not in title_clean:
        return False

    # 5. Loại trừ bản giới hạn số lượng (ví dụ: 1000個限定, 限定1000個) nếu không có từ khóa lot thực sự
    if re.search(r"(?:限定\s*\d+\s*(?:個|本|点)|(?:\d+)\s*個限定)", title_clean) and not any(k in title_clean for k in ["まとめ", "大量", "詰め合わせ", "本まとめ"]):
        return False

    # 6. Bắt buộc phải có chỉ báo bật lửa (ライター, zippo, gas, dầu, v.v.)
    if not _LIGHTER_INDICATOR_RE.search(title_clean):
        return False

    # 7. Bắt buộc phải có từ khóa lô (まとめ, セット, 大量, 10点, v.v.)
    return bool(_LOT_KEYWORDS_RE.search(title_clean))




# ---------------------------------------------------------------------------
# Lô NHIỀU MÓN chưa ai bid: vẫn báo về Telegram (người dùng chủ yếu bid lô)
# ---------------------------------------------------------------------------
DEFAULT_ZERO_BID_MIN_ITEMS = 5  # lô chưa ai bid phải có từ ngần này món trở lên mới báo (0 = tắt)

# Hàng tiêu dùng / bật lửa dùng một lần bán sỉ: không phải lô bật lửa sưu tầm
_ZERO_BID_NOISE_RE = re.compile(
    r"(使い捨て|使い切り|使いきり|ディスポ|点火棒|チャッカマン|ライテック|(?<![A-Za-z])BIC(?![a-z])|ビック|"
    r"大缶|小缶|\d+\s*ml|ミリリットル|ガスフューエル|フューエル|ボンベ|ガス缶|フリント|発火石|着火石|替え?芯|インサイドユニット|"
    r"ウィック|ガス注入|オイル缶|純正オイル|ジッポーオイル|ライター専用|ライター用|"
    # Đồ thay thế bán theo gói 5-9 cái và bật lửa nhựa CR (hạ ngưỡng xuống 5 món thì các gói này lọt vào)
    r"交換用|コットン|フェルト|ヒンジ|ヤスリ|やすり|ピン抜き|タイメリー|"
    r"ウイック|揮発防止|メンテナンス(?:SET|セット|キット)|ガスケット|ビデオテープ|VHS)",
    re.IGNORECASE,
)
# Người bán ghi "nhiều" mà không ghi số món
_ZERO_BID_MANY_RE = re.compile(r"(?:大量(?!出品)|多数(?!出品)|山盛|数十|数百)")


def zero_bid_min_items() -> int:
    """Số món tối thiểu của lô chưa ai bid (env LAMQUET_ZERO_BID_MIN_ITEMS, mặc định 5, 0 = tắt)."""
    raw = os.getenv("LAMQUET_ZERO_BID_MIN_ITEMS", "").strip()
    if not raw:
        return DEFAULT_ZERO_BID_MIN_ITEMS
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_ZERO_BID_MIN_ITEMS
    return max(0, min(n, 1000))


def _title_says_many(text: str) -> bool:
    if _ZERO_BID_MANY_RE.search(text):
        return True
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:kg|キロ)", text, re.IGNORECASE):
        if float(m.group(1)) >= 2:
            return True
    for m in re.finditer(r"(\d+)\s*山", text):
        if int(m.group(1)) >= 5:
            return True
    return False


def zero_bid_bulk_quantity_ok(title: str, count: int | None = None) -> bool:
    """Lô chưa ai bid có đủ NHIỀU MÓN để báo không?

    - Loại bật lửa dùng một lần, dầu / gas / đá lửa và các hàng tiêu dùng.
    - Có số món (từ tiêu đề): phải >= zero_bid_min_items().
    - Không có số món: tiêu đề phải ghi rõ nhiều (大量, 多数, từ 2 kg, từ 5 山...), hoặc liệt kê số hãng
      bật lửa khác nhau đạt ngưỡng (mỗi hãng ít nhất 1 cây).
    """
    min_items = zero_bid_min_items()
    if min_items <= 0:
        return False
    text = unicodedata.normalize("NFKC", title or "")
    if not text.strip() or _ZERO_BID_NOISE_RE.search(text):
        return False
    if count is None:
        count, _, _ = extract_actual_lighter_count(text, "")
    if count is not None:
        return count >= min_items
    return _title_says_many(text) or count_listed_brands(text) >= min_items


DEFAULT_ZERO_BID_MAX_VND = 4_000_000


def zero_bid_max_vnd() -> int:
    """Giá tối đa (đồng) của lô chưa ai bid còn được báo (env LAMQUET_ZERO_BID_MAX_VND, mặc định 4.000.000, 0 = không giới hạn)."""
    raw = os.getenv("LAMQUET_ZERO_BID_MAX_VND", "").strip()
    if not raw:
        return DEFAULT_ZERO_BID_MAX_VND
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_ZERO_BID_MAX_VND
    return max(0, n)


def zero_bid_price_too_high(lot: dict[str, Any], rate: int = 165) -> bool:
    """Lô chưa ai bid mà giá (quy ra đồng theo tỷ giá của bot) vượt trần thì không gửi.

    Chỉ áp cho lô chưa ai bid (cờ zero_bid_bulk); lô đã có bid không bị chặn theo giá.
    Đúng bằng trần thì vẫn gửi, chỉ "trên" trần mới bỏ.
    """
    if not lot.get("zero_bid_bulk"):
        return False
    cap = zero_bid_max_vnd()
    if cap <= 0:
        return False
    effective_rate = rate if rate and rate > 0 else 165
    try:
        price = int(lot.get("price_jpy") or 0)
    except (TypeError, ValueError):
        return False
    return round(price * effective_rate) > cap


# ---------------------------------------------------------------------------
# Chặn cứng một số phiên (người dùng bảo không cần nữa) + nhớ lô đã gửi lâu (xem repository.seen_lots_retention_days)
# ---------------------------------------------------------------------------
DEFAULT_BLOCKED_AUCTION_IDS = frozenset({"t1087067721", "v1186525765", "t1205573712"})


def blocked_auction_ids() -> set[str]:
    """Mã phiên không bao giờ gửi: danh sách mặc định + env LAMQUET_BLOCK_AUCTION_IDS (cách nhau dấu phẩy / khoảng trắng)."""
    raw = os.getenv("LAMQUET_BLOCK_AUCTION_IDS", "")
    extra = {x.strip() for x in re.split(r"[,\s;]+", raw) if x.strip()}
    return set(DEFAULT_BLOCKED_AUCTION_IDS) | extra


def is_blocked_auction(auction_id: Any) -> bool:
    return str(auction_id or "").strip() in blocked_auction_ids()


# ---------------------------------------------------------------------------
# Lô PHỤ KIỆN quẹt (hộp, vỏ, ruột, đá lửa, bấc...): gửi khi có từ N món trở lên, kèm nhãn riêng
# ---------------------------------------------------------------------------
DEFAULT_ACCESSORY_MIN_ITEMS = 5

_ACC_LIGHTER_WORLD_RE = re.compile(
    r"(ライター|zippo|ジッポ|dunhill|ダンヒル|dupont|デュポン|ronson|ロンソン|maruman|マルマン|cartier|カルティエ|喫煙具)",
    re.IGNORECASE,
)
# Chỉ lấy phụ kiện dạng vỏ / hộp / ruột / linh kiện. Đồ tiêu hao bán lẻ (đá lửa, bấc, dầu, gas) KHÔNG lấy:
# đo 29/12/2026 chúng chiếm ~50 phiên/ngày, toàn gói mới vài trăm yên (xem LAMQUET_ACCESSORY_MIN_ITEMS để tắt cả đường này)
_ACC_NOUN_RE = re.compile(
    r"(ケース|カバー|ポーチ|空箱|空き箱|元箱|化粧箱|ギフトボックス|ボックス|箱|インサイドユニット|インナーユニット|インナー|ユニット|"
    r"部品|パーツ|オーリング|Oリング|スタンド|ホルダー)"
)
# Không lấy: bật lửa dùng một lần, dầu / gas (chất lỏng, bình, lon), vape
_ACC_NOISE_RE = re.compile(
    r"(使い捨て|使い切り|使いきり|ディスポ|点火棒|チャッカマン|ライテック|(?<![A-Za-z])BIC(?![a-z])|ビック|"
    r"大缶|小缶|\d+\s*ml|ミリリットル|ガスフューエル|フューエル|ボンベ|ガス缶|オイル缶|純正オイル|ジッポーオイル|ライターオイル|"
    r"ガス注入|リキッド|ガスのみ|オイルのみ|フリント|発火石|着火石|替え?芯|ウィック|ウイック|専用ガス)",
    re.IGNORECASE,
)


# Tiêu đề phụ kiện thuần (ví dụ 'ダンヒルライター ガス漏れ修理用オーリング30個', 'ZIPPO 10個 空ギフトケース'): đi đường phụ kiện,
# trừ khi người bán ghi gom nhiều bật lửa (まとめ / 大量 / 多数)
_ACC_PURE_RE = re.compile(r"(オーリング|Oリング|空箱|空き箱|空ギフト|空ケース|ユニットのみ|ケースのみ|箱のみ|部品|パーツ|修理用|交換用)")
_ACC_LOTWORD_RE = re.compile(r"(まとめ|大量|多数)")


def accessory_min_items() -> int:
    """Số món tối thiểu của lô phụ kiện (env LAMQUET_ACCESSORY_MIN_ITEMS, mặc định 5, 0 = tắt)."""
    raw = os.getenv("LAMQUET_ACCESSORY_MIN_ITEMS", "").strip()
    if not raw:
        return DEFAULT_ACCESSORY_MIN_ITEMS
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_ACCESSORY_MIN_ITEMS
    return max(0, min(n, 1000))


def _accessory_count(text: str) -> int | None:
    """Số món lớn nhất ghi trong tiêu đề (bỏ năm, bản giới hạn); None nếu không ghi số."""
    t = re.sub(r"(?:限定\s*\d+\s*(?:個|本|点|丁|台|セット)|\d+\s*(?:個|本|点|丁|台|セット)?\s*限定)", " ", text)
    t = re.sub(r"\b(?:19|20)\d\d\b", " ", t)
    # 本 trong từ khác (本体, 本州...) và mã hàng (P058, Q102, 362-0034) không phải số món
    t = re.sub(r"本(?:州|体|日|物|革|当|店|人|場|気|格|来|数|命|番|社|国|土|館|部|編|誌|文)", " ", t)
    t = re.sub(r"\b[A-Za-z]{1,3}\d{2,}\b(?!\s*(?:個|本|点|丁|台|セット))", " ", t)
    t = re.sub(r"[A-Za-z]*\d+-\d+(?:-\d+)*", " ", t)
    nums = [int(x) for x in re.findall(r"(\d+)\s*(?:個|点|本|枚|粒|組|セット|ピース|pcs|入)", t, re.IGNORECASE)]
    nums = [n for n in nums if 2 <= n <= 500]
    return max(nums) if nums else None


def accessory_lot_match(title: str) -> dict[str, Any] | None:
    """Tiêu đề là LÔ PHỤ KIỆN quẹt (từ accessory_min_items() món trở lên)? Trả {'count': số món hoặc None}, không phải thì None.

    Phải có chữ thuộc thế giới bật lửa + một món phụ kiện; không phải dầu / gas / dùng một lần / vape / hàng thời trang.
    Có số món thì số đó phải đạt ngưỡng; không có số thì tiêu đề phải ghi rõ nhiều (大量, 多数, từ 2 kg...).
    """
    min_items = accessory_min_items()
    if min_items <= 0 or not title:
        return None
    text = unicodedata.normalize("NFKC", title)
    if not _ACC_LIGHTER_WORLD_RE.search(text) or not _ACC_NOUN_RE.search(text):
        return None
    if _ACC_NOISE_RE.search(text) or _HARD_NON_LIGHTER_RE.search(text) or _is_non_lighter_title(text):
        return None
    cnt = _accessory_count(text)
    if cnt is not None:
        return {"count": cnt} if cnt >= min_items else None
    return {"count": None} if _title_says_many(text) else None


def lot_alert_header(lot_icon: str, lot_tag: str, zero_bid: bool = False, accessory: bool = False) -> str:
    """Dòng tiêu đề tin báo lô mới trên Telegram."""
    if accessory:
        if zero_bid:
            return f"{lot_icon} <b>[YAHOO RADAR] {lot_tag} LÔ PHỤ KIỆN QUẸT, CHƯA AI BID</b>"
        return f"{lot_icon} <b>[YAHOO RADAR] {lot_tag} PHÁT HIỆN LÔ PHỤ KIỆN QUẸT</b>"
    if zero_bid:
        return f"{lot_icon} <b>[YAHOO RADAR] {lot_tag} LÔ NHIỀU MÓN, CHƯA AI BID</b>"
    return f"{lot_icon} <b>[YAHOO RADAR] {lot_tag} PHÁT HIỆN LÔ MỚI</b>"


def zero_bid_note(lot: dict[str, Any]) -> str:
    """Dòng chú thích số món cho lô chưa ai bid (rỗng với lô đã có bid)."""
    if not lot.get("zero_bid_bulk"):
        return ""
    cnt = lot.get("lighter_count")
    if cnt:
        return f"🧺 Khoảng <b>{cnt} món</b> trong lô, chưa ai bid\n"
    return "🧺 Người bán ghi <b>nhiều món</b> (chưa rõ số lượng), chưa ai bid\n"


def is_ending_today(endtime_val: str | int, now_utc: datetime | None = None) -> tuple[bool, str, int]:
    """Kiểm tra xem thời điểm kết thúc có nằm trong ngày HÔM NAY (JST UTC+9) không.
    
    Hỗ trợ cả UNIX timestamp (int/str) và chuỗi ngày 'YYYY-MM-DD HH:MM:SS'.
    Trả về: (is_today, formatted_remaining, remaining_minutes)
    """
    if not endtime_val:
        return False, "", -1

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    jst = timezone(timedelta(hours=9))
    now_jst = now_utc.astimezone(jst)
    now_ts = int(now_utc.timestamp())

    end_of_today_jst = now_jst.replace(hour=23, minute=59, second=59, microsecond=999999)
    end_of_today_ts = int(end_of_today_jst.timestamp())

    # Trường hợp 1: UNIX timestamp số nguyên (rất chính xác từ data-auction-endtime)
    if isinstance(endtime_val, (int, float)) or (isinstance(endtime_val, str) and endtime_val.isdigit() and len(endtime_val) >= 9):
        end_ts = int(endtime_val)
        if end_ts <= now_ts:
            return False, "Đã hết giờ", -1
        if end_ts > end_of_today_ts:
            end_dt = datetime.fromtimestamp(end_ts, tz=jst)
            return False, f"Ngày mai ({end_dt.strftime('%d/%m')})", -1

        remain_secs = end_ts - now_ts
        total_mins = remain_secs // 60
        h = total_mins // 60
        m = total_mins % 60
        remain_text = f"còn {h}h{m:02d}m" if h > 0 else f"còn {m} phút"
        return True, remain_text, total_mins

    # Trường hợp 2: ISO 8601 string (ví dụ: "2026-09-14T22:05:07+09:00") hoặc chuỗi ngày
    str_val = str(endtime_val).strip()
    end_dt = None
    try:
        iso_dt = datetime.fromisoformat(str_val)
        if iso_dt.tzinfo is None:
            end_dt = iso_dt.replace(tzinfo=jst)
        else:
            end_dt = iso_dt.astimezone(jst)
    except Exception:
        pass

    if not end_dt:
        clean_str = str_val.replace("/", "-").split(".")[0]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                naive_dt = datetime.strptime(clean_str, fmt)
                end_dt = naive_dt.replace(tzinfo=jst)
                break
            except ValueError:
                continue

    if not end_dt:
        return False, "", -1

    if end_dt <= now_jst:
        return False, "Đã hết giờ", -1

    if end_dt.date() != now_jst.date():
        return False, f"Ngày mai ({end_dt.strftime('%d/%m')})", -1

    delta = end_dt - now_jst
    total_mins = int(delta.total_seconds() // 60)
    h = total_mins // 60
    m = total_mins % 60
    remain_text = f"còn {h}h{m:02d}m" if h > 0 else f"còn {m} phút"
    return True, remain_text, total_mins


# Yahoo hay trả 500 "trang không hiển thị" cho cả một IP trong vài chục phút (đo 08/12/2026 trên VPS: cứ 1 lượt quét
# xong thì 2 lượt sau đó 38/38 request bị 500). Gặp liên tiếp thì tạm nghỉ thay vì bắn tiếp hàng chục request vô ích.
YAHOO_FAIL_STREAK_LIMIT = 4
YAHOO_PAUSE_SECS = 300.0
_YAHOO_FAIL_STREAK = 0
_YAHOO_PAUSE_UNTIL = 0.0
_YAHOO_LAST_OK = time.time()  # lần cuối Yahoo trả 200 (lúc khởi động coi như vừa ổn, tránh báo lỗi oan)


def yahoo_down_minutes() -> float:
    """Số phút kể từ lần cuối Yahoo trả dữ liệu (200)."""
    return max(0.0, (time.time() - _YAHOO_LAST_OK) / 60.0)


def yahoo_paused() -> bool:
    return time.monotonic() < _YAHOO_PAUSE_UNTIL


def _yahoo_note_status(status: int, counts: bool) -> None:
    """Ghi nhận kết quả 1 request: 200 xoá chuỗi lỗi; 5xx ở trang đầu / từ khoá đủ 4 lần liên tiếp thì nghỉ 5 phút.

    Trang sâu của lượt quét bid (b >= 101) trả 500 khi hết dữ liệu là bình thường nên không tính (counts=False).
    """
    global _YAHOO_FAIL_STREAK, _YAHOO_PAUSE_UNTIL, _YAHOO_LAST_OK
    if status == 200:
        _YAHOO_FAIL_STREAK = 0
        _YAHOO_LAST_OK = time.time()
        return
    if status >= 500 and counts:
        _YAHOO_FAIL_STREAK += 1
        if _YAHOO_FAIL_STREAK >= YAHOO_FAIL_STREAK_LIMIT:
            _YAHOO_FAIL_STREAK = 0
            _YAHOO_PAUSE_UNTIL = time.monotonic() + YAHOO_PAUSE_SECS
            logger.warning(f"Yahoo trả 5xx liên tiếp {YAHOO_FAIL_STREAK_LIMIT} lần (nghi bị giới hạn IP), tạm nghỉ {int(YAHOO_PAUSE_SECS)} giây")


# Giá trị category_id đặc biệt: tìm từ khoá trên toàn sàn Yahoo, không khoá danh mục bật lửa
SITEWIDE_CATEGORY = "all"


def build_yahoo_search_url(query: str, category_id: str, offset: int, limit: int, sort_key: str, sort_order: str) -> str:
    """Dựng thẳng URL chuẩn của Yahoo (không qua chuyển hướng 301/308) để mỗi trang chỉ tốn 1 request.

    Từ khoá: /search/search/<từ khoá>/<danh mục>?exflg=1[&b=..]&n=..&s1=..&o1=..  (b bỏ khi = 1, đúng như Yahoo tự chuyển)
    Danh mục: /category/list/<danh mục>?b=..&n=..&s1=..&o1=..  (không có dấu / cuối)
    Toàn sàn (category_id = SITEWIDE_CATEGORY): /search/search?p=<từ khoá>&...  (không khoá danh mục)
    """
    if query and category_id == SITEWIDE_CATEGORY:
        return f"https://auctions.yahoo.co.jp/search/search?p={urllib.parse.quote(query, safe='')}&exflg=1&b={offset}&n={limit}&s1={sort_key}&o1={sort_order}"
    if query:
        path = f"https://auctions.yahoo.co.jp/search/search/{urllib.parse.quote(query, safe='')}/{category_id}"
        b_part = f"&b={offset}" if offset > 1 else ""
        return f"{path}?exflg=1{b_part}&n={limit}&s1={sort_key}&o1={sort_order}"
    return f"https://auctions.yahoo.co.jp/category/list/{category_id}?b={offset}&n={limit}&s1={sort_key}&o1={sort_order}"


async def fetch_yahoo_search_full_blocks(
    query: str = "",
    limit: int = 100,
    category_id: int | str = "",
    offset: int = 1,
    sort_key: str = "end",
    sort_order: str = "a",
) -> list[dict[str, Any]]:
    """Gửi request tìm kiếm trên Yahoo Auctions và trích xuất TOÀN BỘ (lên đến 100 sản phẩm) từ HTML blocks và pageData.

    Khóa chặt danh mục bật lửa đồ cổ/sưu tầm: 26138 (アンティーク、コレクション > 雑貨 > 喫煙グッズ > ライター).
    offset/sort_key/sort_order: lật trang (b=1, 101, 201...) và kiểu sắp xếp (mặc định s1=end&o1=a = sắp hết giờ trước).
    """
    LIGHTER_ROOT_CAT = "26138"
    target_cat = str(category_id).strip() if category_id else LIGHTER_ROOT_CAT
    b_offset = max(1, int(offset or 1))

    # Khoá trong danh mục target_cat (mặc định 26138; chỉ SITEWIDE_CATEGORY mới tìm toàn sàn) và dựng thẳng URL chuẩn của Yahoo, khỏi qua chuyển hướng
    url = build_yahoo_search_url(query, target_cat, b_offset, limit, sort_key, sort_order)
    if yahoo_paused():
        return []  # Yahoo đang chặn IP: nghỉ, khỏi bắn thêm request

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    }

    items: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            _yahoo_note_status(resp.status_code, bool(query) or b_offset <= 1)
            if resp.status_code != 200:
                logger.warning(f"Yahoo search status {resp.status_code} for: {query or category_id}")
                return []

            html = resp.text

            # 1. Trích xuất từ thẻ dữ liệu JSON chuẩn __NEXT_DATA__ (Next.js SSR mới của Yahoo Auctions)
            m_next = re.search(r'<script id="__NEXT_DATA__"[^>]*>([^<]+)</script>', html)
            if m_next:
                try:
                    data = json.loads(m_next.group(1))
                    listing = (
                        data.get("props", {})
                        .get("pageProps", {})
                        .get("initialState", {})
                        .get("search", {})
                        .get("items", {})
                        .get("listing", {})
                    )
                    raw_items = listing.get("items", [])
                    for it in raw_items:
                        aid = str(it.get("auctionId") or "").strip()
                        title = str(it.get("title") or "").strip()
                        price = int(it.get("price") or 0)
                        bids = int(it.get("bidCount") or 0)
                        endtime_raw = str(it.get("endTime") or "").strip()
                        img_url = str(it.get("imageUrl") or "").strip()
                        # Phí ship nội địa Nhật: chỉ lấy khi miễn phí (0) hoặc phí cố định (SINGLE/QUANTITY).
                        # Phí theo tỉnh / kích thước / theo giá chốt (AMOUNT) / trả sau (着払い, 落札後) -> None để không báo sai.
                        ship_fee = None
                        if it.get("isFreeShipping"):
                            ship_fee = 0
                        elif it.get("hasShippingFee") and str(it.get("currentPriceShippingFeeType") or "").upper() in ("SINGLE", "QUANTITY"):
                            try:
                                fee_val = int(it.get("currentPriceShippingFee") or 0)
                                ship_fee = fee_val if fee_val > 0 else None
                            except (TypeError, ValueError):
                                ship_fee = None
                        if aid and title and not any(x["auction_id"] == aid for x in items):
                            items.append({
                                "auction_id": aid,
                                "title": title,
                                "price_jpy": price,
                                "bids": bids,
                                "end_time": endtime_raw,
                                "url": f"https://auctions.yahoo.co.jp/jp/auction/{aid}",
                                "image_url": img_url,
                                "shipping_fee_jpy": ship_fee,
                            })
                except Exception as json_err:
                    logger.debug(f"Không thể parse __NEXT_DATA__: {json_err}")

            # 2. Fallback nếu không có __NEXT_DATA__: Trích xuất từ các thẻ <li class="Product"> trong HTML cũ
            if not items:
                blocks = re.findall(r'<li class="Product[^>]*>(.*?)</li>', html, re.DOTALL)
                for b in blocks:
                    m_id = re.search(r'data-auction-id="([^"]+)"', b)
                    if not m_id:
                        continue
                    aid = m_id.group(1).strip()

                    m_title = re.search(r'data-auction-title="([^"]+)"', b)
                    if not m_title:
                        m_title = re.search(r'class="Product__titleLink[^"]*"[^>]*title="([^"]*)"', b)
                    title = m_title.group(1).strip() if m_title else ""

                    m_price = re.search(r'data-auction-price="(\d+)"', b)
                    price = int(m_price.group(1)) if m_price else 0

                    m_end = re.search(r'data-auction-endtime="(\d+)"', b)
                    endtime_raw = m_end.group(1) if m_end else ""

                    m_bids = re.search(r'class="Product__bid"[^>]*>(\d+)<', b)
                    bids = int(m_bids.group(1)) if m_bids else 0

                    m_img = re.search(r'class="Product__imageData"[^>]*src="([^"]+)"', b)
                    if not m_img:
                        m_img = re.search(r'src="(https://auctions\.c\.yimg\.jp/images\.auctions\.yahoo\.co\.jp/image/[^"]+)"', b)
                    img_url = m_img.group(1).strip() if m_img else ""

                    if aid and title and not any(x["auction_id"] == aid for x in items):
                        items.append({
                            "auction_id": aid,
                            "title": title,
                            "price_jpy": price,
                            "bids": bids,
                            "end_time": endtime_raw,
                            "url": f"https://auctions.yahoo.co.jp/jp/auction/{aid}",
                            "image_url": img_url,
                        })

            # 3. Fallback: Bổ sung thêm từ pageData nếu có
            if not items:
                m_pdata = re.search(r"var pageData\s*=\s*(\{.*?\});\s*(?:var|</script>)", html, re.DOTALL)
                if m_pdata:
                    try:
                        pdata = json.loads(m_pdata.group(1))
                        for it in pdata.get("items", []):
                            aid = str(it.get("productID") or it.get("auctionID") or it.get("id") or "").strip()
                            title = str(it.get("productName") or it.get("title") or "").strip()
                            price = int(it.get("price") or 0)
                            bids = int(it.get("bids") or 0)
                            endtime = str(it.get("endtime") or "").strip()
                            img_val = it.get("image") or it.get("thumbnail") or ""
                            if aid and title and not any(x["auction_id"] == aid for x in items):
                                items.append({
                                    "auction_id": aid,
                                    "title": title,
                                    "price_jpy": price,
                                    "bids": bids,
                                    "end_time": endtime,
                                    "url": f"https://auctions.yahoo.co.jp/jp/auction/{aid}",
                                    "image_url": str(img_val),
                                })
                    except Exception:
                        pass

    except Exception as e:
        logger.error(f"Lỗi tải Yahoo search '{query}': {e}")

    return items


# Kết quả quét trọn danh mục được dùng lại trong 4 phút: worker chạy 10 phút/lần nên luôn lấy mới,
# chỉ các lần bấm nút chế độ liền nhau mới dùng lại, tránh mỗi lần bấm lại tải thêm ~20 trang Yahoo.
_BID_SWEEP_TTL_SECS = 240
_BID_SWEEP_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


async def fetch_category_bid_sweep(
    category_id: str = "26138",
    max_pages: int = 40,
    concurrency_sem: Any = None,
) -> list[dict[str, Any]]:
    """Quét TRỌN danh mục theo thứ tự 'nhiều bid nhất trước', dừng khi gặp phiên 0 bid.

    Lý do (đo thật 11/11/2026): danh mục 26138 có ~58.000 phiên, riêng 1 ngày ~7.000 phiên kết thúc,
    nên trang 100 phiên 'sắp hết giờ' chỉ phủ được khoảng 1 giờ tới. Toàn danh mục chỉ ~1.900 phiên có bid
    (~19 trang), nên quét theo số bid lấy ĐỦ mọi phiên có bid mà vẫn nhẹ.
    Trên Yahoo hiện tại s1=bids&o1=a mới là 'nhiều bid trước' (-BID_COUNT); nếu Yahoo đảo lại thì tự thử o1=d.
    """
    import asyncio

    cache_key = str(category_id)
    cached = _BID_SWEEP_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _BID_SWEEP_TTL_SECS:
        return [dict(x) for x in cached[1]]

    sem = concurrency_sem or asyncio.Semaphore(4)
    page_size = 100
    batch_size = 4

    async def _page(page_idx: int, order: str) -> list[dict[str, Any]]:
        for attempt in range(2):
            async with sem:
                res = await fetch_yahoo_search_full_blocks(
                    query="",
                    limit=page_size,
                    category_id=category_id,
                    offset=1 + page_idx * page_size,
                    sort_key="bids",
                    sort_order=order,
                )
            if res:
                return res
            if attempt == 0:
                await asyncio.sleep(1.5)  # Yahoo hay ngắt kết nối thoáng qua: thử lại 1 lần
        return []

    def _bids(it: dict[str, Any]) -> int:
        try:
            return int(it.get("bids") or 0)
        except (TypeError, ValueError):
            return 0

    def _is_last_page(pg: list[dict[str, Any]]) -> bool:
        return len(pg) < page_size or _bids(pg[-1]) == 0

    order = "a"
    first = await _page(0, order)
    if first and _bids(first[0]) == 0:
        alt = await _page(0, "d")
        if alt and _bids(alt[0]) > 0:
            order, first = "d", alt

    collected: list[dict[str, Any]] = list(first)
    if not first:
        return collected  # Yahoo lỗi/chặn: không lưu cache để lượt sau quét lại

    failed = False
    if not _is_last_page(first):
        page_idx = 1
        while page_idx < max_pages:
            idxs = list(range(page_idx, min(page_idx + batch_size, max_pages)))
            pages = await asyncio.gather(*[_page(i, order) for i in idxs], return_exceptions=True)
            stop = False
            for pg in pages:
                if isinstance(pg, Exception) or not pg:
                    logger.warning(f"Quét bid danh mục {category_id}: 1 trang lỗi/rỗng sau khi thử lại ({pg!r:.80}), dừng ở {len(collected)} phiên")
                    failed = True
                    stop = True
                    continue
                collected.extend(pg)
                if _is_last_page(pg):
                    stop = True
                    break  # các trang sau trong cùng lượt chỉ còn phiên 0 bid
            if stop:
                break
            page_idx += batch_size

    logger.info(f"Quét trọn danh mục {category_id} theo bid: {len(collected)} phiên, {sum(1 for x in collected if _bids(x) > 0)} phiên có bid")
    if not failed:
        _BID_SWEEP_CACHE[cache_key] = (time.monotonic(), [dict(x) for x in collected])
    return collected


# ---------------------------------------------------------------------------
# Quét SÂU: toàn bộ phiên của danh mục 26138 kết thúc trong hôm nay (JST), xếp theo giờ kết thúc tăng dần.
# Đo 29/12/2026: ~9.000 phiên / ~90 trang, chạy giãn nhịp mỗi 30 phút (kết quả dùng lại giữa các lượt 10 phút).
# ---------------------------------------------------------------------------
DEFAULT_DEEP_SWEEP_MINS = 30
DEEP_SWEEP_MAX_PAGES = 160  # đo 30/12/2026: đầu ngày JST có ~10.300 phiên (~103 trang), trần 100 bị hụt cuối ngày
DEEP_SWEEP_PACE_SECS = 0.6
_DEEP_SWEEP_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_DEEP_SWEEP_LAST_COMPLETE = False


def deep_sweep_mins() -> int:
    """Chu kỳ quét sâu, phút (env LAMQUET_DEEP_SWEEP_MINS, mặc định 30, 0 = tắt, tối thiểu 10)."""
    raw = os.getenv("LAMQUET_DEEP_SWEEP_MINS", "").strip()
    if not raw:
        return DEFAULT_DEEP_SWEEP_MINS
    try:
        n = int(float(raw))
    except ValueError:
        return DEFAULT_DEEP_SWEEP_MINS
    if n <= 0:
        return 0
    return max(10, min(n, 720))


async def fetch_category_end_sweep(
    category_id: str = "26138",
    max_pages: int = DEEP_SWEEP_MAX_PAGES,
    pace: float = DEEP_SWEEP_PACE_SECS,
) -> list[dict[str, Any]]:
    """Lật từng trang danh mục theo giờ kết thúc tăng dần, dừng khi phiên cuối trang đã sang ngày mai (JST).

    Tuần tự, giãn nhịp `pace` giây mỗi trang để Yahoo không giới hạn IP. Trang đầu lỗi thì trả rỗng;
    trang giữa lỗi 2 lần liên tiếp thì dừng và trả phần đã lấy (không lưu cache, lượt sau quét lại).
    """
    import asyncio

    page_size = 100
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    fails = 0
    complete = False
    for page_idx in range(max_pages):
        if yahoo_paused():
            break
        res = await fetch_yahoo_search_full_blocks(
            query="", limit=page_size, category_id=category_id,
            offset=1 + page_idx * page_size, sort_key="end", sort_order="a",
        )
        if not res:
            fails += 1
            if page_idx == 0 or fails >= 2:
                break
            await asyncio.sleep(1.5)
            continue
        fails = 0
        for it in res:
            aid = it.get("auction_id")
            if aid and aid not in seen:
                seen.add(aid)
                items.append(it)
        last_end = res[-1].get("end_time", "")
        _, remain_txt, _ = is_ending_today(last_end)
        if str(remain_txt).startswith("Ngày mai") or len(res) < page_size:
            complete = True
            break
        await asyncio.sleep(pace)
    logger.info(f"Quét sâu danh mục {category_id} theo giờ kết thúc: {len(items)} phiên, {'đủ hôm nay' if complete else 'chưa đủ (dừng sớm / chạm trần trang)'}")
    global _DEEP_SWEEP_LAST_COMPLETE
    _DEEP_SWEEP_LAST_COMPLETE = complete
    return items


async def get_deep_sweep_items() -> list[dict[str, Any]]:
    """Kết quả quét sâu, dùng lại trong deep_sweep_mins() phút; quét mới khi hết hạn. Tắt (0) thì trả rỗng."""
    global _DEEP_SWEEP_CACHE
    mins = deep_sweep_mins()
    if mins <= 0:
        return []
    cached = _DEEP_SWEEP_CACHE
    # Vòng worker chạy mỗi 10 phút: trừ 60 giây để lượt đúng chu kỳ không bị hụt do lệch nhịp
    if cached and time.monotonic() - cached[0] < mins * 60 - 60:
        return [dict(x) for x in cached[1]]
    items = await fetch_category_end_sweep("26138")
    if items and _DEEP_SWEEP_LAST_COMPLETE:
        _DEEP_SWEEP_CACHE = (time.monotonic(), [dict(x) for x in items])
    return items


def classify_lighter_lot_type(title: str) -> tuple[str, str, str]:
    """Phân loại lô bật lửa vào 4 nhóm chính theo yêu cầu người dùng:
    1. 'gas_da': Lot Gas Đá (Bật lửa gas, đá lửa, flint) -> (code='gas_da', tag='[LOT GAS ĐÁ]', icon='⚡')
    2. 'dau': Bật lửa dầu (Oil lighter, xăng dầu) -> (code='dau', tag='[BẬT LỬA DẦU]', icon='🛢️')
    3. 'zippo': Zippo các loại -> (code='zippo', tag='[ZIPPO]', icon='🔥')
    4. 'thapcam': Lô thập cẩm, tổng hợp, tạp nham, junk gom -> (code='thapcam', tag='[LOT THẬP CẨM]', icon='📦')

    Trả về: (code, tag_display, icon)
    """
    if not title:
        return "thapcam", "[LOT THẬP CẨM]", "📦"

    t = title.lower()
    is_gem = bool(re.search(r"(遺品整理|遺品|蔵出し|蔵出|引き取り品|引取品|実家|片付け|ガラクタ|当時物|旧家|初だし|初出|処分品)", t, re.IGNORECASE))
    if is_gem:
        return "gem", "[💎 DI VẬT DỌN KHO]", "💎"

    is_zippo = bool(re.search(r"(zippo|ジッポ|ジッポー)", t, re.IGNORECASE))
    is_oil = bool(re.search(r"(オイル|oil|オイルライター|油|xăng|petrol)", t, re.IGNORECASE))
    is_gas = bool(re.search(r"(ガス|gas|フリント|flint|着火石|発火石|ガスライター|石)", t, re.IGNORECASE))

    # Nếu chỉ có Zippo
    if is_zippo and not (is_gas and is_oil):
        return "zippo", "[ZIPPO]", "🔥"

    # Bật lửa dầu đơn thuần
    if is_oil and not is_gas:
        return "dau", "[BẬT LỬA DẦU]", "🛢️"

    # Bật lửa gas đá đơn thuần
    if is_gas and not is_oil:
        return "gas_da", "[LOT GAS ĐÁ]", "⚡"

    # Nếu pha trộn hoặc gom tổng hợp
    return "thapcam", "[LOT THẬP CẨM]", "📦"


BRAND_RADAR_CONFIGS = {
    "lot": {
        "title": "LÔ BẬT LỬA",
        "queries": LOT_SEARCH_QUERIES,
        "is_lot_only": True,
    },
    "thapcam": {
        "title": "LÔ THẬP CẨM",
        "queries": [
            "ライター まとめ売り",
            "ライター まとめて",
            "ライター 大量",
            "ライター セット",
            "ライター ジャンク まとめ",
            "ライター 詰め合わせ",
            "喫煙具 まとめ",
            "ライター 大量まとめ",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(まとめ|セット|大量|詰め合わせ|ジャンク|色々|詰合せ|アソート)", re.IGNORECASE),
    },
    "gas_da": {
        "title": "LOT GAS ĐÁ",
        "queries": [
            "ガスライター まとめ",
            "ガスライター セット",
            "ガスライター まとめて",
            "ガスライター 大量",
            "ライター フリント まとめ",
            "ライター 着火石 まとめ",
            "ガスライター ジャンク",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(ガス|gas|フリント|flint|着火石|発火石|石)", re.IGNORECASE),
    },
    "dau": {
        "title": "BẬT LỬA DẦU",
        "queries": [
            "オイルライター まとめ",
            "オイルライター セット",
            "オイルライター 大量",
            "オイルライター まとめて",
            "オイルライター ジャンク",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(オイル|oil|油|xăng)", re.IGNORECASE),
    },
    "zippo": {
        "title": "ZIPPO (LÔ)",
        "queries": [
            "ジッポ まとめ",
            "ジッポー まとめ",
            "zippo まとめて",
            "zippo セット",
            "ジッポ 大量",
            "zippo 大量",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(zippo|ジッポ|ジッポー)", re.IGNORECASE),
    },
    "dupont": {
        "title": "S.T. DUPONT (LÔ)",
        "queries": [
            "デュポン まとめ",
            "デュポン まとめて",
            "デュポン ライター セット",
            "デュポン 大量",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(dupont|デュポン)", re.IGNORECASE),
    },
    "dunhill": {
        "title": "ALFRED DUNHILL (LÔ)",
        "queries": [
            "ダンヒル まとめ",
            "ダンヒル まとめて",
            "ダンヒル ライター セット",
            "ダンヒル 大量",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(dunhill|ダンヒル)", re.IGNORECASE),
    },
    "gem": {
        "title": "💎 DI VẬT DỌN KHO (HIDDEN GEMS)",
        "queries": [
            "遺品整理 ライター",
            "蔵出し ライター",
            "引き取り品 ライター",
            "実家 片付け ライター",
            "ガラクタ ライター まとめて",
            "当時物 ライター セット",
            "喫煙具 大量 放出",
            "旧家 蔵出 ライター",
        ],
        "is_lot_only": True,
        "match_re": re.compile(r"(遺品整理|遺品|蔵出し|蔵出|引き取り品|引取品|実家|片付け|ガラクタ|当時物|旧家|初だし|初出|処分品)", re.IGNORECASE),
    },
}


# ---------------------------------------------------------------------------
# Lô bật lửa người bán đăng NGOÀI danh mục 26138 (đồ tạp hoá, hàng quảng cáo, thần tượng...).
# Đo 30/12/2026: ~120 phiên ngoài danh mục khớp từ khoá mỗi ngày, chỉ ~10 phiên là lô bật lửa thật, nên lọc tiêu đề chặt hơn.
# ---------------------------------------------------------------------------
SITEWIDE_QUERIES = [
    "ライター まとめ",
    "ライター 大量",
    "ライター 点セット",
    "ライター 個セット",
    "ZIPPO まとめ",
    "ZIPPO 点セット",
    "ジッポー まとめ",
    "ダンヒル ライター セット",
    "デュポン ライター まとめ",
    "カルティエ ライター まとめ",
]
SITEWIDE_MAX_PAGES = 5  # mỗi từ khoá; bình thường 1-2 trang là hết phiên của hôm nay
_SITEWIDE_CACHE: tuple[float, list[dict[str, Any]]] | None = None

# Chữ bật lửa thật: bỏ ハイライター (mỹ phẩm), タイプライター, シンガーソングライター, ラベルライター, カードリーダー/ライター, シガーライター (ô tô)...
_OUTSIDE_LIGHTER_RE = re.compile(
    r"((?<!ハイ)(?<!タイプ)(?<!ソング)(?<!ラベル)(?<!チェック)(?<!シガー)(?<!コピー)(?<!ゴースト)(?<!プロテクト)(?<!ファイ)"
    r"(?<!リーダ)(?<!リーダー)(?<!リーダー[/・ ])(?<!リーダー [/・])(?<!CD)(?<!DVD)(?<!BD)(?<!ROM)"
    r"ライター(?!\s*(?:ゲーム|用|ケース|カバー|ポーチ|付き|台|型))|zippo|ジッポ)",
    re.IGNORECASE,
)
# Hàng khác đi kèm: ngoài danh mục bật lửa thì cả lô thường là đồ lặt vặt, không phải lô bật lửa
_OUTSIDE_MIXED_RE = re.compile(
    r"(玩具|おもちゃ|駄菓子|ぱちんこ|パチンコ|パチスロ|(?<![A-Za-z])CD(?![A-Za-z])|DVD|USB|テプラ|TEPRA|テープ|プリンター|"
    r"マグカップ|タオル|バッジ|バッヂ|人形|置物|貯金箱|水筒|エアガン|トイガン|キャンドル|ろうそく|ローソク|線香|お香|マッチ箱|"
    r"アクセサリー|ジュエリー|雑貨|家電|切手|古銭|コイン|食器|(?:煙草|たばこ|タバコ|シガレット|シュガレット)\s*(?:ケース|入れ|置き)|煙管|キセル)",
    re.IGNORECASE,
)


def sitewide_enabled() -> bool:
    """Có tìm thêm ngoài danh mục bật lửa không (env LAMQUET_SITEWIDE, mặc định bật; 0 / off / false = tắt)."""
    return os.getenv("LAMQUET_SITEWIDE", "").strip().lower() not in ("0", "off", "false", "no")


def is_outside_lighter_title(title: str) -> bool:
    """Tiêu đề của phiên NGOÀI danh mục 26138 có đúng là bật lửa không (chặt hơn bộ lọc trong danh mục)."""
    text = unicodedata.normalize("NFKC", title or "")
    if not _OUTSIDE_LIGHTER_RE.search(text):
        return False
    return not (_HARD_NON_LIGHTER_RE.search(text) or _NON_LIGHTER_EXCLUDE_RE.search(text) or _OUTSIDE_MIXED_RE.search(text))


async def fetch_sitewide_lighter_items(queries: list[str] | None = None) -> list[dict[str, Any]]:
    """Tìm toàn sàn theo SITEWIDE_QUERIES (kết thúc sớm trước, tới hết hôm nay), chỉ giữ tiêu đề đúng là bật lửa.

    Tuần tự, giãn nhịp như quét sâu. Kết quả dùng lại trong deep_sweep_mins() phút; quá nửa từ khoá không có dữ liệu
    (Yahoo lỗi / chặn) thì không lưu, lượt sau tìm lại. Mỗi phiên trả về có cờ `_outside`.
    """
    import asyncio

    global _SITEWIDE_CACHE
    mins = deep_sweep_mins()
    if mins <= 0 or not sitewide_enabled():
        return []
    cached = _SITEWIDE_CACHE
    if cached and time.monotonic() - cached[0] < mins * 60 - 60:
        return [dict(x) for x in cached[1]]

    qs = SITEWIDE_QUERIES if queries is None else queries
    found: dict[str, dict[str, Any]] = {}
    answered = 0
    total = 0
    for q in qs:
        for page_idx in range(SITEWIDE_MAX_PAGES):
            if yahoo_paused():
                break
            res = await fetch_yahoo_search_full_blocks(
                query=q, limit=100, category_id=SITEWIDE_CATEGORY,
                offset=1 + page_idx * 100, sort_key="end", sort_order="a",
            )
            await asyncio.sleep(DEEP_SWEEP_PACE_SECS)
            if not res:
                break
            if page_idx == 0:
                answered += 1
            total += len(res)
            for it in res:
                aid = it.get("auction_id")
                if aid and aid not in found and is_outside_lighter_title(it.get("title", "")):
                    found[aid] = {**it, "_outside": True}
            _, remain_txt, _ = is_ending_today(res[-1].get("end_time", ""))
            if str(remain_txt).startswith("Ngày mai") or len(res) < 100:
                break
    items = list(found.values())
    logger.info(f"Tìm toàn sàn: {answered}/{len(qs)} từ khoá có dữ liệu, {total} phiên, {len(items)} tiêu đề bật lửa")
    if answered * 2 > len(qs):
        _SITEWIDE_CACHE = (time.monotonic(), [dict(x) for x in items])
    return items


def _verify_from_search_item(it: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Xác minh lô bằng dữ liệu của trang tìm kiếm (không tải trang chi tiết). Trả (kết quả xác minh, info đã dựng)."""
    aid = it.get("auction_id", "")
    info = {
        "auction_id": aid,
        "title": it.get("title", ""),
        "current_price_jpy": it.get("price_jpy", 0),
        "bids": it.get("bids", 0),
        "end_time": it.get("end_time", ""),
        "remain_text": it.get("remain_text", ""),
        "remain_mins": it.get("remain_mins", -1),
        "url": it.get("url") or f"https://auctions.yahoo.co.jp/jp/auction/{aid}",
        "image_url": it.get("image_url", ""),
        "shipping_fee_jpy": it.get("shipping_fee_jpy"),
        "status": "open",
        "is_fetched": True,
        "category_id": "26138",
        "category_path": [{"id": "26138", "name": "ライター"}],
    }
    return verify_yahoo_lighter_lot(info), info


async def scan_today_lighter_lots(queries: list[str] | None = None, mode: str = "lot", deep: bool = False) -> list[dict[str, Any]]:
    """Quét TOÀN DIỆN tất cả các phiên đấu Yahoo Auctions theo chế độ CHỈ SĂN LOT ĐÃ XÁC MINH:
    
    1. Quét theo bộ từ khóa và danh mục bật lửa Yahoo 42531
    2. Lọc nhanh các điều kiện: bids > 0 và kết thúc hôm nay
    3. Tải chi tiết phiên đấu (fetch_yahoo_auction_info)
    4. Xác minh nghiêm ngặt bằng verify_yahoo_lighter_lot (>= 2 cây bật lửa, bán chung cả lot)
    5. Lưu vết audit log vào CSDL
    6. Chỉ trả về danh sách lot đã xác minh (loại bỏ 100% hàng lẻ, phụ kiện và chưa rõ)

    Bổ sung 29/12/2026:
    - Lô PHỤ KIỆN quẹt (hộp, ruột, đá lửa, bấc, vỏ...) từ 5 món: đường riêng, gắn cờ accessory_lot (chỉ chế độ 'lot').
    - deep=True (vòng radar nền): quét thêm toàn bộ phiên danh mục 26138 kết thúc hôm nay (lật trang theo giờ kết thúc).
      Kèm tìm toàn sàn cho lô bật lửa đăng ngoài danh mục 26138 (fetch_sitewide_lighter_items, lọc tiêu đề chặt hơn).
    - Mã phiên trong blocked_auction_ids() không bao giờ được trả về.
    """
    raw_mode = (mode or "lot").lower().strip()
    if raw_mode in ("gas", "gasda", "gas_da", "da", "flint"):
        mode_clean = "gas_da"
    elif raw_mode in ("dau", "oil", "xang", "xangdau", "xang_dau"):
        mode_clean = "dau"
    elif raw_mode in ("thapcam", "thap_cam", "mix", "honhop", "hon_hop"):
        mode_clean = "thapcam"
    elif raw_mode in ("gem", "gems", "divat", "di_vat", "kho", "don_kho", "ve_chai"):
        mode_clean = "gem"
    else:
        mode_clean = raw_mode

    mode_cfg = BRAND_RADAR_CONFIGS.get(mode_clean, BRAND_RADAR_CONFIGS["lot"])

    if queries is None:
        queries = mode_cfg["queries"]

    now_utc = datetime.now(timezone.utc)
    all_matched: dict[str, dict[str, Any]] = {}

    import asyncio
    # Giới hạn 4 requests đồng thời để không làm Yahoo CDN ngắt kết nối (tránh lỗi 503 / disconnect)
    sem = asyncio.Semaphore(4)

    async def _fetch_with_sem(q_or_cat: str, is_cat: bool = False) -> list[dict[str, Any]]:
        async with sem:
            if is_cat:
                res = await fetch_yahoo_search_full_blocks(query="", limit=100, category_id=q_or_cat)
            else:
                res = await fetch_yahoo_search_full_blocks(q_or_cat, limit=100)
            await asyncio.sleep(0.25)  # giãn nhịp: tránh dồn cả chục request/giây làm Yahoo giới hạn IP
            return res

    # 1. Tìm kiếm qua bộ từ khóa
    tasks = [_fetch_with_sem(q) for q in queries]
    # Bổ sung 1 task quét thẳng danh mục gốc bật lửa đồ cổ/sưu tầm Yahoo 26138
    tasks.append(_fetch_with_sem("26138", is_cat=True))
    # Bổ sung quét TRỌN mọi phiên có bid trong danh mục 26138 (không sót phiên nằm ngoài 100 kết quả đầu của từ khóa)
    tasks.append(fetch_category_bid_sweep("26138", concurrency_sem=sem))

    results = list(await asyncio.gather(*tasks, return_exceptions=True))

    # Quét sâu (chỉ vòng radar nền): sau các truy vấn từ khoá, tuần tự và giãn nhịp
    if deep and deep_sweep_mins() > 0:
        try:
            results.append(await get_deep_sweep_items())
        except Exception as deep_err:
            logger.warning(f"Lỗi quét sâu danh mục: {deep_err}")
        # Để cuối cùng: phiên nào có trong danh mục 26138 thì đã xét theo bộ lọc danh mục trước
        try:
            results.append(await fetch_sitewide_lighter_items())
        except Exception as site_err:
            logger.warning(f"Lỗi tìm ngoài danh mục: {site_err}")

    blocked = blocked_auction_ids()
    for res in results:
        if isinstance(res, Exception):
            logger.warning(f"Lỗi quét query Yahoo: {res}")
            continue
        for it in res:
            aid = it["auction_id"]
            if aid in all_matched or aid in blocked:
                continue

            title = it.get("title", "")
            bids = it.get("bids", 0)
            endtime_raw = it.get("end_time", "")

            # Phải có lượt Bid (> 0); riêng lô NHIỀU MÓN chưa ai bid vẫn được giữ lại
            zero_bid = bids <= 0

            # Đường 1: lô bật lửa (bộ lọc như cũ)
            if _is_non_lighter_title(title) or not _LIGHTER_INDICATOR_RE.search(title):
                normal_ok = False
            elif zero_bid and not zero_bid_bulk_quantity_ok(title):
                normal_ok = False
            elif mode_cfg["is_lot_only"]:
                normal_ok = is_lot_title(title)
            else:
                match_re = mode_cfg.get("match_re")
                normal_ok = not (match_re and not match_re.search(title))

            # Đường 2: lô phụ kiện quẹt (chỉ chế độ lô tổng)
            # Phiên ngoài danh mục bật lửa không lấy phụ kiện (quá nhiều hàng lạ: tem nhãn, vỏ điện thoại...)
            outside = bool(it.pop("_outside", False))
            acc = accessory_lot_match(title) if mode_clean == "lot" and not outside else None
            if acc and _ACC_PURE_RE.search(title) and not _ACC_LOTWORD_RE.search(title):
                normal_ok = False  # phụ kiện thuần (O-ring, vỏ hộp rỗng, linh kiện...): đi đường phụ kiện, không giả làm lô bật lửa
            elif acc and not normal_ok and _verify_from_search_item(it)[0].get("is_verified_lot"):
                acc = None  # thực ra là lô bật lửa nhưng chưa đủ ngưỡng số món: không đổi nhãn thành lô phụ kiện
            if not normal_ok and not acc:
                continue

            # Bắt buộc kết thúc trong ngày hôm nay
            is_today, remain_str, remain_mins = is_ending_today(endtime_raw, now_utc=now_utc)
            if not is_today:
                continue

            it["remain_text"] = remain_str
            it["remain_mins"] = remain_mins
            it["zero_bid_bulk"] = zero_bid
            it["_normal_ok"] = normal_ok
            it["_acc"] = acc
            all_matched[aid] = it

    # 2. Bước xác minh LOT trực tiếp từ dữ liệu tìm kiếm (tốc độ siêu tốc ~8s, không spam 50 request gây lỗi 500 từ Yahoo)
    candidate_items = list(all_matched.values())
    valid_lots: list[dict[str, Any]] = []

    cfg = load_config()
    conn = None
    try:
        conn = get_db_connection(cfg.db_path)
    except Exception:
        conn = None

    try:
        for it in candidate_items:
            aid = it["auction_id"]
            title = it.get("title", "")
            normal_ok = it.pop("_normal_ok", True)
            acc = it.pop("_acc", None)

            verify = None
            is_lighter_lot = False  # bộ xác minh bật lửa đã nhận đây là lô bật lửa (dù có thể chưa đủ ngưỡng số món)
            if normal_ok:
                # Dựng mock info từ dữ liệu search để xác thực lot với parser chuẩn
                verify, info = _verify_from_search_item(it)

                # Lưu vết phân loại audit vào database nếu có kết nối
                if conn:
                    try:
                        save_lot_audit_log(
                            conn,
                            auction_id=aid,
                            title=title,
                            decision_code=verify["decision_code"],
                            lighter_count=verify.get("lighter_count"),
                            condition_label=verify.get("condition_label", ""),
                            brands=", ".join(verify.get("brands", [])),
                            evidence_reason=verify.get("evidence_reason", ""),
                            price_jpy=it.get("price_jpy", 0),
                            bids=it.get("bids", 0),
                            end_time=it.get("end_time", ""),
                            url=info.get("url") or it.get("url", ""),
                            image_url=info.get("image_url", ""),
                        )
                    except Exception:
                        pass

                # Lọc theo chế độ lot hoặc chế độ thương hiệu
                match_re = mode_cfg.get("match_re")
                accepted = True
                if mode_cfg.get("is_lot_only", True) and not verify.get("is_verified_lot"):
                    accepted = False
                elif match_re and not match_re.search(title):
                    accepted = False
                # Lô chưa ai bid: sau khi xác minh vẫn phải đủ số món
                if accepted and it.get("zero_bid_bulk") and not zero_bid_bulk_quantity_ok(title, verify.get("lighter_count")):
                    accepted = False
                is_lighter_lot = bool(verify.get("is_verified_lot"))
                if not accepted:
                    verify = None

            if verify is None:
                # Lô bật lửa chưa đủ số món (ví dụ 5 cây chưa ai bid) KHÔNG được đổi nhãn thành lô phụ kiện
                if acc and not is_lighter_lot:
                    # Lô phụ kiện quẹt: không qua bộ xác minh bật lửa, đã đạt ngưỡng số món ở bước lọc
                    it.update({
                        "accessory_lot": True,
                        "lighter_count": acc.get("count"),
                        "lot_type_code": "accessory",
                        "lot_type_tag": "[LÔ PHỤ KIỆN]",
                        "lot_type_icon": "🧰",
                        "decision_code": "ACCESSORY_LOT",
                        "evidence_reason": "Lô phụ kiện quẹt (hộp, vỏ, ruột, đá lửa, bấc...), không phải bật lửa nguyên chiếc",
                    })
                    if conn and not normal_ok:
                        try:
                            save_lot_audit_log(
                                conn,
                                auction_id=aid,
                                title=title,
                                decision_code="ACCESSORY_LOT",
                                lighter_count=acc.get("count"),
                                condition_label="",
                                brands="",
                                evidence_reason=it["evidence_reason"],
                                price_jpy=it.get("price_jpy", 0),
                                bids=it.get("bids", 0),
                                end_time=it.get("end_time", ""),
                                url=it.get("url", ""),
                                image_url=it.get("image_url", ""),
                            )
                        except Exception:
                            pass
                    valid_lots.append(it)
                continue

            lot_code, lot_tag, lot_icon = classify_lighter_lot_type(title)
            it["lot_type_code"] = lot_code
            it["lot_type_tag"] = lot_tag
            it["lot_type_icon"] = lot_icon
            it.update(verify)
            valid_lots.append(it)
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    # Sắp xếp toàn bộ danh sách lot đã xác minh theo thời gian kết thúc sớm nhất lên đầu
    sorted_lots = sorted(valid_lots, key=lambda x: x.get("remain_mins", 999999))
    return sorted_lots


def format_single_lot_block(idx: int, it: dict[str, Any], rate: int = 165) -> str:
    """Định dạng 1 khối hiển thị thông tin sản phẩm bật lửa theo chuẩn LOT đã xác minh."""
    title = it.get("title", "Bật lửa đấu giá")
    if len(title) > 65:
        title = title[:62] + "..."

    price = it.get("price_jpy", 0)
    effective_rate = rate if rate > 0 else 165
    price_vnd = round(price * effective_rate)
    bids = it.get("bids", 0)
    remain = it.get("remain_text", "Hôm nay")
    aid = it.get("auction_id", "")
    raw_url = it.get("url") or f"https://auctions.yahoo.co.jp/jp/auction/{aid}"
    y_url = raw_url.replace("https://page.auctions.yahoo.co.jp", "https://auctions.yahoo.co.jp")
    buyee_url = f"https://buyee.jp/item/yahoo/auction/{aid}?lang=vi"
    price_str = f"{price:,} yên (~{price_vnd:,} đ)".replace(",", ".")

    badge = it.get("badge_label")
    lot_tag = it.get("lot_type_tag", "")
    tag_prefix = f"{lot_tag} " if lot_tag else ""
    hdr = f"[{badge}] {tag_prefix}{title}" if badge else f"{tag_prefix}{title}"
    brand_sum = it.get("brand_summary")
    cond_lbl = it.get("condition_label")
    evidence = it.get("evidence_reason")
    unit_jpy = it.get("unit_price_jpy")
    unit_vnd = it.get("unit_price_vnd")
    ship_jpy = it.get("shipping_fee_jpy")

    lines = [
        f"<b>{idx}. {hdr}</b>",
    ]
    if brand_sum and brand_sum not in ["Bật lửa", "Bật lửa tổng hợp"]:
        lines.append(f"🏷️ <b>Hãng:</b> {brand_sum}")

    p_line = f"💰 <b>Giá:</b> {price_str} | 🔨 <b>Bids:</b> {bids}"
    if ship_jpy and ship_jpy > 0:
        p_line += f" | 🚚 Ship: {ship_jpy:,}Y"
    if unit_jpy and unit_vnd:
        p_line += f"\n📊 <b>Đơn giá:</b> ~{unit_jpy:,} yên/cây (~{unit_vnd:,} đ/cây)".replace(",", ".")
    lines.append(p_line)

    time_line = f"⏳ <b>Hạn:</b> {remain}"
    if cond_lbl:
        time_line += f" | ⚙️ <b>Tình trạng:</b> {cond_lbl}"
    lines.append(time_line)

    if evidence:
        lines.append(f"💡 <i>{evidence}</i>")

    lines.append(
        f"👉 <a href='{y_url}'>Xem Yahoo</a> | <a href='{buyee_url}'>Mở Buyee</a>\n"
        f"🔗 <a href='{y_url}'>{y_url}</a>\n"
        f"📸 <i>Soi ảnh nét:</i> /img_{aid}\n"
        f"💡 <i>Lưu data:</i> <code>/data #{aid}</code>"
    )
    return "\n".join(lines)



def format_radar_chunks(lots: list[dict[str, Any]], chunk_size: int = 8, rate: int = 165, category_name: str = "LÔ BẬT LỬA") -> list[str]:
    """Chia toàn bộ danh sách thành các tin nhắn riêng biệt để không vượt quá giới hạn 4096 ký tự."""
    now_vn = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=7)))
    date_str = now_vn.strftime("%d/%m/%Y")

    if not lots:
        return [
            f"🎯 <b>RADAR {category_name} (HÔM NAY {date_str})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Hiện tại không có sản phẩm nào có bid kết thúc trong ngày hôm nay hoặc các phiên đã tàn hết.\n"
            f"Radar vẫn đang chạy ngầm trên VPS và sẽ tự động thông báo ngay khi có phiên mới!</i>"
        ]

    total_lots = len(lots)
    total_parts = (total_lots + chunk_size - 1) // chunk_size
    chunks: list[str] = []

    for part_idx in range(total_parts):
        start_i = part_idx * chunk_size
        end_i = min(start_i + chunk_size, total_lots)
        slice_lots = lots[start_i:end_i]

        lines = [
            f"🎯 <b>RADAR {category_name} HÔM NAY ({date_str}) — PHẦN {part_idx + 1}/{total_parts}</b>",
            f"🔥 <i>Tổng cộng phát hiện: <b>{total_lots} phiên</b> đang có lượt bid</i>",
            f"━━━━━━━━━━━━━━━━━━━━━",
        ]

        for i, it in enumerate(slice_lots, start=start_i + 1):
            lines.append(format_single_lot_block(i, it, rate=rate))
            lines.append("─────────────────────")

        if part_idx + 1 == total_parts:
            lines.append(f"💡 <i>Đã gửi đủ toàn bộ {total_lots} phiên kết thúc hôm nay! Gõ <code>/radar</code> để cập nhật giá mới nhất.</i>")

        chunks.append("\n".join(lines))

    return chunks


def format_radar_message(lots: list[dict[str, Any]], page: int = 1, per_page: int = 8, rate: int = 165, category_name: str = "LÔ BẬT LỬA") -> tuple[str, int]:
    """Định dạng trang hiển thị Radar cho tương tác lật trang Inline Keyboard."""
    now_vn = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=7)))
    date_str = now_vn.strftime("%d/%m/%Y")

    if not lots:
        if category_name == "LÔ BẬT LỬA":
            empty_text = (
                f"🎯 <b>RADAR LÔ BẬT LỬA (HÔM NAY {date_str})</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"<i>Hiện tại không có lô bật lửa nào có bid kết thúc trong ngày hôm nay hoặc các phiên đã tàn hết.\n"
                f"Radar vẫn đang chạy ngầm trên VPS và sẽ tự động thông báo ngay khi có lô mới!</i>"
            )
        else:
            empty_text = (
                f"🎯 <b>RADAR {category_name} (HÔM NAY {date_str})</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"<i>Hiện tại không có phiên {category_name.lower()} nào có bid kết thúc hôm nay hoặc các phiên đã tàn hết.\n"
                f"Anh có thể thử: <code>/radar dupont</code>, <code>/radar dunhill</code> hoặc <code>/radar zippo</code>!</i>"
            )
        return empty_text, 1

    total_lots = len(lots)
    total_pages = (total_lots + per_page - 1) // per_page
    page = max(1, min(page, total_pages))

    start_i = (page - 1) * per_page
    end_i = min(start_i + per_page, total_lots)
    slice_lots = lots[start_i:end_i]

    lines = [
        f"🎯 <b>RADAR {category_name} (HÔM NAY {date_str})</b>",
        f"🔥 <i>Tìm thấy <b>{total_lots} phiên</b> có bid — Trang {page}/{total_pages}</i>",
        f"━━━━━━━━━━━━━━━━━━━━━",
    ]

    for i, it in enumerate(slice_lots, start=start_i + 1):
        lines.append(format_single_lot_block(i, it, rate=rate))
        lines.append("─────────────────────")

    lines.append(f"💡 <i>Gõ <code>/radar all</code> để gửi liền tất cả, hoặc <code>/radar dupont</code> để lọc Dupont!</i>")
    return "\n".join(lines), total_pages


def curate_top_radar_lots(lots: list[dict[str, Any]], max_items: int = 5) -> list[dict[str, Any]]:
    """Tuyển chọn kỹ càng TOP các lô bật lửa đáng tiền và sôi nổi nhất (LỰA CHỌN KỸ).
    
    Tiêu chí:
    - Bắt buộc có lượt đấu (bids >= 1), ưu tiên các lô đang tranh chấp sôi nổi.
    - Ưu tiên các thương hiệu có tiếng (Dupont, Dunhill, Zippo, Cartier, Ronson).
    - Loại bỏ các lô giá ảo hoặc không có ai quan tâm.
    - Sắp xếp: Nhiều bids nhất -> Hạn gần nhất -> Lấy tối đa max_items (mặc định 3-5 lô).
    """
    # Lô phụ kiện chỉ báo riêng lúc phát hiện, không đưa vào điểm tin / báo thức tự động
    lots = [lot for lot in (lots or []) if not lot.get("accessory_lot")]
    if not lots:
        return []

    # 1. Lọc các lô có bids >= 1
    active_lots = [lot for lot in lots if int(lot.get("bids", 0)) >= 1]
    if not active_lots:
        # Lô nhiều món chưa ai bid chỉ để báo riêng, không đưa vào điểm tin / báo thức tự động
        active_lots = [lot for lot in lots if not lot.get("zero_bid_bulk")]

    # 2. Chấm điểm độ ưu tiên (Priority Score):
    def _score_lot(it: dict[str, Any]) -> float:
        score = 0.0
        bids = int(it.get("bids", 0))
        score += bids * 2.0

        brands = it.get("brands", [])
        if any("Dupont" in b for b in brands):
            score += 30.0
        if any("Dunhill" in b for b in brands):
            score += 25.0
        if any("Zippo" in b for b in brands):
            score += 20.0
        if any("Cartier" in b for b in brands):
            score += 20.0
        if any("Ronson" in b for b in brands):
            score += 15.0

        cnt = it.get("lighter_count")
        if cnt and 2 <= cnt <= 20:
            score += 10.0

        # Ưu tiên các phiên sắp kết thúc trong 1-4 giờ tới
        rem_mins = it.get("remain_mins", 9999)
        if 0 < rem_mins <= 240:
            score += 15.0

        return score

    sorted_lots = sorted(active_lots, key=_score_lot, reverse=True)
    return sorted_lots[:max_items]


def format_curated_top_radar_message(
    top_lots: list[dict[str, Any]],
    total_scanned: int = 0,
    rate: int = 165,
    header_title: str | None = None,
) -> str:
    """Tạo duy nhất 1 bản tin tinh gọn, sang trọng hiển thị Top 3-5 lô đáng tiền nhất (chống spam)."""
    now_vn = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=7)))
    date_str = now_vn.strftime("%d/%m")

    title_header = header_title or f"🎯 <b>[BẢN TIN CHỌN LỌC] TOP {len(top_lots)} LÔ BẬT LỬA ĐÁNG ĐẤU ({date_str})</b>"

    if not top_lots:
        return (
            f"{title_header}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Hiện chưa có lô bật lửa nào đạt chuẩn tranh đấu sôi nổi hôm nay. Bot đang tiếp tục canh chừng ngầm!</i>"
        )

    effective_rate = rate if rate > 0 else 165
    lines = [
        title_header,
        f"━━━━━━━━━━━━━━━━━━━━━",
    ]

    for idx, it in enumerate(top_lots, start=1):
        title = it.get("title", "Lô bật lửa")
        if len(title) > 60:
            title = title[:57] + "..."

        price = it.get("price_jpy", 0)
        price_vnd = round(price * effective_rate)
        bids = it.get("bids", 0)
        remain = it.get("remain_text", "Hôm nay")
        aid = it.get("auction_id", "")
        cnt = it.get("lighter_count")
        cnt_badge = f"LOT {cnt} CÂY" if cnt else "LOT SỈ"
        brand_sum = it.get("brand_summary") or "Hỗn hợp"
        cond = it.get("condition_label") or "Hiện trạng"
        y_url = f"https://auctions.yahoo.co.jp/jp/auction/{aid}"
        buyee_url = f"https://buyee.jp/item/yahoo/auction/{aid}?lang=vi"

        lines.append(f"🔥 <b>{idx}. [{cnt_badge}] {title}</b>")
        lines.append(f"🏷️ <i>{brand_sum} · {cond}</i>")
        lines.append(
            f"💰 <b>{price:,} yên</b> (~{price_vnd:,} đ) | 🔨 <b>{bids} Bids</b> | ⏳ <b>{remain}</b>".replace(",", ".")
        )
        lines.append(f"👉 <a href='{buyee_url}'>🛒 Mở Buyee Đấu</a> | <a href='{y_url}'>Yahoo</a> | Soi ảnh: /img_{aid}")
        lines.append("─────────────────────")

    footer = f"💡 <i>Đã chọn lọc từ {total_scanned} lô hôm nay. Chỉ gửi các lô hot có bids & đáng tiền!</i>" if total_scanned > 0 else "💡 <i>Chỉ gửi các lô hot có bids & đáng tiền nhất!</i>"
    lines.append(footer)
    return "\n".join(lines)

