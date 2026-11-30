import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
import streamlit as st

# ======================== CONFIG & CONSTANTS ========================
st.set_page_config(
    page_title="Polymarket CS2 Signal Scanner",
    page_icon="🎮",
    layout="wide",
)

DEFAULT_CS2_WALLET = "0xc9bfc7986767173b4f1c3fc9b2c6b255fc7381c0"
DEFAULT_TIER1_KW = "PGL, IEM, BLAST, Major, Thunderpick, ESL Pro League, EWC"

DATA_API_BASE = "https://data-api.polymarket.com"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
STATE_FILE = "scanner_state.json"
VN_TZ = timezone(timedelta(hours=7))

GAMMA_CACHE_TTL_SECS = 1200  # 20 phút tự làm mới metadata / gameStartTime
HEDGE_MIN_LEG_USDC = 100.0   # Bỏ qua xác dust < $100 khi phát hiện Hedge 2 đầu
PARTIAL_EXIT_RATIO = 0.85    # Cảnh báo nếu ví gốc đã xả >15% vốn ban đầu

EVM_ADDR_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")

SIDE_MARKET_RE = re.compile(
    r"(map\s*handicap|rounds?\s*handicap|map\s*\d+\s*winner|games?\s*total|total\s*maps|"
    r"total\s*rounds|over/under|o/u\s*\d|first\s*map|second\s*map|third\s*map|"
    r"both\s*teams|exact\s*score|correct\s*score|handicap\s*:|\([+-]\d+\.5\))",
    flags=re.IGNORECASE,
)

TEAM_ALIASES: dict[str, str] = {
    "vp": "virtus.pro", "baks": "baks esports", "nxs": "nexus",
    "ic.a": "inner circle academy", "ice": "inner circle esports",
    "ef": "eternal fire", "g1": "genone", "bca": "betclic apogee esports",
    "priv": "private", "ntr": "nuclear tigeres", "pha": "phantom",
    "all": "alliance", "bcg": "bc.game esports", "sng": "sangal",
    "g2.a": "g2 ares", "vit": "vitality", "team vitality": "vitality",
    "prv": "parivision", "pv": "parivision", "pvision": "parivision",
    "fal": "team falcons", "falcons": "team falcons",
    "tl": "liquid", "team liquid": "liquid",
    "mglz": "themongolz", "mongolz": "themongolz", "the mongolz": "themongolz",
    "lg": "luminosity", "lgc": "legacy", "fnc": "fnatic", "hero": "heroic",
    "imp": "imperial", "aur": "aurora gaming", "aurora": "aurora gaming",
    "bb": "betboom team", "betboom": "betboom team",
    "ts": "spirit", "team spirit": "spirit", "navi": "natus vincere",
    "ast": "astralis", "gls": "galorys", "bar": "barca", "den": "dendele cs",
    "100t": "100 thieves", "gre": "grêmio esports", "tdp": "turma do pagode",
    "fut": "fut esports", "sin": "sinners", "fly": "flyquest",
    "jjh": "jijiehao", "wc": "wildcard", "mouz": "mouz",
    "faze": "faze", "faze clan": "faze", "g2": "g2", "g2 esports": "g2",
    "fur": "furia", "furia esports": "furia", "col": "complexity",
    "3dmax": "3dmax", "gl": "gamerlegion", "pain": "pain",
    "pain gaming": "pain", "mibr": "mibr", "nemi": "nemiga",
    "nip": "ninjas in pyjamas",
}


# ======================== HTTP & PERSISTENCE ========================
@st.cache_resource
def get_http_session() -> requests.Session:
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": "Polymarket-CS2-Scanner/2.0",
        }
    )
    return sess


def load_persisted_amounts(active_keys: set[str] | None = None) -> dict[str, float]:
    """Trả về dict {pos_key: entered_usdc}. Giá trị -1.0 = dữ liệu legacy."""
    saved: dict[str, float] = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    try:
                        saved[str(k)] = float(v)
                    except Exception:
                        saved[str(k)] = -1.0
            elif isinstance(data, list):
                for x in data:
                    saved[str(x)] = -1.0
        except Exception:
            pass
    if active_keys is not None and saved:
        saved = {k: v for k, v in saved.items() if k in active_keys}
    return saved


def persist_entered_amounts(
    entered_map: dict[str, float], active_keys: set[str] | None = None
) -> None:
    clean = (
        {k: round(float(v), 2) for k, v in entered_map.items() if k in active_keys}
        if active_keys is not None
        else {k: round(float(v), 2) for k, v in entered_map.items()}
    )
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ======================== API FETCHERS (DATA API V2 CURSOR-ONLY) ========================
def fetch_positions_by_status(
    wallet: str,
    status: str,
    max_pages: int = 25,
    page_limit: int = 500,
) -> list[dict]:
    """Kéo vị thế theo chuẩn Polymarket Data API v2 (Cursor-only, không dùng offset)."""
    sess = get_http_session()
    results: list[dict] = []
    w_clean = wallet.lower().strip()
    params: dict[str, Any] = {
        "user": w_clean,
        "status": status,
        "limit": page_limit,
    }
    seen_cursors: set[str] = set()

    for _ in range(max_pages):
        resp = sess.get(f"{DATA_API_BASE}/v2/positions", params=params, timeout=15)
        if resp.status_code == 429:
            time.sleep(1.5)
            continue
        resp.raise_for_status()
        payload = resp.json()

        if isinstance(payload, list):
            results.extend(payload)
            break

        batch = payload.get("data") or []
        results.extend(batch)

        pagination = payload.get("pagination") or {}
        next_cursor = pagination.get("next_cursor") or payload.get("next_cursor")
        has_more = pagination.get("has_more", bool(next_cursor))

        if not next_cursor or not has_more or next_cursor in seen_cursors or not batch:
            break
        seen_cursors.add(next_cursor)
        params = {
            "user": w_clean,
            "status": status,
            "cursor": next_cursor,
        }

    return results


def _needs_gamma_refresh(cid: str, cache: dict[str, dict], now_ts: float) -> bool:
    if not cid or cid not in cache:
        return True
    meta = cache[cid]
    fetched_at = float(meta.get("fetched_at") or 0.0)
    if (now_ts - fetched_at) > GAMMA_CACHE_TTL_SECS:
        return True
    if meta.get("game_start_time") is None:
        return True
    if not meta.get("event_id"):
        return True
    return False


def _extract_gamma_record(m: dict, now_ts: float) -> tuple[str, dict]:
    cid = str(m.get("conditionId") or m.get("condition_id") or "").strip()
    events = m.get("events") or []
    ev = events[0] if (isinstance(events, list) and events and isinstance(events[0], dict)) else {}
    rec = {
        "event_id": str(ev.get("id") or m.get("eventId") or "").strip(),
        "event_title": str(ev.get("title") or m.get("groupItemTitle") or "").strip(),
        "event_slug": str(ev.get("slug") or m.get("slug") or "").strip(),
        "game_start_time": (
            m.get("gameStartTime")
            or ev.get("startTime")
            or ev.get("startDate")
            or m.get("startDate")
        ),
        "fetched_at": now_ts,
    }
    return cid, rec


def fetch_gamma_events_meta(
    condition_ids: list[str],
    token_ids: list[str],
    cache: dict[str, dict],
) -> dict[str, dict]:
    """Kéo metadata Gamma theo lô để lấy event_id, gameStartTime, khóa chéo giải & kế thừa Tier 1."""
    sess = get_http_session()
    now_ts = time.time()

    need_cids: list[str] = []
    cid_to_tid: dict[str, str] = {}
    for cid, tid in zip(condition_ids, token_ids):
        if cid and _needs_gamma_refresh(cid, cache, now_ts):
            if cid not in cid_to_tid:
                need_cids.append(cid)
                cid_to_tid[cid] = tid

    if not need_cids:
        return cache

    batch_size = 30
    unresolved_cids: list[str] = []
    for i in range(0, len(need_cids), batch_size):
        chunk = need_cids[i : i + batch_size]
        found_in_chunk: set[str] = set()
        try:
            resp = sess.get(
                f"{GAMMA_API_BASE}/markets",
                params={"condition_ids": chunk, "limit": len(chunk) + 10},
                timeout=12,
            )
            if resp.ok:
                data = resp.json()
                items = data if isinstance(data, list) else (data.get("data") or [])
                for m in items:
                    if not isinstance(m, dict):
                        continue
                    mcid, rec = _extract_gamma_record(m, now_ts)
                    if mcid:
                        cache[mcid] = rec
                        found_in_chunk.add(mcid)
        except Exception:
            pass
        for cid in chunk:
            if cid not in found_in_chunk:
                unresolved_cids.append(cid)

    if unresolved_cids:
        tids_fallback = [cid_to_tid[c] for c in unresolved_cids if cid_to_tid.get(c)]
        for i in range(0, len(tids_fallback), batch_size):
            chunk_t = tids_fallback[i : i + batch_size]
            try:
                resp = sess.get(
                    f"{GAMMA_API_BASE}/markets",
                    params={"clob_token_ids": chunk_t, "limit": len(chunk_t) + 10},
                    timeout=12,
                )
                if resp.ok:
                    data = resp.json()
                    items = data if isinstance(data, list) else (data.get("data") or [])
                    for m in items:
                        if not isinstance(m, dict):
                            continue
                        mcid, rec = _extract_gamma_record(m, now_ts)
                        if mcid:
                            cache[mcid] = rec
            except Exception:
                pass

    return cache


