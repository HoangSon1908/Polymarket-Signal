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

# ======================== FIXED STRATEGY CONSTANTS ========================
st.set_page_config(
    page_title="CS2 Tier 1 BO3 Scanner",
    page_icon="🎯",
    layout="wide",
)

DEFAULT_WALLET = "0xc9bfc7986767173b4f1c3fc9b2c6b255fc7381c0"
DEFAULT_TIER1_KW = (
    "PGL, IEM, BLAST, Major, Thunderpick, ESL Pro League, EWC, "
    "FISSURE, StarLadder, BetBoom Dacha"
)

# Cấu hình hạ đồng bộ 1/4 về Cap $5 (giữ nguyên vùng ví gốc $2,000 - $20,000)
DEFAULT_MULT = 0.00025
DEFAULT_MIN_BET = 0.50
DEFAULT_MAX_CAP = 5.00

MIN_PROB = 0.35          # Sàn cửa dưới 35%
MAX_PROB = 0.70          # Trần cửa trên 70%
BASE_SLIP_CENTS = 2.5    # Trượt giá Maker tối đa cơ sở (2.5¢)
STALE_HOURS = 4.0        # Ví ngừng gom > 4h mà giá tăng -> chỉ kê Limit
HEDGE_MIN_USDC = 100.0   # Bỏ qua dust < $100 khi phát hiện Hedge 2 đầu
PARTIAL_EXIT_RATIO = 0.85
GAMMA_CACHE_TTL = 1200   # 20 phút

DATA_API = "https://data-api.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
STATE_FILE = "cs2_t1_state.json"
VN_TZ = timezone(timedelta(hours=7))

EVM_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
BO1_BO5_RE = re.compile(r"\(\s*bo[15]\s*\)|\bbo[15]\b", re.IGNORECASE)
SIDE_MARKET_RE = re.compile(
    r"(map\s*handicap|rounds?\s*handicap|map\s*\d+\s*winner|games?\s*total|total\s*maps|"
    r"total\s*rounds|over/under|o/u\s*\d|first\s*map|second\s*map|third\s*map|"
    r"both\s*teams|exact\s*score|correct\s*score|handicap\s*:|\([+-]\d+\.5\))",
    re.IGNORECASE,
)


# ======================== HTTP & STATE PERSISTENCE ========================
@st.cache_resource
def get_session() -> requests.Session:
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    sess.mount("https://", adapter)
    sess.headers.update({"Accept": "application/json", "User-Agent": "CS2-T1-Scanner/3.3"})
    return sess


def load_entered(active_keys: set[str] | None = None) -> dict[str, float]:
    saved: dict[str, float] = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                saved = {str(k): float(v) for k, v in data.items()}
        except Exception:
            pass
    if active_keys is not None:
        saved = {k: v for k, v in saved.items() if k in active_keys}
    return saved


def save_entered(entered: dict[str, float], active_keys: set[str] | None = None) -> None:
    clean = {
        k: round(float(v), 2)
        for k, v in entered.items()
        if active_keys is None or k in active_keys
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ======================== POLYMARKET API FETCHERS ========================
def fetch_open_positions(wallet: str) -> list[dict]:
    """Kéo vị thế OPEN theo chuẩn Polymarket Data API v2 (Cursor-only)."""
    sess = get_session()
    w = wallet.lower().strip()
    params: dict[str, Any] = {"user": w, "status": "OPEN", "limit": 500}
    results: list[dict] = []
    seen_cursors: set[str] = set()

    for _ in range(20):
        resp = sess.get(f"{DATA_API}/v2/positions", params=params, timeout=15)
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
        pag = payload.get("pagination") or {}
        nxt = pag.get("next_cursor") or payload.get("next_cursor")
        if not nxt or not pag.get("has_more", bool(nxt)) or nxt in seen_cursors or not batch:
            break
        seen_cursors.add(nxt)
        params = {"user": w, "status": "OPEN", "cursor": nxt}

    return results


def fetch_gamma_meta(cids: list[str], tids: list[str], cache: dict[str, dict]) -> dict[str, dict]:
    """Lấy event_title, event_slug, gameStartTime từ Gamma API theo lô."""
    sess = get_session()
    now_ts = time.time()
    need_cids: list[str] = []
    cid_to_tid: dict[str, str] = {}

    for cid, tid in zip(cids, tids):
        if not cid or cid in cid_to_tid:
            continue
        meta = cache.get(cid)
        if (
            meta is None
            or (now_ts - float(meta.get("fetched_at", 0))) > GAMMA_CACHE_TTL
            or meta.get("game_start_time") is None
        ):
            need_cids.append(cid)
            cid_to_tid[cid] = tid

    def _store(items: list[dict], found: set[str]) -> None:
        for m in items:
            if not isinstance(m, dict):
                continue
            mcid = str(m.get("conditionId") or m.get("condition_id") or "").strip()
            if not mcid:
                continue
            evs = m.get("events") or []
            ev = evs[0] if (isinstance(evs, list) and evs and isinstance(evs[0], dict)) else {}
            cache[mcid] = {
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
            found.add(mcid)

    unresolved: list[str] = []
    for i in range(0, len(need_cids), 30):
        chunk = need_cids[i : i + 30]
        found: set[str] = set()
        try:
            r = sess.get(f"{GAMMA_API}/markets", params={"condition_ids": chunk, "limit": 40}, timeout=12)
            if r.ok:
                d = r.json()
                _store(d if isinstance(d, list) else (d.get("data") or []), found)
        except Exception:
            pass
        unresolved.extend(c for c in chunk if c not in found)

    if unresolved:
        t_fallback = [cid_to_tid[c] for c in unresolved if cid_to_tid.get(c)]
        for i in range(0, len(t_fallback), 30):
            chunk_t = t_fallback[i : i + 30]
            try:
                r = sess.get(f"{GAMMA_API}/markets", params={"clob_token_ids": chunk_t, "limit": 40}, timeout=12)
                if r.ok:
                    d = r.json()
                    _store(d if isinstance(d, list) else (d.get("data") or []), set())
            except Exception:
                pass

    return cache


def fetch_clob_books(token_ids: list[str]) -> dict[str, dict]:
    """Kéo sổ lệnh CLOB (/books POST) chỉ cho các kèo đã qua bộ lọc."""
    sess = get_session()
    tids = list(dict.fromkeys(t for t in token_ids if t))
    books: dict[str, dict] = {}
    for i in range(0, len(tids), 50):
        chunk = tids[i : i + 50]
        try:
            r = sess.post(f"{CLOB_API}/books", json=[{"token_id": t} for t in chunk], timeout=12)
            if r.ok:
                d = r.json()
                for b in (d if isinstance(d, list) else (d.get("data") or [])):
                    if isinstance(b, dict):
                        aid = str(b.get("asset_id") or b.get("token_id") or "").strip()
                        if aid:
                            books[aid] = b
        except Exception:
            pass
    return books


# ======================== HELPERS ========================
def sf(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def to_epoch(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        v = float(raw)
        if not math.isnan(v) and not math.isinf(v) and v > 0:
            return v / 1000.0 if v > 1e11 else v
    except Exception:
        pass
    try:
        dt = pd.to_datetime(raw, utc=True)
        return None if pd.isna(dt) else float(dt.timestamp())
    except Exception:
        return None


def floor_tick(price: float, tick: float) -> float:
    t = tick if (0.0 < tick <= 0.05) else 0.01
    return max(t, min(round(math.floor((price + 1e-9) / t) * t, 4), round(1.0 - t, 4)))


def calc_taker_be(avg_p: float) -> float:
    """Giá Ask tối đa để Taker hòa vốn sau phí Sports 5% * p * (1 - p)."""
    if avg_p <= 0.0:
        return 0.01
    return max(0.01, min(10.5 - math.sqrt(max(0.0, 110.25 - 20.0 * avg_p)), 0.99))


def match_tier1(text: str, tier1_keywords: list[str]) -> str:
    txt = text.lower()
    for kw in tier1_keywords:
        if not kw:
            continue
        if len(kw) <= 4:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", txt):
                return kw.upper()
        elif kw in txt:
            return kw.title()
    return ""


def fmt_countdown(start_ts: float | None, now_ts: float) -> tuple[bool, float | None, str]:
    if start_ts is None:
        return False, None, "—"
    secs = start_ts - now_ts
    if secs <= 0:
        return True, secs, f"🔴 LIVE ({int(abs(secs) // 60)}p)"
    mins = int(secs // 60)
    if mins < 60:
        return False, secs, f"⏳ {mins}p"
    hours = mins // 60
    if hours < 24:
        return False, secs, f"⏳ {hours}h{mins % 60:02d}p"
    return False, secs, f"⏳ {hours // 24}d {hours % 24}h"


def fmt_age(raw_ts: Any, now_ts: float) -> tuple[str, float | None]:
    ts = to_epoch(raw_ts)
    if ts is None:
        return "—", None
    diff = max(0.0, now_ts - ts)
    mins = int(diff // 60)
    if mins < 1:
        return "Vừa xong ⚡", diff / 3600.0
    if mins < 60:
        return f"{mins}p trước", diff / 3600.0
    h = mins // 60
    return (f"{h}h{mins % 60:02d}p", diff / 3600.0) if h < 24 else (f"{h // 24}d {h % 24}h", diff / 3600.0)


# ======================== CORE SCANNER ENGINE ========================
def scan_t1_bo3(
    wallet: str,
    mult: float,
    min_bet: float,
    max_cap: float,
    tier1_keywords: list[str],
    open_positions: list[dict],
) -> dict[str, Any]:
    cids = [str(p.get("condition_id") or p.get("conditionId") or "").strip() for p in open_positions]
    tids = [str(p.get("token_id") or p.get("asset") or "").strip() for p in open_positions]
    gamma_cache = fetch_gamma_meta(cids, tids, st.session_state["gamma_cache"])
    now_ts = datetime.now(timezone.utc).timestamp()

    rows: list[dict] = []
    seen_keys: set[str] = set()
    cid_outcomes: dict[str, set[str]] = {}

    for p in open_positions:
        cid = str(p.get("condition_id") or p.get("conditionId") or "").strip()
        tid = str(p.get("token_id") or p.get("asset") or "").strip()
        title = str(p.get("title") or p.get("question") or "").strip()
        outcome = str(p.get("outcome") or p.get("side") or "").strip()
        pos_key = f"{wallet[:10]}_{cid}_{tid}_{outcome}"
        if pos_key in seen_keys:
            continue
        seen_keys.add(pos_key)

        meta = gamma_cache.get(cid, {})
        ev_title = meta.get("event_title", "")
        slug = str(p.get("slug") or p.get("event_slug") or meta.get("event_slug") or "").strip()

        avg_p = sf(p.get("avg_price") or p.get("avgPrice"))
        cur_p = sf(p.get("current_price") or p.get("curPrice"))
        cur_sz = sf(p.get("current_size") or p.get("size"))
        cur_val = sf(p.get("current_value") or p.get("currentValue"))
        if cur_p <= 0 and cur_sz > 0 and cur_val > 0:
            cur_p = cur_val / cur_sz

        hist_cost = sf(p.get("entry_cost_usdc") or p.get("initial_value") or p.get("initialValue"))
        live_cost = cur_sz * avg_p if (cur_sz > 0 and avg_p > 0) else 0.0
        cost = live_cost if live_cost > 0 else hist_cost
        is_partial = hist_cost > 0 and live_cost > 0 and live_cost < hist_cost * PARTIAL_EXIT_RATIO

        if cid and (cost >= HEDGE_MIN_USDC or cur_val >= 10.0):
            cid_outcomes.setdefault(cid, set()).add(outcome)

        start_ts = to_epoch(meta.get("game_start_time"))
        is_live, secs_start, countdown = fmt_countdown(start_ts, now_ts)
        ago_str, age_h = fmt_age(
            p.get("last_event_at") or p.get("updated_at") or p.get("created_at"), now_ts
        )

        combined = f"{title} | {ev_title} | {slug}"
        rows.append(
            {
                "pos_key": pos_key,
                "cid": cid,
                "tid": tid,
                "title": title,
                "ev_title": ev_title,
                "outcome": outcome,
                "url": f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com",
                "t1_tag": match_tier1(combined, tier1_keywords),
                "is_bo1_bo5": bool(BO1_BO5_RE.search(combined)),
                "is_side": bool(SIDE_MARKET_RE.search(title)),
                "avg_p": avg_p,
                "cur_p": cur_p,
                "cost": cost,
                "hist_cost": hist_cost,
                "is_partial": is_partial,
                "is_live": is_live,
                "secs_start": secs_start,
                "countdown": countdown,
                "ago_str": ago_str,
                "age_h": age_h,
            }
        )

    funnel = {
        "total_open": len(rows),
        "drop_clean": 0,   # Đã ngã ngũ / Live / Hedge
        "drop_scope": 0,   # Ngoài T1 / Kèo phụ / BO1-BO5
        "drop_sizing": 0,  # Vốn nhỏ < Min hoặc giá ngoài 35-70%
    }

    passed: list[dict] = []
    review_non_t1: list[dict] = []
    skipped: list[dict] = []

    for r in rows:
        gate = ""
        reason = ""
        is_hedged = bool(r["cid"]) and len(cid_outcomes.get(r["cid"], set())) >= 2
        raw_bet = r["cost"] * mult

        if not (0.02 < r["cur_p"] < 0.98):
            gate, reason = "Cửa 1: Vệ sinh", f"Đã ngã ngũ ({r['cur_p'] * 100:.0f}¢)"
            funnel["drop_clean"] += 1
        elif r["is_live"]:
            gate, reason = "Cửa 1: Vệ sinh", f"Đang Live ({r['countdown']})"
            funnel["drop_clean"] += 1
        elif is_hedged:
            gate, reason = "Cửa 1: Vệ sinh", "Ví gốc Hedge 2 đầu"
            funnel["drop_clean"] += 1
        elif r["is_side"]:
            gate, reason = "Cửa 2: Giải & Kèo", "Kèo phụ (Chỉ đánh BO3 chính)"
            funnel["drop_scope"] += 1
        elif r["is_bo1_bo5"]:
            gate, reason = "Cửa 2: Giải & Kèo", "Chặn thể thức BO1 / BO5"
            funnel["drop_scope"] += 1
        elif raw_bet < min_bet - 1e-6:
            gate, reason = "Cửa 3: Vốn & Giá", f"Vốn nhỏ (${r['cost']:,.0f} → ${raw_bet:.2f} < ${min_bet:.2f})"
            funnel["drop_sizing"] += 1
        elif r["avg_p"] < MIN_PROB or r["avg_p"] > MAX_PROB:
            gate, reason = "Cửa 3: Vốn & Giá", f"Ngoài dải 35–70% ({r['avg_p'] * 100:.1f}¢)"
            funnel["drop_sizing"] += 1
        elif not r["t1_tag"]:
            # Đạt sạch mọi điều kiện BO3 nhưng tên giải chưa có trong danh sách T1 -> Đưa vào Bảng 3
            r["avg_c"] = round(r["avg_p"] * 100.0, 1)
            r["est_bet"] = round(min(raw_bet, max_cap), 2)
            review_non_t1.append(r)
            funnel["drop_scope"] += 1
            continue

        if reason:
            r["gate"] = gate
            r["reason"] = reason
            skipped.append(r)
        else:
            r["target_bet"] = round(min(raw_bet, max_cap), 2)
            passed.append(r)

    books = fetch_clob_books([r["tid"] for r in passed])
    valid_list: list[dict] = []
    slip_list: list[dict] = []

    for r in passed:
        avg_p = r["avg_p"]
        target_bet = r["target_bet"]

        dyn_slip = min(BASE_SLIP_CENTS, max(0.5, round(12.0 * (1.0 - avg_p), 1)))
        max_maker_p = min(avg_p + dyn_slip / 100.0, 0.99)
        taker_be_p = calc_taker_be(avg_p)

        book = books.get(r["tid"], {})
        tick = sf(book.get("tick_size"), 0.01)
        if not (0.0 < tick <= 0.05):
            tick = 0.01

        asks = sorted(
            [(sf(a.get("price")), sf(a.get("size"))) for a in (book.get("asks") or []) if sf(a.get("price")) > 0 and sf(a.get("size")) > 0],
            key=lambda x: x[0],
        )
        best_bid = max(
            (sf(b.get("price")) for b in (book.get("bids") or []) if sf(b.get("size")) > 0),
            default=0.0,
        )

        if asks:
            best_ask = asks[0][0]
            taker_liq = sum(ap * sz for ap, sz in asks if ap <= taker_be_p + 1e-6)
            empty_ask = False
        else:
            best_ask = r["cur_p"] if (0.02 < r["cur_p"] < 0.98) else avg_p
            taker_liq = 0.0
            empty_ask = True

        slip_c = round((best_ask - avg_p) * 100.0, 1)
        is_over_slip = (not empty_ask) and (slip_c > dyn_slip)
        is_stale_chase = r["age_h"] is not None and r["age_h"] > STALE_HOURS and slip_c > 0.5

        if is_stale_chase:
            raw_lim = min(avg_p, max_maker_p, best_ask - tick) if not empty_ask else min(avg_p, max_maker_p)
        elif not empty_ask and not is_over_slip:
            raw_lim = min((best_bid + tick) if best_bid > 0 else (best_ask - tick), best_ask - tick, max_maker_p)
        else:
            raw_lim = min((best_bid + tick) if best_bid > 0 else max_maker_p, max_maker_p)
            if not empty_ask:
                raw_lim = min(raw_lim, best_ask - tick)

        rec_lim_p = floor_tick(raw_lim, tick)
        rec_lim_c = round(rec_lim_p * 100.0, 1)
        is_taker_ok = (not empty_ask) and (not is_stale_chase) and (best_ask <= taker_be_p + 1e-6) and (taker_liq >= target_bet)

        tags: list[str] = []
        if empty_ask:
            tags.append(f"📋 Trống Ask → Kê {rec_lim_c:.1f}¢")
        elif is_over_slip:
            tags.append(f"🟡 Quá trượt → Kê {rec_lim_c:.1f}¢")
        elif is_stale_chase:
            tags.append(f"⏳ Cũ ({r['age_h']:.1f}h) → Kê {rec_lim_c:.1f}¢")
        elif is_taker_ok:
            tags.append(f"⚡ MUA NGAY (≤{taker_be_p * 100:.1f}¢)")
        else:
            tags.append(f"🎯 KÊ LIMIT {rec_lim_c:.1f}¢")

        if target_bet < 1.0:
            tags.append("⚠️ <$1 sàn")
        elif rec_lim_p > 0 and (target_bet / rec_lim_p) < 5.0:
            tags.append("⚠️ <5sh Limit")

        if r["is_partial"]:
            tags.append("⚠️ Ví đã xả bớt")
        if r["secs_start"] is not None and 0 < r["secs_start"] <= 1800:
            tags.append("⏰ <30p")

        r["best_ask_c"] = round(best_ask * 100.0, 1)
        r["avg_c"] = round(avg_p * 100.0, 1)
        r["slip_c"] = slip_c
        r["rec_lim_c"] = rec_lim_c
        r["base_action"] = " | ".join(tags)

        (slip_list if is_over_slip else valid_list).append(r)

    review_df = pd.DataFrame(review_non_t1)
    if not review_df.empty:
        review_df = review_df.sort_values("cost", ascending=False).reset_index(drop=True)

    return {
        "valid": pd.DataFrame(valid_list),
        "slip": pd.DataFrame(slip_list),
        "review": review_df,
        "skipped": pd.DataFrame(skipped),
        "funnel": funnel,
    }


def apply_entered_state(df: pd.DataFrame, entered: dict[str, float], min_bet: float) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    flags, to_place, actions = [], [], []
    for _, r in out.iterrows():
        pk = r["pos_key"]
        target = float(r["target_bet"])
        if pk in entered:
            prev = float(entered[pk])
            delta = round(target - prev, 2)
            if delta >= min_bet - 1e-6:
                flags.append(False)
                to_place.append(delta)
                actions.append(f"➕ BƠM +${delta:.2f} (đã vào ${prev:.2f}) | {r['base_action']}")
            else:
                flags.append(True)
                to_place.append(0.0)
                actions.append(f"✅ Đã đủ (${prev:.2f})")
        else:
            flags.append(False)
            to_place.append(target)
            actions.append(r["base_action"])
    out["entered"] = flags
    out["bet_now"] = to_place
    out["action"] = actions
    return out.sort_values(["entered", "bet_now"], ascending=[True, False]).reset_index(drop=True)


# ======================== SESSION & SIDEBAR ========================
for k, v in [("entered", load_entered()), ("ver", 0), ("res", None), ("last_scan", None), ("gamma_cache", {})]:
    if k not in st.session_state:
        st.session_state[k] = v

with st.sidebar:
    st.header("⚙️ Vốn & Ví Theo Dõi")
    wallet_in = st.text_input("Địa chỉ ví Whale", value=DEFAULT_WALLET).strip()
    mult_in = st.number_input(
        "Hệ số nhân vốn",
        min_value=0.00005,
        max_value=0.1,
        value=DEFAULT_MULT,
        step=0.00005,
        format="%.5f",
    )
    c1, c2 = st.columns(2)
    min_in = c1.number_input("Min ($)", min_value=0.25, value=DEFAULT_MIN_BET, step=0.25, format="%.2f")
    cap_in = c2.number_input("Trần ($)", min_value=1.0, value=DEFAULT_MAX_CAP, step=1.0, format="%.2f")

    tier1_kw_in = st.text_area(
        "Từ khóa giải Tier 1 (thêm giải mới tại đây)",
        value=DEFAULT_TIER1_KW,
        height=72,
        help="Nếu thấy giải T1 mới ở bảng Kiểm tra, gõ thêm tên giải cách nhau bởi dấu phẩy rồi bấm Quét lại.",
    )
    tier1_kw_list = [k.strip().lower() for k in tier1_kw_in.split(",") if k.strip()]

    min_whale = min_in / mult_in if mult_in > 0 else 0
    max_whale = cap_in / mult_in if mult_in > 0 else 0

    st.divider()
    st.subheader("🔒 Bộ Lọc Đang Chạy")
    st.markdown(
        f"""
- **Loại kèo:** Chỉ **Kèo chính BO3** *(bỏ kèo phụ, BO1, BO5)*
- **Vốn ví gốc:** `${min_whale:,.0f} – ${max_whale:,.0f}` ➔ `${min_in:.2f} – ${cap_in:.2f}`
- **Dải giá mua:** `35% – 70%` *(mở dải 50–60%)*
- **Bảo vệ:** Chặn Live, Hedge 2 đầu, trượt giá > `2.5¢` & mua đuổi > `4h`
"""
    )

    if st.session_state["entered"]:
        st.divider()
        if st.button(f"🧹 Xóa dấu Đã vào ({len(st.session_state['entered'])})", use_container_width=True):
            st.session_state["entered"] = {}
            st.session_state["ver"] += 1
            save_entered({}, set())
            st.rerun()


# ======================== MAIN DASHBOARD ========================
st.title("🎯 CS2 Tier 1 BO3 Signal Scanner")

with st.expander("📖 Xem nhanh cơ chế vận hành của Tool (Chỉ đọc)", expanded=False):
    g1, g2, g3, g4 = st.columns(4)
    g1.markdown(
        "**1. Vệ sinh tín hiệu**\n"
        "- Bỏ kèo đã xong (`0¢`/`100¢`)\n"
        "- Bỏ trận đã vào giờ bắn (`Live`)\n"
        "- Bỏ trận ví gốc đang `Hedge 2 đầu`"
    )
    g2.markdown(
        "**2. Chọn giải & thể thức**\n"
        "- Chỉ đánh **BO3 Kèo chính** *(bỏ kèo phụ, BO1, BO5)*\n"
        "- Tự động khớp danh sách **Tier 1**\n"
        "- Trận BO3 đạt vốn & giá nhưng chưa có trong list T1 sẽ hiện ở **Bảng 3** để bạn soi tên giải"
    )
    g3.markdown(
        "**3. Lọc vốn & dải giá**\n"
        f"- Ví gốc phải giữ `≥ ${min_whale:,.0f}`\n"
        "- Giá mua ví gốc trong `35¢ – 70¢`\n"
        f"- Giới hạn tối đa `${cap_in:.2f} / trận`"
    )
    g4.markdown(
        "**4. Soi sổ lệnh báo cách vào**\n"
        "- `⚡ MUA NGAY`: Ask rẻ hơn mức hòa vốn phí 5%\n"
        "- `🎯 KÊ LIMIT`: Kê chờ để khỏi mất phí Taker\n"
        "- `🟡 QUÁ TRƯỢT`: Đẩy xuống bảng 2, cấm mua đuổi"
    )

b_col, t_col = st.columns([2, 3])
if b_col.button("🚀 QUÉT TÍN HIỆU NGAY", type="primary", use_container_width=True) or st.session_state["res"] is None:
    if not EVM_RE.match(wallet_in):
        st.error("Địa chỉ ví không đúng định dạng 0x... (42 ký tự).")
    else:
        with st.spinner("Đang quét Polymarket..."):
            try:
                raw_open = fetch_open_positions(wallet_in)
                st.session_state["res"] = scan_t1_bo3(
                    wallet_in.lower(), mult_in, min_in, cap_in, tier1_kw_list, raw_open
                )
                st.session_state["last_scan"] = datetime.now(VN_TZ).strftime("%H:%M:%S • %d/%m/%Y")
                active_k = set()
                for key_df in ("valid", "slip"):
                    if not st.session_state["res"][key_df].empty:
                        active_k.update(st.session_state["res"][key_df]["pos_key"].tolist())
                st.session_state["entered"] = load_entered(active_k)
            except Exception as exc:
                st.error(f"Lỗi kết nối API: {exc}")

if st.session_state["last_scan"]:
    t_col.info(f"🕒 Quét lúc: **{st.session_state['last_scan']}** • Ví `{wallet_in[:6]}...{wallet_in[-4:]}`")

res = st.session_state["res"]
if res is not None:
    entered_map = st.session_state["entered"]
    valid_df = apply_entered_state(res["valid"], entered_map, min_in)
    slip_df = apply_entered_state(res["slip"], entered_map, min_in)
    review_df = res.get("review", pd.DataFrame())
    skipped_df = res["skipped"]
    fn = res.get("funnel", {"total_open": 0, "drop_clean": 0, "drop_scope": 0, "drop_sizing": 0})

    active_all = set(valid_df["pos_key"].tolist() if not valid_df.empty else []) | set(
        slip_df["pos_key"].tolist() if not slip_df.empty else []
    )
    need_cnt = int((~valid_df["entered"]).sum()) if not valid_df.empty else 0
    need_usd = float(valid_df.loc[~valid_df["entered"], "bet_now"].sum()) if not valid_df.empty else 0.0

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("🟢 Kèo T1 cần vào", f"{need_cnt} / {len(valid_df)}")
    m2.metric("💰 Vốn cần vào ($)", f"${need_usd:.2f}")
    m3.metric("🟡 Chờ Limit (quá trượt)", len(slip_df))
    m4.metric("🔍 BO3 ngoài list T1", len(review_df))

    st.caption(
        f"**Phễu lọc kỳ này:** Tổng OPEN `{fn['total_open']}` ➔ "
        f"Loại Live/Hedge/Xong `-{fn['drop_clean']}` ➔ "
        f"Loại Kèo phụ/BO1-5/Ngoài T1 `-{fn['drop_scope']}` ➔ "
        f"Loại Ngoài 35–70% / <Min `-{fn['drop_sizing']}` ➔ "
        f"**Đạt T1 `{len(valid_df) + len(slip_df)}`** *(Chờ soi tên giải: {len(review_df)})*"
    )

    def render_table(df_in: pd.DataFrame, key_prefix: str, chk_label: str) -> None:
        cols = ["pos_key", "entered", "t1_tag", "title", "outcome", "bet_now", "action", "avg_c", "best_ask_c", "slip_c", "rec_lim_c", "cost", "countdown", "url", "target_bet"]
        disp = df_in[cols].copy()
        edited = st.data_editor(
            disp,
            key=f"{key_prefix}_{st.session_state['ver']}",
            use_container_width=True,
            hide_index=True,
            column_order=["entered", "t1_tag", "title", "outcome", "bet_now", "action", "avg_c", "best_ask_c", "slip_c", "rec_lim_c", "cost", "countdown", "url"],
            column_config={
                "entered": st.column_config.CheckboxColumn(chk_label, default=False),
                "t1_tag": st.column_config.TextColumn("Giải", width="small"),
                "title": st.column_config.TextColumn("Trận BO3", width="medium"),
                "outcome": st.column_config.TextColumn("Cửa", width="small"),
                "bet_now": st.column_config.NumberColumn("Vào ($)", format="$%.2f"),
                "action": st.column_config.TextColumn("Hướng dẫn", width="medium"),
                "avg_c": st.column_config.NumberColumn("Ví gốc", format="%.1f¢"),
                "best_ask_c": st.column_config.NumberColumn("Ask", format="%.1f¢"),
                "slip_c": st.column_config.NumberColumn("Trượt", format="%+.1f¢"),
                "rec_lim_c": st.column_config.NumberColumn("Kê Limit", format="%.1f¢"),
                "cost": st.column_config.NumberColumn("Vốn ví", format="$%,.0f"),
                "countdown": st.column_config.TextColumn("Giờ bắn", width="small"),
                "url": st.column_config.LinkColumn("Link", display_text="Mở ↗"),
            },
            disabled=[c for c in cols if c != "entered"],
        )
        new_chk = set(edited.loc[edited["entered"], "pos_key"])
        old_chk = set(disp.loc[disp["entered"], "pos_key"])
        if new_chk != old_chk:
            t_map = dict(zip(disp["pos_key"], disp["target_bet"]))
            for pk in new_chk - old_chk:
                entered_map[pk] = float(t_map.get(pk, 0.0))
            for pk in old_chk - new_chk:
                entered_map.pop(pk, None)
            st.session_state["entered"] = entered_map
            st.session_state["ver"] += 1
            save_entered(entered_map, active_all)
            st.rerun()

    st.subheader(f"🟢 1. Kèo T1 Hợp Lệ Vào Ngay ({len(valid_df)})")
    if valid_df.empty:
        st.info("Chưa có kèo chính Tier 1 BO3 nào đạt điều kiện.")
    else:
        render_table(valid_df, "valid", "✅ Đã vào")

    if not slip_df.empty:
        st.subheader(f"🟡 2. Quá Trượt Giá — Chỉ Kê Limit Chờ ({len(slip_df)})")
        render_table(slip_df, "slip", "✅ Đã kê")

    if not review_df.empty:
        st.subheader(f"🔍 3. Kèo BO3 Ngoài Danh Sách T1 — Kiểm Tra Tên Giải ({len(review_df)})")
        st.caption("Các trận dưới đây đã đạt đủ Vốn & Giá 35–70% nhưng tên giải chưa có trong list Tier 1. Nếu là giải T1 mới, gõ thêm tên giải vào Sidebar rồi bấm Quét lại.")
        d_rev = review_df[["title", "ev_title", "outcome", "cost", "est_bet", "avg_c", "countdown", "url"]].copy()
        st.dataframe(
            d_rev,
            use_container_width=True,
            hide_index=True,
            column_config={
                "title": st.column_config.TextColumn("Trận BO3", width="medium"),
                "ev_title": st.column_config.TextColumn("Tên sự kiện (Gamma)", width="medium"),
                "outcome": st.column_config.TextColumn("Cửa", width="small"),
                "cost": st.column_config.NumberColumn("Vốn ví", format="$%,.0f"),
                "est_bet": st.column_config.NumberColumn("Vào nếu là T1", format="$%.2f"),
                "avg_c": st.column_config.NumberColumn("Giá mua", format="%.1f¢"),
                "countdown": st.column_config.TextColumn("Giờ bắn", width="small"),
                "url": st.column_config.LinkColumn("Link", display_text="Mở ↗"),
            },
        )

    if not skipped_df.empty:
        with st.expander(f"⚪ Xem chi tiết {len(skipped_df)} kèo đã bị lọc bỏ", expanded=False):
            d_sk = skipped_df[["gate", "title", "outcome", "cost", "avg_p", "reason"]].copy()
            d_sk["avg_p"] = (d_sk["avg_p"] * 100.0).round(1)
            st.dataframe(
                d_sk,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "gate": "Cửa lọc chặn",
                    "title": "Kèo",
                    "outcome": "Cửa",
                    "cost": st.column_config.NumberColumn("Vốn ví", format="$%,.0f"),
                    "avg_p": st.column_config.NumberColumn("Giá mua", format="%.1f¢"),
                    "reason": "Lý do cụ thể",
                },
            )