def fetch_clob_books(token_ids: list[str]) -> dict[str, dict]:
    """Kéo sổ lệnh CLOB (/books POST theo lô) cho các token đã qua bộ lọc."""
    sess = get_http_session()
    clean_tids = list(dict.fromkeys(t for t in token_ids if t))
    books: dict[str, dict] = {}
    if not clean_tids:
        return books

    batch_size = 50
    for i in range(0, len(clean_tids), batch_size):
        chunk = clean_tids[i : i + batch_size]
        payload = [{"token_id": t} for t in chunk]
        try:
            resp = sess.post(f"{CLOB_API_BASE}/books", json=payload, timeout=12)
            if resp.ok:
                data = resp.json()
                items = data if isinstance(data, list) else (data.get("data") or [])
                for b in items:
                    if isinstance(b, dict):
                        aid = str(b.get("asset_id") or b.get("token_id") or "").strip()
                        if aid:
                            books[aid] = b
        except Exception:
            pass

    return books


# ======================== PARSING & FILTER LOGIC ========================
def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        f = float(val)
        return default if math.isnan(f) or math.isinf(f) else f
    except Exception:
        return default


def to_epoch_seconds(raw_ts: Any) -> float | None:
    if raw_ts is None or raw_ts == "":
        return None
    try:
        val = float(raw_ts)
        if math.isnan(val) or math.isinf(val) or val <= 0:
            return None
        return val / 1000.0 if val > 1e11 else val
    except (ValueError, TypeError):
        pass
    try:
        dt = pd.to_datetime(raw_ts, utc=True)
        if pd.isna(dt):
            return None
        return float(dt.timestamp())
    except Exception:
        return None


def floor_to_tick(price: float, tick_size: float) -> float:
    tick = tick_size if (0.0 < tick_size <= 0.05) else 0.01
    floored = math.floor((price + 1e-9) / tick) * tick
    return max(tick, min(round(floored, 4), round(1.0 - tick, 4)))


def parse_time_info(raw_ts: Any, now_ts: float | None = None) -> tuple[str, float | None]:
    ts = to_epoch_seconds(raw_ts)
    if ts is None:
        return "—", None
    try:
        ref_now = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
        diff_secs = max(0.0, ref_now - ts)
        age_hours = diff_secs / 3600.0
        mins = int(diff_secs // 60)
        if mins < 1:
            return "Vừa xong ⚡", age_hours
        if mins < 60:
            return f"{mins}p trước", age_hours
        hours = mins // 60
        rem_mins = mins % 60
        if hours < 24:
            return f"{hours}h{rem_mins:02d}p trước", age_hours
        days = hours // 24
        return f"{days}d {hours % 24}h trước", age_hours
    except Exception:
        return "—", None


def format_start_countdown(start_ts: float | None, now_ts: float) -> tuple[bool, float | None, str]:
    if start_ts is None:
        return False, None, "—"
    secs = start_ts - now_ts
    if secs <= 0:
        mins_ago = int(abs(secs) // 60)
        if mins_ago < 60:
            return True, secs, f"🔴 LIVE ({mins_ago}p)"
        return True, secs, f"🔴 LIVE ({mins_ago // 60}h{mins_ago % 60:02d}p)"
    mins = int(secs // 60)
    if mins < 60:
        return False, secs, f"⏳ {mins}p nữa"
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 24:
        return False, secs, f"⏳ {hours}h{rem_mins:02d}p"
    days = hours // 24
    return False, secs, f"⏳ {days}d {hours % 24}h"


def calc_taker_breakeven_price(avg_p: float) -> float:
    """Giá Ask tối đa để Taker hòa vốn sau phí Sports 5% * p * (1 - p)."""
    if avg_p <= 0.0:
        return 0.01
    disc = max(0.0, 110.25 - 20.0 * avg_p)
    p_be = 10.5 - math.sqrt(disc)
    return max(0.01, min(p_be, 0.99))


def calc_dynamic_max_slip(base_slip_cents: float, avg_p: float) -> float:
    """Odds-Adjusted Slippage: tự siết ở vùng cửa trên để không mất >12% biên ăn."""
    if avg_p <= 0.0 or avg_p >= 1.0:
        return base_slip_cents
    odds_cap = round(12.0 * (1.0 - avg_p), 1)
    return min(base_slip_cents, max(0.5, odds_cap))


def normalize_team_name(name: str) -> str:
    clean_name = re.sub(r"\s+", " ", name).strip().lower()
    return TEAM_ALIASES.get(clean_name, clean_name)


def extract_team_pair(title: str) -> frozenset[str] | None:
    clean = re.sub(r"^(Counter-Strike|CS2)\s*:\s*", "", title, flags=re.IGNORECASE)
    clean = re.sub(
        r"^(Map\s*\d+\s*Rounds?\s*Handicap|Map\s*\d+\s*Winner|Map\s*Handicap|"
        r"Total\s*Maps|Match\s*Winner|Winner)\s*:\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    clean = re.sub(r"\([^)]*\)", "", clean)
    clean = re.split(r"\s+-\s+|\s+\|\s+", clean)[0].strip()
    m = re.split(r"\s+vs\.?\s+", clean, maxsplit=1, flags=re.IGNORECASE)
    if len(m) == 2:
        t1 = normalize_team_name(m[0])
        t2 = normalize_team_name(m[1])
        if len(t1) >= 2 and len(t2) >= 2:
            return frozenset({t1, t2})
    return None


def is_side_market_title(title: str) -> bool:
    """Phân biệt kèo phụ (Map Handicap, Map 1/2 Winner, O/U...) với kèo chính Match Winner."""
    return bool(SIDE_MARKET_RE.search(str(title or "")))


def matches_blocked_rule(
    combined_text: str,
    blocked_keywords: list[str],
) -> tuple[bool, str, bool]:
    """Trả về (is_blocked, reason, should_cross_block_event)."""
    if not blocked_keywords:
        return False, "", False
    txt = combined_text.lower()
    is_cct_sa = "cct south america" in txt or "cct sa" in txt

    for kw in blocked_keywords:
        if kw == "cct europe":
            if not is_cct_sa and (
                re.search(r"\bcct\b.{0,28}\beurope\b", txt)
                or re.search(r"\bcct[\s\-_]*eu\b", txt)
                or "cct europe" in txt
            ):
                return True, "CCT Europe", True
        elif kw in ("bo1", "(bo1)"):
            if re.search(r"\(\s*bo1\s*\)|\bbo1\b", txt):
                return True, "Chặn BO1", True
        elif kw in ("bo5", "(bo5)"):
            if re.search(r"\(\s*bo5\s*\)|\bbo5\b", txt):
                return True, "Chặn BO5", True
        elif kw and kw in txt:
            return True, kw, True
    return False, "", False


def matches_tier1_rule(combined_text: str, tier1_keywords: list[str]) -> tuple[bool, str]:
    if not tier1_keywords:
        return False, ""
    txt = combined_text.lower()
    for kw in tier1_keywords:
        if not kw:
            continue
        if len(kw) <= 4:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", txt):
                return True, kw.upper()
        else:
            if kw in txt:
                return True, kw.title()
    return False, ""


# ======================== CORE EVALUATION ENGINE ========================
def evaluate_cs2_positions(
    cfg: dict[str, Any],
    open_positions: list[dict],
    redeem_positions: list[dict],
) -> dict[str, Any]:
    all_cids = [
        str(p.get("condition_id") or p.get("conditionId") or "").strip()
        for p in open_positions
    ]
    all_tids = [
        str(p.get("token_id") or p.get("asset") or "").strip()
        for p in open_positions
    ]
    gamma_cache = fetch_gamma_events_meta(
        all_cids, all_tids, st.session_state["gamma_meta_cache"]
    )

    wallet = cfg["wallet"]
    base_multiplier = float(cfg["multiplier"])
    min_user_bet = float(cfg["min_user_bet"])
    base_max_cap = float(cfg["max_user_cap"])
    non_t1_factor = float(cfg.get("non_t1_factor", 0.00))
    side_market_mode = str(cfg.get("side_market_mode", "scale_to_main"))
    max_event_cap = float(cfg.get("max_event_cap", 0.0))
    max_slippage_cents = float(cfg["max_slippage_cents"])
    drop_warn_cents = float(cfg["drop_warn_cents"])
    min_underdog_prob = int(cfg.get("min_underdog_prob", 35))
    max_fav_prob = int(cfg["max_fav_prob"])
    block_50_60 = bool(cfg["block_50_60"])
    detect_hedge = bool(cfg["detect_hedge"])
    block_live = bool(cfg.get("block_live", True))
    stale_hours_limit = float(cfg.get("stale_hours_limit", 4.0))
    blocked_keywords = cfg["blocked_keywords"]
    tier1_keywords = cfg.get("tier1_keywords", [])
    now_ts = datetime.now(timezone.utc).timestamp()

    parsed_rows: list[dict] = []
    blocked_event_ids: dict[str, str] = {}
    blocked_team_pairs: dict[frozenset[str], str] = {}
    tier1_event_ids: dict[str, str] = {}
    tier1_team_pairs: dict[frozenset[str], str] = {}
    seen_pos_keys: set[str] = set()

    for p in open_positions:
        cid = str(p.get("condition_id") or p.get("conditionId") or "").strip()
        tid = str(p.get("token_id") or p.get("asset") or "").strip()
        title = str(p.get("title") or p.get("question") or "Unknown Market").strip()
        outcome = str(p.get("outcome") or p.get("side") or "").strip()
        slug = str(p.get("slug") or p.get("event_slug") or "").strip()

        pos_key = f"{wallet[:10]}_{cid}_{tid}_{outcome}"
        if pos_key in seen_pos_keys:
            continue
        seen_pos_keys.add(pos_key)

        meta = gamma_cache.get(cid, {})
        ev_id = str(meta.get("event_id") or "").strip()
        ev_title = str(meta.get("event_title") or "").strip()
        ev_slug = str(meta.get("event_slug") or "").strip()
        if not slug and ev_slug:
            slug = ev_slug
        gamma_unverified = not bool(ev_title or ev_slug)

        team_pair = extract_team_pair(title)
        if ev_id:
            event_group_key = f"eid:{ev_id}"
        elif ev_slug:
            event_group_key = f"slug:{ev_slug}"
        elif team_pair:
            event_group_key = "pair:" + "|".join(sorted(team_pair))
        else:
            event_group_key = f"cid:{cid}"

        start_ts = to_epoch_seconds(meta.get("game_start_time"))
        is_live, secs_to_start, start_countdown = format_start_countdown(start_ts, now_ts)

        avg_p = safe_float(p.get("avg_price") or p.get("avgPrice"), 0.0)
        cur_p = safe_float(p.get("current_price") or p.get("curPrice"), 0.0)
        cur_size = safe_float(p.get("current_size") or p.get("size"), 0.0)
        cur_val = safe_float(p.get("current_value") or p.get("currentValue"), 0.0)
        if cur_p <= 0 and cur_size > 0 and cur_val > 0:
            cur_p = cur_val / cur_size

        hist_entry_cost = safe_float(
            p.get("entry_cost_usdc") or p.get("initial_value") or p.get("initialValue"),
            0.0,
        )
        live_holding_cost = cur_size * avg_p if (cur_size > 0 and avg_p > 0) else 0.0
        active_cost = live_holding_cost if live_holding_cost > 0 else hist_entry_cost
        is_partial_exit = (
            hist_entry_cost > 0
            and live_holding_cost > 0
            and live_holding_cost < hist_entry_cost * PARTIAL_EXIT_RATIO
        )

        realized_pnl = safe_float(p.get("realized_pnl") or p.get("realizedPnl"), 0.0)
        unrealized_pnl = safe_float(p.get("unrealized_pnl") or p.get("unrealizedPnl"), 0.0)
        if unrealized_pnl == 0.0 and cur_val > 0 and active_cost > 0:
            unrealized_pnl = cur_val - active_cost
        total_pnl = realized_pnl + unrealized_pnl

        last_ts = (
            p.get("last_event_at")
            or p.get("updated_at")
            or p.get("created_at")
            or p.get("timestamp")
        )
        last_ago_str, last_age_hours = parse_time_info(last_ts, now_ts=now_ts)
        url = f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com"

        combined_text = f"{title} | {ev_title} | {slug} | {ev_slug}"
        is_blk, blk_reason, cross_blk = matches_blocked_rule(combined_text, blocked_keywords)
        is_t1, t1_tag = matches_tier1_rule(combined_text, tier1_keywords)
        is_side = is_side_market_title(title)

        if is_blk and cross_blk:
            if ev_id and ev_id not in blocked_event_ids:
                blocked_event_ids[ev_id] = blk_reason
            if team_pair and team_pair not in blocked_team_pairs:
                blocked_team_pairs[team_pair] = blk_reason

        if is_t1:
            if ev_id and ev_id not in tier1_event_ids:
                tier1_event_ids[ev_id] = t1_tag
            if team_pair and team_pair not in tier1_team_pairs:
                tier1_team_pairs[team_pair] = t1_tag

        parsed_rows.append(
            {
                "pos_key": pos_key,
                "condition_id": cid,
                "token_id": tid,
                "event_id": ev_id,
                "event_group_key": event_group_key,
                "title": title,
                "event_title": ev_title,
                "outcome": outcome,
                "slug": slug,
                "url": url,
                "is_side": is_side,
                "avg_price": avg_p,
                "cur_price": cur_p,
                "cur_value": cur_val,
                "entry_cost_usdc": active_cost,
                "hist_entry_cost_usdc": hist_entry_cost,
                "is_partial_exit": is_partial_exit,
                "total_pnl": total_pnl,
                "last_buy_ago": last_ago_str,
                "last_age_hours": last_age_hours,
                "is_live": is_live,
                "secs_to_start": secs_to_start,
                "start_countdown": start_countdown,
                "gamma_unverified": gamma_unverified,
                "is_blocked_direct": is_blk,
                "blocked_reason": blk_reason,
                "is_tier1": is_t1,
                "tier1_tag": t1_tag,
                "team_pair": team_pair,
            }
        )

    # Khóa chéo giải/thể thức chặn (gồm cả BO1/BO5) & Kế thừa nhãn Tier 1
    for row in parsed_rows:
        ev_id = row["event_id"]
        tp = row["team_pair"]

        if not row["is_blocked_direct"]:
            if ev_id and ev_id in blocked_event_ids:
                row["is_blocked_direct"] = True
                row["blocked_reason"] = f"Khóa chéo ({blocked_event_ids[ev_id]})"
            elif tp and tp in blocked_team_pairs:
                row["is_blocked_direct"] = True
                row["blocked_reason"] = f"Khóa chéo ({blocked_team_pairs[tp]})"

        if not row["is_tier1"]:
            if ev_id and ev_id in tier1_event_ids:
                row["is_tier1"] = True
                row["tier1_tag"] = tier1_event_ids[ev_id]
            elif tp and tp in tier1_team_pairs:
                row["is_tier1"] = True
                row["tier1_tag"] = tier1_team_pairs[tp]

        tier_scale = 1.0 if row["is_tier1"] else non_t1_factor
        row["tier_scale"] = tier_scale
        row["base_eff_mult"] = base_multiplier * tier_scale
        row["eff_max_cap"] = round(base_max_cap * tier_scale, 2)
        side_lbl = " • Phụ" if row["is_side"] else ""
        row["tier_badge"] = (
            f"🏆 T1 ({row['tier1_tag']}){side_lbl}"
            if row["is_tier1"]
            else f"T2/3 ({int(round(non_t1_factor * 100))}%){side_lbl}"
        )

    # Đếm số cửa đang mở thực chất trên cùng condition_id (chống Hedge 2 đầu)
    cid_outcomes: dict[str, set[str]] = {}
    for row in parsed_rows:
        if (
            not row["is_blocked_direct"]
            and row["condition_id"]
            and (row["entry_cost_usdc"] >= HEDGE_MIN_LEG_USDC or row["cur_value"] >= 10.0)
        ):
            cid_outcomes.setdefault(row["condition_id"], set()).add(row["outcome"])

    # Tính tổng vốn kèo chính (Main) theo từng trận để phục vụ Scale-to-Main cho kèo phụ
    main_cost_by_event: dict[str, float] = {}
    for row in parsed_rows:
        row["cid_outcome_cnt"] = (
            len(cid_outcomes.get(row["condition_id"], set())) if row["condition_id"] else 0
        )
        if (
            not row["is_side"]
            and not row["is_blocked_direct"]
            and not (detect_hedge and row["cid_outcome_cnt"] >= 2)
            and (0.02 < row["cur_price"] < 0.98)
        ):
            ek = row["event_group_key"]
            main_cost_by_event[ek] = main_cost_by_event.get(ek, 0.0) + row["entry_cost_usdc"]

    # Gán hệ số thực tế (áp Scale-to-Main Hướng 2 cho kèo phụ khi kèo chính chạm trần)
    for row in parsed_rows:
        ek = row["event_group_key"]
        base_m = row["base_eff_mult"]
        eff_cap = row["eff_max_cap"]
        main_cost = main_cost_by_event.get(ek, 0.0)
        row["main_cost_in_event"] = main_cost
        row["was_side_scaled"] = False

        if (
            row["is_side"]
            and side_market_mode == "scale_to_main"
            and main_cost > 0.0
            and eff_cap > 0.0
            and (main_cost * base_m > eff_cap)
        ):
            row["eff_multiplier"] = eff_cap / main_cost
            row["was_side_scaled"] = True
        else:
            row["eff_multiplier"] = base_m

    # Gom danh sách token đạt toàn bộ quy tắc để kéo CLOB /books 1 lần duy nhất
    candidate_tids: list[str] = []
    for row in parsed_rows:
        if row["is_blocked_direct"]:
            continue
        if detect_hedge and row["cid_outcome_cnt"] >= 2:
            continue
        if not (0.02 < row["cur_price"] < 0.98):
            continue
        if block_live and row["is_live"]:
            continue
        if row["tier_scale"] <= 0.0:
            continue
        if row["is_side"] and side_market_mode == "main_only":
            continue
        raw_bet = row["entry_cost_usdc"] * row["eff_multiplier"]
        if raw_bet < min_user_bet:
            continue
        avg_p = row["avg_price"]
        if avg_p <= 0.0 or avg_p < (min_underdog_prob / 100.0) or avg_p > (max_fav_prob / 100.0):
            continue
        if block_50_60 and (0.50 <= avg_p <= 0.60):
            continue
        candidate_tids.append(row["token_id"])

    books_map = fetch_clob_books(candidate_tids)

    passed_rows: list[dict] = []
    hedge_list: list[dict] = []
    blocked_list: list[dict] = []
    rejected_list: list[dict] = []
    dead_zero_count = 0

    for row in parsed_rows:
        cur_p = row["cur_price"]
        avg_p = row["avg_price"]
        active_cost = row["entry_cost_usdc"]
        eff_mult = row["eff_multiplier"]
        eff_cap = row["eff_max_cap"]
        raw_bet = active_cost * eff_mult
        final_bet = round(min(raw_bet, eff_cap), 2)
        is_settled = cur_p >= 0.98 or cur_p <= 0.02

        # 1. Giải / Thể thức chặn (gồm cả khóa chéo BO1/BO5)
        if row["is_blocked_direct"]:
            cond_notes = []
            if is_settled:
                cond_notes.append(f"Đã ngã ngũ {cur_p * 100:.0f}¢")
            if raw_bet < min_user_bet:
                cond_notes.append(f"< Min ${min_user_bet:.2f}")
            if avg_p < (min_underdog_prob / 100.0):
                cond_notes.append(f"< {min_underdog_prob}%")
            elif block_50_60 and (0.50 <= avg_p <= 0.60):
                cond_notes.append("Dải 50-60%")
            elif avg_p > (max_fav_prob / 100.0):
                cond_notes.append(f"> {max_fav_prob}%")
            row["raw_user_bet"] = round(active_cost * base_multiplier, 2)
            row["other_cond"] = (
                f"Đạt vốn & giá ({row['blocked_reason']})"
                if not cond_notes
                else f"{row['blocked_reason']} | {', '.join(cond_notes)}"
            )
            blocked_list.append(row)
            continue

        # 2. Hedge 2 đầu trên cùng condition_id
        if detect_hedge and row["cid_outcome_cnt"] >= 2:
            row["raw_user_bet"] = round(raw_bet, 2)
            row["hedge_note"] = (
                "Ví gốc mở >= 2 cửa cùng trận (Đã ngã ngũ)"
                if is_settled
                else "Ví gốc đang mở >= 2 cửa cùng trận"
            )
            hedge_list.append(row)
            continue

        # 3. Vị thế đã ngã ngũ (0¢ hoặc 100¢)
        if is_settled:
            if cur_p <= 0.02:
                dead_zero_count += 1
            row["reject_reason"] = f"Đã ngã ngũ (giá {cur_p * 100:.1f}¢)"
            rejected_list.append(row)
            continue

        # 4. Chặn trận đã Live (qua gameStartTime)
        if block_live and row["is_live"]:
            row["reject_reason"] = f"Đã qua giờ bắt đầu ({row['start_countdown']})"
            rejected_list.append(row)
            continue

        # 5. Chặn giải ngoài Tier 1 (khi non_t1_factor == 0)
        if row["tier_scale"] <= 0.0:
            row["reject_reason"] = "Giải ngoài Tier 1 (Đã tắt Non-T1 = 0%)"
            rejected_list.append(row)
            continue

        # 6. Chế độ chỉ đánh Kèo chính (nếu người dùng bật Main Only)
        if row["is_side"] and side_market_mode == "main_only":
            row["reject_reason"] = "Kèo phụ bị tắt (Đang ở chế độ Chỉ Kèo chính)"
            rejected_list.append(row)
            continue

        # 7. Ngưỡng vốn tối thiểu (sau phân tầng & Scale-to-Main)
        if raw_bet < min_user_bet:
            min_whale_req = min_user_bet / eff_mult if eff_mult > 0 else 0
            scale_note = " [Sau co tỷ lệ kèo chính]" if row["was_side_scaled"] else ""
            row["reject_reason"] = (
                f"[{row['tier_badge']}] Vốn ${active_cost:,.0f} "
                f"(< ${min_whale_req:,.0f}) -> ${raw_bet:.2f} < Min ${min_user_bet:.2f}{scale_note}"
            )
            rejected_list.append(row)
            continue

        # 8. Bộ lọc dải xác suất
        if avg_p <= 0.0:
            row["reject_reason"] = "Giá mua không hợp lệ (0¢)"
            rejected_list.append(row)
            continue
        if avg_p < (min_underdog_prob / 100.0):
            row["reject_reason"] = f"Cửa dưới quá sâu < {min_underdog_prob}% ({avg_p * 100:.1f}¢)"
            rejected_list.append(row)
            continue
        if avg_p > (max_fav_prob / 100.0):
            row["reject_reason"] = f"Kèo chắc ăn > {max_fav_prob}% ({avg_p * 100:.1f}¢)"
            rejected_list.append(row)
            continue
        if block_50_60 and (0.50 <= avg_p <= 0.60):
            row["reject_reason"] = f"Vùng cấm 50%–60% ({avg_p * 100:.1f}¢)"
            rejected_list.append(row)
            continue

        row["final_user_bet"] = final_bet
        passed_rows.append(row)

    # Tổng hợp vốn theo từng trận & áp Trần cả trận (nếu bật max_event_cap > 0)
    ev_totals: dict[str, float] = {}
    ev_counts: dict[str, int] = {}
    ev_scales: dict[str, float] = {}
    for row in passed_rows:
        ek = row["event_group_key"]
        ev_totals[ek] = ev_totals.get(ek, 0.0) + row["final_user_bet"]
        ev_counts[ek] = ev_counts.get(ek, 0) + 1
        ev_scales[ek] = max(ev_scales.get(ek, 0.0), row["tier_scale"])

    if max_event_cap > 0.0:
        for row in passed_rows:
            ek = row["event_group_key"]
            eff_ev_cap = max_event_cap * ev_scales.get(ek, 1.0)
            tot_ev = ev_totals.get(ek, 0.0)
            if tot_ev > eff_ev_cap > 0.0:
                row["final_user_bet"] = round(row["final_user_bet"] * (eff_ev_cap / tot_ev), 2)
                row["was_event_capped"] = True
            else:
                row["was_event_capped"] = False
        ev_totals = {}
        for row in passed_rows:
            ek = row["event_group_key"]
            ev_totals[ek] = ev_totals.get(ek, 0.0) + row["final_user_bet"]
    else:
        for row in passed_rows:
            row["was_event_capped"] = False

    valid_list: list[dict] = []
    slip_list: list[dict] = []

    for row in passed_rows:
        avg_p = row["avg_price"]
        cur_p = row["cur_price"]
        active_cost = row["entry_cost_usdc"]
        final_bet = row["final_user_bet"]
        ek = row["event_group_key"]

        eff_max_slip_cents = calc_dynamic_max_slip(max_slippage_cents, avg_p)
        max_limit_price = min(avg_p + (eff_max_slip_cents / 100.0), 0.99)
        max_limit_cents = round(max_limit_price * 100.0, 1)

        taker_be_price = calc_taker_breakeven_price(avg_p)
        taker_be_cents = round(taker_be_price * 100.0, 1)

        book = books_map.get(row["token_id"], {})
        tick_size = safe_float(book.get("tick_size"), 0.01)
        if tick_size <= 0.0 or tick_size > 0.05:
            tick_size = 0.01

        asks_raw = book.get("asks") or []
        parsed_asks: list[tuple[float, float]] = []
        for a in asks_raw:
            ap = safe_float(a.get("price"), 0.0)
            asz = safe_float(a.get("size"), 0.0)
            if ap > 0 and asz > 0:
                parsed_asks.append((ap, asz))
        parsed_asks.sort(key=lambda x: x[0])

        bids_raw = book.get("bids") or []
        best_bid = max(
            (safe_float(b.get("price"), 0.0) for b in bids_raw if safe_float(b.get("size"), 0.0) > 0),
            default=0.0,
        )

        notes: list[str] = []
        if row["was_side_scaled"]:
            notes.append(f"⚖️ Co theo kèo chính (${row['main_cost_in_event']:,.0f})")
        if ev_counts.get(ek, 1) >= 2:
            cap_txt = " [Đã ép trần]" if row["was_event_capped"] else ""
            notes.append(f"🔥 Gộp trận ({ev_counts[ek]} chân • ${ev_totals[ek]:.0f}{cap_txt})")
        if row["is_partial_exit"]:
            exit_pct = (1.0 - active_cost / max(row["hist_entry_cost_usdc"], 1.0)) * 100.0
            notes.append(f"⚠️ Ví đã xả ~{exit_pct:.0f}% vị thế")
        if row["gamma_unverified"]:
            notes.append("⚠️ Chưa xác minh Gamma")
        if row["secs_to_start"] is not None and 0 < row["secs_to_start"] <= 1800:
            notes.append("⏰ Sắp bắn (<30p)")
        if eff_max_slip_cents < max_slippage_cents - 1e-6:
            notes.append(f"📐 Siết trượt giá cửa trên (≤+{eff_max_slip_cents:.1f}¢)")

        if parsed_asks:
            best_ask = parsed_asks[0][0]
            avail_liq_usdc = sum(
                ap * asz for ap, asz in parsed_asks if ap <= max_limit_price + 1e-6
            )
            taker_liq_usdc = sum(
                ap * asz for ap, asz in parsed_asks if ap <= taker_be_price + 1e-6
            )
            exec_price = best_ask
            is_empty_ask = False
        else:
            avail_liq_usdc = 0.0
            taker_liq_usdc = 0.0
            exec_price = cur_p if (0.02 < cur_p < 0.98) else avg_p
            is_empty_ask = True

        slippage_cents = round((exec_price - avg_p) * 100.0, 1)
        drop_cents = round((avg_p - exec_price) * 100.0, 1)
        is_slippage_over = (not is_empty_ask) and (slippage_cents > eff_max_slip_cents)

        last_age_h = row.get("last_age_hours")
        is_stale_chasing = (
            last_age_h is not None
            and last_age_h > stale_hours_limit
            and slippage_cents > 0.5
        )
        if row["secs_to_start"] is None and last_age_h is not None and last_age_h >= 12.0:
            notes.append("⚠️ Thiếu giờ bắn & Tín hiệu >12h — Check Live kỹ")

        if is_stale_chasing:
            raw_rec = min(avg_p, max_limit_price)
            if not is_empty_ask:
                raw_rec = min(raw_rec, exec_price - tick_size)
        elif not is_empty_ask and not is_slippage_over:
            target_bid = (best_bid + tick_size) if best_bid > 0 else (exec_price - tick_size)
            raw_rec = min(target_bid, exec_price - tick_size, max_limit_price)
        else:
            target_bid = (best_bid + tick_size) if best_bid > 0 else max_limit_price
            raw_rec = min(target_bid, max_limit_price)
            if not is_empty_ask:
                raw_rec = min(raw_rec, exec_price - tick_size)

        rec_limit_price = floor_to_tick(raw_rec, tick_size)
        rec_limit_cents = round(rec_limit_price * 100.0, 1)

        is_taker_price_ok = (not is_empty_ask) and (exec_price <= taker_be_price + 1e-6)
        is_taker_ok = is_taker_price_ok and (taker_liq_usdc >= final_bet)

        if is_empty_ask:
            notes.insert(0, f"📋 TRỐNG ASK (Kê {rec_limit_cents:.1f}¢)")
        elif is_slippage_over:
            notes.insert(0, f"🟡 KÊ LIMIT CHỜ ({rec_limit_cents:.1f}¢)")
        elif is_stale_chasing:
            notes.insert(0, f"⏳ TÍN HIỆU CŨ ({last_age_h:.1f}h) — KÊ LIMIT ({rec_limit_cents:.1f}¢)")
        elif is_taker_ok:
            notes.insert(0, "⚡ TAKER OK")
        elif is_taker_price_ok:
            notes.insert(0, f"🎯 KÊ LIMIT ({rec_limit_cents:.1f}¢) • Taker mỏng (${taker_liq_usdc:.2f})")
        else:
            notes.insert(0, f"🎯 KÊ LIMIT ({rec_limit_cents:.1f}¢)")

        if last_age_h is not None and last_age_h > stale_hours_limit and not is_stale_chasing:
            notes.append(f"⏳ Ví dừng gom {last_age_h:.1f}h trước")
        if drop_cents > drop_warn_cents:
            notes.append(f"⚠️ Tụt >{drop_warn_cents:.0f}¢")
        if not is_empty_ask and not is_slippage_over and avail_liq_usdc < final_bet:
            notes.append(f"💧 Ask mỏng (${avail_liq_usdc:.2f})")

        est_shares = final_bet / max(rec_limit_price, 0.01)
        needs_limit = is_empty_ask or is_slippage_over or is_stale_chasing or (not is_taker_ok)
        if needs_limit and est_shares < 5.0:
            min_limit_usdc = 5.0 * max(rec_limit_price, 0.01)
            notes.append(f"⚠️ Limit cần >=5sh (~${min_limit_usdc:.2f})")

        row["best_bid_price"] = best_bid
        row["exec_price"] = exec_price
        row["slippage_cents"] = slippage_cents
        row["taker_be_cents"] = taker_be_cents
        row["rec_limit_cents"] = rec_limit_cents
        row["max_limit_cents"] = max_limit_cents
        row["avail_liq_usdc"] = round(avail_liq_usdc, 2)
        row["taker_liq_usdc"] = round(taker_liq_usdc, 2)
        row["base_action_note"] = " | ".join(notes)

        if is_slippage_over:
            slip_list.append(row)
        else:
            valid_list.append(row)

    return {
        "valid": pd.DataFrame(valid_list),
        "slip": pd.DataFrame(slip_list),
        "hedge": pd.DataFrame(hedge_list),
        "blocked": pd.DataFrame(blocked_list),
        "rejected": pd.DataFrame(rejected_list),
        "redeemable_count": len(redeem_positions),
        "dead_zero_count": dead_zero_count,
    }


def apply_scale_in_state(
    df: pd.DataFrame,
    entered_amounts: dict[str, float],
    min_user_bet: float,
) -> tuple[pd.DataFrame, bool]:
    """Tính toán trạng thái Scale-In (DCA) cho từng dòng."""
    if df.empty:
        return df, False

    did_migrate = False
    entered_flags: list[bool] = []
    bet_to_place_list: list[float] = []
    action_notes: list[str] = []

    for _, r in df.iterrows():
        pk = r["pos_key"]
        target_bet = float(r["final_user_bet"])
        base_note = str(r["base_action_note"])

        if pk in entered_amounts:
            prev_amt = float(entered_amounts[pk])
            if prev_amt < 0:
                entered_amounts[pk] = target_bet
                prev_amt = target_bet
                did_migrate = True

            delta_bet = round(target_bet - prev_amt, 2)
            if delta_bet >= min_user_bet - 1e-6:
                entered_flags.append(False)
                bet_to_place_list.append(delta_bet)
                action_notes.append(
                    f"➕ BƠM THÊM +${delta_bet:.2f} (Đã vào ${prev_amt:.2f}) | {base_note}"
                )
            elif delta_bet > 0.01:
                entered_flags.append(True)
                bet_to_place_list.append(0.0)
                action_notes.append(
                    f"✅ Đã vào ${prev_amt:.2f} (Dư nhỏ +${delta_bet:.2f} < Min) | {base_note}"
                )
            else:
                entered_flags.append(True)
                bet_to_place_list.append(0.0)
                action_notes.append(f"✅ Đã đủ vốn (${prev_amt:.2f}) | {base_note}")
        else:
            entered_flags.append(False)
            bet_to_place_list.append(target_bet)
            action_notes.append(base_note)

    out = df.copy()
    out["entered"] = entered_flags
    out["bet_to_place"] = bet_to_place_list
    out["action_note"] = action_notes
    out = out.sort_values(by=["entered", "bet_to_place"], ascending=[True, False]).reset_index(drop=True)
    return out, did_migrate


# ======================== SESSION STATE INIT ========================
if "entered_amounts" not in st.session_state:
    st.session_state["entered_amounts"] = load_persisted_amounts()
if "editor_ver" not in st.session_state:
    st.session_state["editor_ver"] = 0
if "scan_results" not in st.session_state:
    st.session_state["scan_results"] = None
if "last_scan_time" not in st.session_state:
    st.session_state["last_scan_time"] = None
if "gamma_meta_cache" not in st.session_state:
    st.session_state["gamma_meta_cache"] = {}


# ======================== SIDEBAR CONFIG (CS2 ONLY) ========================
with st.sidebar:
    st.header("🎮 Cấu Hình Chiến Lược CS2")

    cs2_wallet_raw = st.text_input(
        "Địa chỉ ví CS2 Whale",
        value=DEFAULT_CS2_WALLET,
        key="w_cs2",
    ).strip()

    cs2_mult = st.number_input(
        "Hệ số nhân vốn (Tier 1 = 100%)",
        min_value=0.00001,
        max_value=1.0,
        value=0.00100,
        step=0.00010,
        format="%.5f",
        key="m_cs2",
    )
    c1, c2 = st.columns(2)
    cs2_min_bet = c1.number_input(
        "Min lệnh ($)",
        min_value=0.1,
        value=2.00,
        step=0.5,
        key="min_cs2",
    )
    cs2_max_cap = c2.number_input(
        "Trần / kèo ($)",
        min_value=1.0,
        value=20.00,
        step=1.0,
        key="max_cs2",
    )

    st.divider()
    st.subheader("🏆 Hạng Giải & Kèo Phụ")
    cs2_non_t1_factor = st.slider(
        "Hệ số giải ngoài Tier 1 (0.00 = Chỉ đánh T1)",
        min_value=0.00,
        max_value=1.00,
        value=0.00,
        step=0.10,
        key="nt1_factor_cs2",
        help="Mặc định 0.00: tắt hoàn toàn giải ngoài Tier 1 (chỉ đánh giải T1 LAN).",
    )
    side_mode_label = st.radio(
        "Chế độ Kèo phụ (Map Handicap, Map 1/2...)",
        options=[
            "BO3 + Kèo phụ (Co tỷ lệ theo kèo chính)",
            "Chỉ Kèo chính (Tắt hẳn kèo phụ)",
        ],
        index=0,
        key="side_mode_cs2",
        help="Mặc định co tỷ lệ kèo phụ theo kèo chính khi kèo chính vượt trần $20; nếu trận chỉ có kèo phụ vẫn nhân theo hệ số gốc.",
    )
    side_market_mode = (
        "scale_to_main" if side_mode_label.startswith("BO3") else "main_only"
    )
    cs2_tier1_kw = st.text_input(
        "Từ khóa giải Tier 1 LAN (100% size)",
        value=DEFAULT_TIER1_KW,
        key="t1_kw_cs2",
        help="Tự động kế thừa nhãn Tier 1 sang các kèo phụ cùng trận.",
    )
    cs2_max_event_cap = st.number_input(
        "Trần tối đa / 1 trận ($, 0 = Tắt)",
        min_value=0.0,
        value=0.0,
        step=5.0,
        key="ev_cap_cs2",
        help="Để 0 nếu dùng Scale-to-Main tự nhiên. Nhập >0 nếu muốn ép cứng tổng cả trận.",
    )

    st.divider()
    cs2_slip = st.slider(
        "Trượt giá Maker cơ sở (¢)",
        0.5,
        10.0,
        2.5,
        0.5,
        key="slip_cs2",
        help="Tự siết chặt ở vùng cửa trên theo công thức min(Slip, 12 × (1 - P_whale)).",
    )
    cs2_drop_warn = st.slider("Cảnh báo giá tụt sâu (¢)", 2.0, 15.0, 5.0, 1.0, key="drop_cs2")
    cs2_stale_hours = st.slider(
        "Ngưỡng tín hiệu cũ (giờ)",
        1.0,
        12.0,
        4.0,
        0.5,
        key="stale_cs2",
        help="Nếu ví gốc dừng gom quá số giờ này và giá Ask đã tăng, khóa Taker và chỉ kê Limit.",
    )
    cs2_min_prob = st.slider(
        "Sàn kèo cửa dưới tối thiểu (%)",
        5,
        45,
        35,
        5,
        key="min_prob_cs2",
    )
    cs2_max_fav = st.slider(
        "Chặn kèo chắc ăn trên (%)",
        65,
        99,
        70,
        5,
        key="fav_cs2",
    )
    cs2_block_50_60 = st.checkbox(
        "Chặn dải 50% – 60%",
        value=False,
        key="b5060_cs2",
        help="Tắt mặc định cho Stiff-Desktop vì dải 50–60% trên T1 đang có lợi nhuận tốt.",
    )
    detect_hedge = st.checkbox("Chặn kèo ví gốc Hedge 2 đầu", value=True, key="hedge_cs2")
    block_live = st.checkbox(
        "Chặn kèo đã Live (qua gameStartTime)",
        value=True,
        key="live_cs2",
    )
    cs2_blocked_kw = st.text_input(
        "Giải / thể thức chặn (khóa chéo cả kèo phụ)",
        value="CCT Europe, BO1, BO5",
        key="blk_cs2",
    )

    t1_min_w = cs2_min_bet / cs2_mult if cs2_mult > 0 else 0
    t1_max_w = cs2_max_cap / cs2_mult if cs2_mult > 0 else 0
    if cs2_non_t1_factor > 0:
        nt1_mult = cs2_mult * cs2_non_t1_factor
        nt1_min_w = cs2_min_bet / nt1_mult if nt1_mult > 0 else 0
        nt1_cap = cs2_max_cap * cs2_non_t1_factor
        nt1_txt = f"• **Ngoài T1 ({int(round(cs2_non_t1_factor * 100))}%):** ví `${nt1_min_w:,.0f}–${t1_max_w:,.0f}` → `${cs2_min_bet:.0f}–${nt1_cap:.0f}`"
    else:
        nt1_txt = "• **Ngoài T1:** Đã tắt hoàn toàn (`0%`)"
    st.caption(
        f"• **Tier 1:** ví `${t1_min_w:,.0f}–${t1_max_w:,.0f}` → `${cs2_min_bet:.0f}–${cs2_max_cap:.0f}`\n"
        f"{nt1_txt}"
    )

    st.divider()
    if st.session_state["entered_amounts"]:
        if st.button(
            f"🧹 Xóa dấu Đã vào ({len(st.session_state['entered_amounts'])})",
            use_container_width=True,
        ):
            st.session_state["entered_amounts"] = {}
            st.session_state["editor_ver"] += 1
            persist_entered_amounts({}, active_keys=set())
            st.rerun()


current_cfg: dict[str, Any] = {
    "wallet": cs2_wallet_raw.lower(),
    "multiplier": float(cs2_mult),
    "min_user_bet": float(cs2_min_bet),
    "max_user_cap": float(cs2_max_cap),
    "non_t1_factor": float(cs2_non_t1_factor),
    "side_market_mode": side_market_mode,
    "max_event_cap": float(cs2_max_event_cap),
    "max_slippage_cents": float(cs2_slip),
    "drop_warn_cents": float(cs2_drop_warn),
    "stale_hours_limit": float(cs2_stale_hours),
    "min_underdog_prob": int(cs2_min_prob),
    "max_fav_prob": int(cs2_max_fav),
    "block_50_60": bool(cs2_block_50_60),
    "detect_hedge": bool(detect_hedge),
    "block_live": bool(block_live),
    "blocked_keywords": [k.strip().lower() for k in cs2_blocked_kw.split(",") if k.strip()],
    "tier1_keywords": [k.strip().lower() for k in cs2_tier1_kw.split(",") if k.strip()],
}
current_cfg_sig = hashlib.md5(
    json.dumps(current_cfg, sort_keys=True).encode("utf-8")
).hexdigest()


# ======================== MAIN UI ========================
st.title("🎮 Trạm Quét Tín Hiệu Copy-Trade CS2")

col_btn, col_time = st.columns([2, 3])
scan_clicked = col_btn.button(
    "🚀 QUÉT TÍN HIỆU CS2 NGAY", type="primary", use_container_width=True
)

if scan_clicked or st.session_state["scan_results"] is None:
    if not EVM_ADDR_RE.match(cs2_wallet_raw):
        st.error("Địa chỉ ví CS2 chưa đúng định dạng 42 ký tự 0x...")
    else:
        with st.spinner("Đang kéo dữ liệu Polymarket Data API v2, Gamma & Sổ lệnh CLOB..."):
            try:
                open_pos = fetch_positions_by_status(
                    current_cfg["wallet"], "OPEN", max_pages=25, page_limit=500
                )
                redeem_pos = fetch_positions_by_status(
                    current_cfg["wallet"], "REDEEMABLE", max_pages=1, page_limit=100
                )

                res = evaluate_cs2_positions(current_cfg, open_pos, redeem_pos)
                res["wallet"] = current_cfg["wallet"]
                res["cfg_sig"] = current_cfg_sig
                res["min_user_bet"] = cs2_min_bet
                st.session_state["scan_results"] = res
                st.session_state["last_scan_time"] = datetime.now(VN_TZ).strftime(
                    "%H:%M:%S %d/%m/%Y (GMT+7)"
                )

                active_keys: set[str] = set()
                for k_df in ("valid", "slip"):
                    if not res[k_df].empty:
                        active_keys.update(res[k_df]["pos_key"].tolist())
                st.session_state["entered_amounts"] = load_persisted_amounts(active_keys)
            except Exception as exc:
                st.error(f"Lỗi kết nối Polymarket API: {exc}")

if st.session_state["last_scan_time"]:
    w_addr = (st.session_state["scan_results"] or {}).get("wallet", "")
    w_badge = f" • Ví: {w_addr[:8]}...{w_addr[-4:]}" if w_addr else ""
    col_time.info(f"🕒 Cập nhật: **{st.session_state['last_scan_time']}**{w_badge}")

res = st.session_state["scan_results"]
if res is not None:
    if res.get("cfg_sig") != current_cfg_sig:
        st.warning(
            "⚠️ Bạn vừa thay đổi tham số trên Sidebar — hãy bấm **🚀 QUÉT TÍN HIỆU CS2 NGAY** để đồng bộ lại quy mô vốn & bộ lọc."
        )

    scan_min_bet = float(res.get("min_user_bet", cs2_min_bet))
    entered_map: dict[str, float] = st.session_state["entered_amounts"]
    valid_df, mig_v = apply_scale_in_state(res["valid"], entered_map, scan_min_bet)
    slip_df, mig_s = apply_scale_in_state(res["slip"], entered_map, scan_min_bet)

    hedge_df: pd.DataFrame = res["hedge"].copy()
    blocked_df: pd.DataFrame = res["blocked"].copy()
    rejected_df: pd.DataFrame = res["rejected"].copy()
    redeem_cnt: int = res["redeemable_count"]
    dead_zero_cnt: int = res.get("dead_zero_count", 0)

    active_keys_all: set[str] = set()
    if not valid_df.empty:
        active_keys_all.update(valid_df["pos_key"].tolist())
    if not slip_df.empty:
        active_keys_all.update(slip_df["pos_key"].tolist())

    if mig_v or mig_s:
        persist_entered_amounts(entered_map, active_keys_all)

    remaining_capital = 0.0
    actionable_valid_cnt = 0
    if not valid_df.empty:
        unfilled_mask = ~valid_df["entered"]
        remaining_capital = float(valid_df.loc[unfilled_mask, "bet_to_place"].sum())
        actionable_valid_cnt = int(unfilled_mask.sum())

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("🟢 Kèo cần vào / bơm thêm", f"{actionable_valid_cnt} / {len(valid_df)}")
    m2.metric("💰 Vốn cần thêm ($)", f"${remaining_capital:.2f}")
    m3.metric("🟡 Quá trượt giá (Limit)", len(slip_df))
    m4.metric("🚫 Giải / Thể thức chặn", len(blocked_df))
    m5.metric("🏆 Chờ Redeem / Xác 0¢", f"{redeem_cnt} / {dead_zero_cnt}")

    st.divider()

    # --- MỤC 1: KÈO HỢP LỆ ĐỂ VÀO LỆNH NGAY ---
    st.subheader(f"🟢 1. Kèo Hợp Lệ Để Vào Lệnh Ngay ({len(valid_df)})")
    if valid_df.empty:
        st.info("Hiện chưa có kèo CS2 Tier 1 nào khớp đủ quy tắc và nằm trong ngưỡng trượt giá Maker.")
    else:
        disp_valid = valid_df[
            [
                "pos_key", "entered", "tier_badge", "title", "outcome",
                "bet_to_place", "final_user_bet", "action_note",
                "avg_price", "best_bid_price", "exec_price", "slippage_cents",
                "taker_be_cents", "rec_limit_cents", "max_limit_cents",
                "taker_liq_usdc", "avail_liq_usdc", "entry_cost_usdc",
                "start_countdown", "last_buy_ago", "url",
            ]
        ].copy()
        disp_valid["avg_price"] = (disp_valid["avg_price"] * 100.0).round(1)
        disp_valid["best_bid_price"] = (disp_valid["best_bid_price"] * 100.0).round(1)
        disp_valid["exec_price"] = (disp_valid["exec_price"] * 100.0).round(1)

        edited_valid = st.data_editor(
            disp_valid,
            key=f"valid_editor_{st.session_state['editor_ver']}",
            use_container_width=True,
            hide_index=True,
            column_order=[
                "entered", "tier_badge", "title", "outcome",
                "bet_to_place", "final_user_bet", "action_note",
                "avg_price", "best_bid_price", "exec_price", "slippage_cents",
                "taker_be_cents", "rec_limit_cents", "max_limit_cents",
                "taker_liq_usdc", "avail_liq_usdc", "entry_cost_usdc",
                "start_countdown", "last_buy_ago", "url",
            ],
            column_config={
                "entered": st.column_config.CheckboxColumn("✅ Đã vào", default=False),
                "tier_badge": st.column_config.TextColumn("Hạng giải", width="small"),
                "title": st.column_config.TextColumn("Trận đấu / Kèo", width="medium"),
                "outcome": st.column_config.TextColumn("Cửa chọn", width="small"),
                "bet_to_place": st.column_config.NumberColumn("Vào kỳ này ($)", format="$%.2f"),
                "final_user_bet": st.column_config.NumberColumn("Tổng mục tiêu ($)", format="$%.2f"),
                "action_note": st.column_config.TextColumn("Chế độ khớp lệnh", width="medium"),
                "avg_price": st.column_config.NumberColumn("Giá ví gốc (¢)", format="%.1f¢"),
                "best_bid_price": st.column_config.NumberColumn("Best Bid (¢)", format="%.1f¢"),
                "exec_price": st.column_config.NumberColumn("Best Ask (¢)", format="%.1f¢"),
                "slippage_cents": st.column_config.NumberColumn("Trượt giá (¢)", format="%+.1f¢"),
                "taker_be_cents": st.column_config.NumberColumn("⚡ Hòa vốn Taker (¢)", format="%.1f¢"),
                "rec_limit_cents": st.column_config.NumberColumn("🎯 Giá kê Limit (¢)", format="%.1f¢"),
                "max_limit_cents": st.column_config.NumberColumn("🛑 Trần Maker (¢)", format="%.1f¢"),
                "taker_liq_usdc": st.column_config.NumberColumn("Thanh khoản Taker ($)", format="$%.2f"),
                "avail_liq_usdc": st.column_config.NumberColumn("Thanh khoản Ask ($)", format="$%.2f"),
                "entry_cost_usdc": st.column_config.NumberColumn("Vốn ví đang giữ ($)", format="$%,.0f"),
                "start_countdown": st.column_config.TextColumn("Giờ bắn", width="small"),
                "last_buy_ago": st.column_config.TextColumn("Cập nhật", width="small"),
                "url": st.column_config.LinkColumn("Polymarket", display_text="Mở kèo ↗"),
            },
            disabled=[c for c in disp_valid.columns if c != "entered"],
        )

        new_checked_valid = set(edited_valid.loc[edited_valid["entered"], "pos_key"].tolist())
        old_checked_valid = set(disp_valid.loc[disp_valid["entered"], "pos_key"].tolist())
        if new_checked_valid != old_checked_valid:
            target_lookup = dict(zip(disp_valid["pos_key"], disp_valid["final_user_bet"]))
            for pk in new_checked_valid - old_checked_valid:
                entered_map[pk] = float(target_lookup.get(pk, 0.0))
            for pk in old_checked_valid - new_checked_valid:
                entered_map.pop(pk, None)
            st.session_state["entered_amounts"] = entered_map
            st.session_state["editor_ver"] += 1
            persist_entered_amounts(entered_map, active_keys_all)
            st.rerun()

    # --- MỤC 2: KÈO ĐẠT ĐIỀU KIỆN NHƯNG QUÁ TRƯỢT GIÁ ASK ---
    if not slip_df.empty:
        st.subheader(f"🟡 2. Kèo Đạt Điều Kiện Nhưng Quá Trượt Giá Ask ({len(slip_df)})")
        disp_slip = slip_df[
            [
                "pos_key", "entered", "tier_badge", "title", "outcome",
                "bet_to_place", "final_user_bet", "action_note",
                "avg_price", "best_bid_price", "exec_price", "slippage_cents",
                "taker_be_cents", "rec_limit_cents", "max_limit_cents",
                "entry_cost_usdc", "start_countdown", "last_buy_ago", "url",
            ]
        ].copy()
        disp_slip["avg_price"] = (disp_slip["avg_price"] * 100.0).round(1)
        disp_slip["best_bid_price"] = (disp_slip["best_bid_price"] * 100.0).round(1)
        disp_slip["exec_price"] = (disp_slip["exec_price"] * 100.0).round(1)

        edited_slip = st.data_editor(
            disp_slip,
            key=f"slip_editor_{st.session_state['editor_ver']}",
            use_container_width=True,
            hide_index=True,
            column_order=[
                "entered", "tier_badge", "title", "outcome",
                "bet_to_place", "final_user_bet", "action_note",
                "avg_price", "best_bid_price", "exec_price", "slippage_cents",
                "taker_be_cents", "rec_limit_cents", "max_limit_cents",
                "entry_cost_usdc", "start_countdown", "last_buy_ago", "url",
            ],
            column_config={
                "entered": st.column_config.CheckboxColumn("✅ Đã kê Limit", default=False),
                "tier_badge": st.column_config.TextColumn("Hạng giải", width="small"),
                "title": st.column_config.TextColumn("Trận đấu / Kèo", width="medium"),
                "outcome": st.column_config.TextColumn("Cửa chọn", width="small"),
                "bet_to_place": st.column_config.NumberColumn("Vào kỳ này ($)", format="$%.2f"),
                "final_user_bet": st.column_config.NumberColumn("Tổng mục tiêu ($)", format="$%.2f"),
                "action_note": st.column_config.TextColumn("Ghi chú", width="medium"),
                "avg_price": st.column_config.NumberColumn("Giá ví gốc (¢)", format="%.1f¢"),
                "best_bid_price": st.column_config.NumberColumn("Best Bid (¢)", format="%.1f¢"),
                "exec_price": st.column_config.NumberColumn("Best Ask (¢)", format="%.1f¢"),
                "slippage_cents": st.column_config.NumberColumn("Trượt giá (¢)", format="%+.1f¢"),
                "taker_be_cents": st.column_config.NumberColumn("⚡ Hòa vốn Taker (¢)", format="%.1f¢"),
                "rec_limit_cents": st.column_config.NumberColumn("🎯 Giá kê Limit (¢)", format="%.1f¢"),
                "max_limit_cents": st.column_config.NumberColumn("🛑 Trần Maker (¢)", format="%.1f¢"),
                "entry_cost_usdc": st.column_config.NumberColumn("Vốn ví đang giữ ($)", format="$%,.0f"),
                "start_countdown": st.column_config.TextColumn("Giờ bắn", width="small"),
                "last_buy_ago": st.column_config.TextColumn("Cập nhật", width="small"),
                "url": st.column_config.LinkColumn("Polymarket", display_text="Mở kèo ↗"),
            },
            disabled=[c for c in disp_slip.columns if c != "entered"],
        )

        new_checked_slip = set(edited_slip.loc[edited_slip["entered"], "pos_key"].tolist())
        old_checked_slip = set(disp_slip.loc[disp_slip["entered"], "pos_key"].tolist())
        if new_checked_slip != old_checked_slip:
            target_lookup = dict(zip(disp_slip["pos_key"], disp_slip["final_user_bet"]))
            for pk in new_checked_slip - old_checked_slip:
                entered_map[pk] = float(target_lookup.get(pk, 0.0))
            for pk in old_checked_slip - new_checked_slip:
                entered_map.pop(pk, None)
            st.session_state["entered_amounts"] = entered_map
            st.session_state["editor_ver"] += 1
            persist_entered_amounts(entered_map, active_keys_all)
            st.rerun()

    # --- MỤC 3: CẢNH BÁO VÍ GỐC ĐANG HEDGE 2 ĐẦU ---
    if not hedge_df.empty:
        st.subheader(f"🟠 3. Cảnh Báo Ví Gốc Đang Hedge 2 Đầu ({len(hedge_df)})")
        disp_hedge = hedge_df[
            ["title", "outcome", "entry_cost_usdc", "raw_user_bet", "avg_price", "cur_price", "hedge_note", "url"]
        ].copy()
        disp_hedge["avg_price"] = (disp_hedge["avg_price"] * 100.0).round(1)
        disp_hedge["cur_price"] = (disp_hedge["cur_price"] * 100.0).round(1)
        st.dataframe(
            disp_hedge,
            use_container_width=True,
            hide_index=True,
            column_config={
                "title": "Trận đấu",
                "outcome": "Cửa",
                "entry_cost_usdc": st.column_config.NumberColumn("Vốn ví đang giữ ($)", format="$%,.0f"),
                "raw_user_bet": st.column_config.NumberColumn("Quy đổi ($)", format="$%.2f"),
                "avg_price": st.column_config.NumberColumn("Giá mua (¢)", format="%.1f¢"),
                "cur_price": st.column_config.NumberColumn("Giá hiện tại (¢)", format="%.1f¢"),
                "hedge_note": "Lý do chặn",
                "url": st.column_config.LinkColumn("Polymarket", display_text="Mở kèo ↗"),
            },
        )

    # --- MỤC 4: BẢNG THEO DÕI RIÊNG GIẢI / THỂ THỨC CHẶN ---
    if not blocked_df.empty:
        st.subheader(f"🚫 4. Bảng Theo Dõi Riêng: Giải / Thể Thức Chặn ({len(blocked_df)})")
        disp_blk = blocked_df[
            ["title", "outcome", "entry_cost_usdc", "raw_user_bet", "other_cond", "avg_price", "cur_price", "total_pnl", "url"]
        ].copy()
        disp_blk["avg_price"] = (disp_blk["avg_price"] * 100.0).round(1)
        disp_blk["cur_price"] = (disp_blk["cur_price"] * 100.0).round(1)
        st.dataframe(
            disp_blk,
            use_container_width=True,
            hide_index=True,
            column_config={
                "title": "Trận đấu (Chặn)",
                "outcome": "Cửa",
                "entry_cost_usdc": st.column_config.NumberColumn("Vốn ví đang giữ ($)", format="$%,.0f"),
                "raw_user_bet": st.column_config.NumberColumn("Quy đổi ($)", format="$%.2f"),
                "other_cond": "Đánh giá điều kiện khác",
                "avg_price": st.column_config.NumberColumn("Giá ví gốc (¢)", format="%.1f¢"),
                "cur_price": st.column_config.NumberColumn("Giá hiện tại (¢)", format="%.1f¢"),
                "total_pnl": st.column_config.NumberColumn("PnL tạm tính ví gốc ($)", format="$%+,.2f"),
                "url": st.column_config.LinkColumn("Polymarket", display_text="Mở kèo ↗"),
            },
        )

    # --- MỤC 5: CÁC KÈO BỊ LOẠI BỞI BỘ LỌC ---
    if not rejected_df.empty:
        with st.expander(f"⚪ 5. Xem Danh Sách Kèo Đã Loại Bỏ ({len(rejected_df)})", expanded=False):
            disp_rej = rejected_df[
                ["tier_badge", "title", "outcome", "entry_cost_usdc", "avg_price", "cur_price", "reject_reason"]
            ].copy()
            disp_rej["avg_price"] = (disp_rej["avg_price"] * 100.0).round(1)
            disp_rej["cur_price"] = (disp_rej["cur_price"] * 100.0).round(1)
            st.dataframe(
                disp_rej,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "tier_badge": "Hạng giải",
                    "title": "Trận đấu",
                    "outcome": "Cửa",
                    "entry_cost_usdc": st.column_config.NumberColumn("Vốn ví đang giữ ($)", format="$%,.0f"),
                    "avg_price": st.column_config.NumberColumn("Giá mua (¢)", format="%.1f¢"),
                    "cur_price": st.column_config.NumberColumn("Giá hiện tại (¢)", format="%.1f¢"),
                    "reject_reason": "Lý do loại",
                },
            )
