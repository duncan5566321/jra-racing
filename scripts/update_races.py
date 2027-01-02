#!/usr/bin/env python3
"""Incremental JRA racecard & result updater with 4-source fallback chain.

Source priority (waterfall fallback — next source only called if prior fails):
  1. netkeiba        (https://race.netkeiba.com) — primary, aligned horseId
  2. jra.go.jp       (https://www.jra.go.jp)     — official JRA fallback
  3. sports.yahoo    (https://sports.yahoo.co.jp/keiba/) — Yahoo! JAPAN Sports Navi SSR fallback
  4. keibalab        (https://www.keibalab.jp)   — lightweight fixed-URL 4th fallback

Reads:
  - data/schedule/2026_races.json
  - data/schedule/2027_races.json
  - data/schedule/builtin_race_data.json
  - data/latest.json
Writes (only when valid new data is parsed):
  - data/latest.json
  - data/horses/_pending_queue.json

Safety:
  - Never wipes existing racecards/results on network errors.
  - Skips gracefully in --dry-run mode.
"""
import argparse
import json
import os
import random
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RACES_2026 = DATA_DIR / "schedule/2026_races.json"
RACES_2027 = DATA_DIR / "schedule/2027_races.json"
BRD_JSON = DATA_DIR / "schedule/builtin_race_data.json"
LATEST_JSON = DATA_DIR / "latest.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,zh-TW;q=0.9,en;q=0.8",
}

VENUE_CODE_MAP = {
    "01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
    "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉",
}
VENUE_NAME_TO_CODE = {v: k for k, v in VENUE_CODE_MAP.items()}


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload, compact: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def decode_html_smart(raw: bytes, content_type: str = "", encoding_hint: str | None = None) -> str:
    """Safely decode Japanese HTML without mojibake (prefers strict UTF-8 detection)."""
    head = raw[:4096].decode("ascii", errors="ignore").lower()
    ct = (content_type or "").lower()

    # Build ordered candidate list
    candidates = []
    if "utf-8" in ct or "utf-8" in head or "utf8" in head:
        candidates.append("utf-8")
    if "euc-jp" in ct or "euc-jp" in head:
        candidates.append("euc_jp")
    if "shift_jis" in ct or "shift_jis" in head or "cp932" in ct or "sjis" in head:
        candidates.append("cp932")
    if encoding_hint:
        norm = encoding_hint.lower().replace("-", "_")
        if norm == "shift_jis":
            norm = "cp932"
        if norm not in candidates:
            candidates.append(norm)
    for fallback in ("utf-8", "euc_jp", "cp932"):
        if fallback not in candidates:
            candidates.append(fallback)

    # First pass: strict decode (zero replacement chars)
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def is_clean_name(s: str) -> bool:
    if not s or "\ufffd" in s:
        return False
    # Reject strings containing mostly replacement/control chars
    return any(ch.isalnum() or ("\u3040" <= ch <= "\u9fff") for ch in s)


def fetch_html(url: str, timeout: int = 18, encoding_hint: str | None = None) -> str | None:
    try:
        time.sleep(random.uniform(0.55, 1.15))
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200:
            print(f"[WARN] HTTP {r.status_code}: {url}")
            return None
        text = decode_html_smart(r.content, r.headers.get("Content-Type", ""), encoding_hint)
        if not text or len(text) < 400:
            print(f"[WARN] empty/short body: {url}")
            return None
        return text
    except Exception as exc:
        print(f"[WARN] fetch failed ({url}): {exc}")
        return None


def find_target_races(now_jst: datetime, window_days: int = 4) -> list[dict]:
    """Select races within [today - 2d, today + window_days] (JST)."""
    today_str = now_jst.strftime("%Y-%m-%d")
    start_str = (now_jst - timedelta(days=2)).strftime("%Y-%m-%d")
    end_str = (now_jst + timedelta(days=window_days)).strftime("%Y-%m-%d")
    targets = []
    for yr, path in (("2026", RACES_2026), ("2027", RACES_2027)):
        date_key = f"date{yr}"
        for race in load_json(path, []):
            d = str(race.get(date_key) or race.get("date") or "")
            if start_str <= d <= end_str:
                targets.append({**race, "_year": yr, "_date": d})
    targets.sort(key=lambda x: (x["_date"], str(x.get("raceNo") or "")))
    print(f"JST {today_str}: found {len(targets)} races in window {start_str}..{end_str}")
    return targets


# ---------------------------------------------------------------------------
# Source 1: netkeiba (primary)
# ---------------------------------------------------------------------------
def netkeiba_race_list(yyyymmdd: str) -> list[dict]:
    url = f"https://race.netkeiba.com/top/race_list_sub.html?kaisai_date={yyyymmdd}"
    html = fetch_html(url, encoding_hint="utf-8")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for a in soup.select("a[href*='race_id=']"):
        href = a.get("href", "")
        m = re.search(r"race_id=(\d{12})", href)
        if not m or m.group(1) in seen:
            continue
        rid = m.group(1)
        seen.add(rid)
        title = " ".join(a.get_text(" ", strip=True).split())
        out.append({"raceId": rid, "title": title, "href": href, "source": "netkeiba"})
    return out


def _clean_odds(txt: str) -> str:
    t = (txt or "").strip()
    return t if re.match(r"^\d+(?:\.\d+)?$", t) else ""


def _clean_fav(txt: str) -> str:
    t = (txt or "").strip()
    return t if re.match(r"^\d+$", t) else ""


def _extract_carry(tr, wt_el) -> str:
    """Extract 斤量 (weight carried, e.g. 57.0). In netkeiba shutuba.html, it sits right after td.Barei."""
    if wt_el is not None:
        nxt = wt_el.find_next_sibling("td")
        if nxt is not None:
            t = nxt.get_text(strip=True)
            if re.match(r"^\d{2}(?:\.\d+)?$", t):
                return t
    for td in tr.select("td.Txt_C"):
        t = td.get_text(strip=True)
        if re.match(r"^[4-6]\d(?:\.\d+)?$", t):
            return t
    return ""


def netkeiba_win_odds(race_id: str) -> dict[str, tuple[str, str]]:
    """Fetch public netkeiba win odds & popularity JSON API keyed by zero-padded umaban (e.g. '01')."""
    api_url = (
        f"https://race.netkeiba.com/api/api_get_jra_odds.html"
        f"?race_id={race_id}&type=1&action=init&sort=odds"
    )
    try:
        headers = {**HEADERS, "Referer": f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"}
        r = requests.get(api_url, headers=headers, timeout=12)
        if r.status_code != 200:
            return {}
        payload = r.json()
        odds_map = ((payload.get("data") or {}).get("odds") or {}).get("1") or {}
        if not isinstance(odds_map, dict):
            return {}
        out: dict[str, tuple[str, str]] = {}
        for k, vals in odds_map.items():
            if not isinstance(vals, list) or len(vals) < 1:
                continue
            o = _clean_odds(str(vals[0]))
            f = _clean_fav(str(vals[2])) if len(vals) >= 3 else ""
            if o or f:
                out[str(k).zfill(2)] = (o, f)
        return out
    except Exception as exc:
        print(f"[WARN] netkeiba odds API skipped for {race_id}: {exc}")
        return {}


_LAST_POST_TIMES: dict[str, str] = {}


def _extract_post_time(text: str) -> str:
    """Extract 24h JST post time (e.g. '15:45') from race page text."""
    t = text or ""
    m = re.search(r"(\d{1,2}:\d{2})\s*発走", t)
    if m:
        hh, mm = m.group(1).split(":")
        return f"{int(hh):02d}:{mm}"
    m2 = re.search(r"発走時刻[：:\s]*(\d{1,2})\s*時\s*(\d{2})\s*分", t)
    if m2:
        return f"{int(m2.group(1)):02d}:{m2.group(2)}"
    m3 = re.search(r"(\d{1,2})\s*時\s*(\d{2})\s*分\s*発走", t)
    if m3:
        return f"{int(m3.group(1)):02d}:{m3.group(2)}"
    return ""


def netkeiba_entries(race_id: str) -> list[dict]:
    url = f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
    html = fetch_html(url, encoding_hint="utf-8")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    rd01 = soup.select_one("div.RaceData01")
    pt = _extract_post_time(rd01.get_text(" ", strip=True) if rd01 else soup.get_text(" ", strip=True)[:3000])
    if pt:
        _LAST_POST_TIMES[race_id] = pt
    entries = []
    html_odds_hits = 0
    for tr in soup.select("tr.HorseList"):
        no_el = tr.select_one("td[class*='Umaban']")
        waku_el = tr.select_one("td[class*='Waku']")
        name_el = tr.select_one("span.HorseName a")
        jockey_el = tr.select_one("td.Jockey a")
        trainer_el = tr.select_one("td.Trainer a")
        wt_el = tr.select_one("td.Barei")
        odds_el = tr.select_one("span[id^='odds-'], td.Popular.Txt_R span, td.Txt_R.Popular span")
        fav_el = tr.select_one("span[id^='ninki-'], td.Popular_Ninki span")
        if not name_el:
            continue
        href = name_el.get("href", "")
        hm = re.search(r"/horse/(\d+)", href)
        odds_txt = _clean_odds(odds_el.get_text(strip=True) if odds_el else "")
        fav_txt = _clean_fav(fav_el.get_text(strip=True) if fav_el else "")
        if odds_txt or fav_txt:
            html_odds_hits += 1
        entry = {
            "waku": waku_el.get_text(strip=True) if waku_el else "",
            "no": no_el.get_text(strip=True) if no_el else "",
            "nameJa": name_el.get_text(strip=True),
            "name": name_el.get_text(strip=True),
            "horseId": hm.group(1) if hm else "",
            "sexAge": wt_el.get_text(strip=True) if wt_el else "",
            "jockey": jockey_el.get_text(strip=True) if jockey_el else "",
            "carry": _extract_carry(tr, wt_el),
        }
        if trainer_el:
            t_txt = trainer_el.get_text(strip=True)
            if t_txt:
                entry["trainer"] = t_txt
        if odds_txt:
            entry["odds"] = odds_txt
        if fav_txt:
            entry["fav"] = fav_txt
        entries.append(entry)

    # Fallback: if static HTML had placeholders (---.- / **), pull from public odds JSON API
    if entries and html_odds_hits == 0:
        has_any_no = any(str(e.get("no") or "").strip().isdigit() for e in entries)
        if has_any_no:
            api_odds = netkeiba_win_odds(race_id)
            api_hits = 0
            for e in entries:
                no_s = str(e.get("no") or "").strip()
                if no_s.isdigit():
                    pair = api_odds.get(no_s.zfill(2))
                    if pair:
                        if pair[0]:
                            e["odds"] = pair[0]
                        if pair[1]:
                            e["fav"] = pair[1]
                        api_hits += 1
            if api_hits:
                print(f"[ODDS] race_id={race_id} api_hits={api_hits}/{len(entries)}")
    return entries


# ---------------------------------------------------------------------------
# Source 2: JRA official (2nd fallback)
# ---------------------------------------------------------------------------
def jra_race_links(yyyymmdd: str) -> list[dict]:
    url = "https://www.jra.go.jp/keiba/"
    html = fetch_html(url, encoding_hint="shift_jis")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    for a in soup.select("a[href*='shutuba'], a[href*='denma'], a[href*='pw01dli']"):
        href = urljoin(url, a.get("href", ""))
        if href in seen:
            continue
        seen.add(href)
        title = " ".join(a.get_text(" ", strip=True).split())
        if not title:
            continue
        out.append({"raceId": f"jra_{yyyymmdd}_{len(out)+1}", "title": title, "href": href, "source": "jra"})
    return out[:40]


def jra_entries_from_url(url: str) -> list[dict]:
    html = fetch_html(url, encoding_hint="shift_jis")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    entries = []
    for tr in soup.select("table.basic tr, table.race_table_01 tr"):
        horse_el = tr.select_one("td.horse a, td.horse")
        jockey_el = tr.select_one("td.jockey a, td.jockey")
        no_el = tr.select_one("td.num")
        waku_el = tr.select_one("td.waku")
        if not horse_el:
            continue
        name = " ".join(horse_el.get_text(" ", strip=True).split())
        if not name or name in ("馬名", "出走馬"):
            continue
        entries.append({
            "waku": waku_el.get_text(strip=True) if waku_el else "",
            "no": no_el.get_text(strip=True) if no_el else "",
            "nameJa": name,
            "name": name,
            "horseId": "",
            "sexAge": "",
            "jockey": jockey_el.get_text(strip=True) if jockey_el else "",
            "carry": "",
        })
    return entries


# ---------------------------------------------------------------------------
# Source 3: Yahoo! JAPAN Sports Navi Keiba (3rd fallback, user-provided)
# ---------------------------------------------------------------------------
def yahoo_race_links(yyyymmdd: str) -> list[dict]:
    """Read JRA schedule list from sports.yahoo.co.jp/keiba/schedule/monthly/."""
    yr = yyyymmdd[:4]
    mo = int(yyyymmdd[4:6])
    dy = int(yyyymmdd[6:8])
    url = f"https://sports.yahoo.co.jp/keiba/schedule/monthly/?year={yr}&month={mo}"
    html = fetch_html(url, encoding_hint="utf-8")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out = []
    seen = set()
    date_marker = f"{mo}月{dy}日"
    for a in soup.select("a[href*='/keiba/race/']"):
        href = urljoin("https://sports.yahoo.co.jp", a.get("href", ""))
        if "/keiba_local/" in href:
            continue
        if href in seen:
            continue
        parent_txt = " ".join(a.find_parent().get_text(" ", strip=True).split()) if a.find_parent() else ""
        if date_marker not in href and date_marker not in parent_txt and yyyymmdd not in href:
            continue
        seen.add(href)
        title = " ".join(a.get_text(" ", strip=True).split())
        m = re.search(r"/race/(?:denma|result|index)/(\d+)", href)
        rid = m.group(1) if m else f"yahoo_{yyyymmdd}_{len(out)+1}"
        out.append({"raceId": f"yahoo_{rid}", "title": title, "href": href, "source": "sports_yahoo"})
    return out[:40]


def yahoo_entries_from_url(url: str) -> list[dict]:
    """Parse SSR denma/result table from sports.yahoo.co.jp/keiba/."""
    html = fetch_html(url, encoding_hint="utf-8")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    pt = _extract_post_time(soup.get_text(" ", strip=True)[:3000])
    if pt:
        _LAST_POST_TIMES[url] = pt
    entries = []
    for tr in soup.select("table tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        link = tr.select_one("a[href*='/keiba/directory/horse/']")
        if not link:
            continue
        name = " ".join(link.get_text(" ", strip=True).split())
        jockey_link = tr.select_one("a[href*='/keiba/directory/jockey/']")
        waku_txt = tds[0].get_text(strip=True) if len(tds) > 0 else ""
        no_txt = tds[1].get_text(strip=True) if len(tds) > 1 else ""
        entries.append({
            "waku": waku_txt if waku_txt.isdigit() else "",
            "no": no_txt if no_txt.isdigit() else "",
            "nameJa": name,
            "name": name,
            "horseId": "",
            "sexAge": "",
            "jockey": jockey_link.get_text(strip=True) if jockey_link else "",
            "carry": "",
        })
    return entries


# ---------------------------------------------------------------------------
# Source 4: Keibalab (4th fallback — clean fixed URL, no JS required)
# ---------------------------------------------------------------------------
def keibalab_race_links(yyyymmdd: str, venue_names: list[str]) -> list[dict]:
    out = []
    for vname in venue_names:
        vcode = VENUE_NAME_TO_CODE.get(vname)
        if not vcode:
            continue
        for rno in range(1, 13):
            rr = f"{rno:02d}"
            rid = f"{yyyymmdd}{vcode}{rr}"
            url = f"https://www.keibalab.jp/db/race/{rid}/syutsuba.html"
            out.append({"raceId": f"klab_{rid}", "title": f"{vname}{rno}R", "href": url, "source": "keibalab"})
    return out


def keibalab_entries_from_url(url: str) -> list[dict]:
    html = fetch_html(url, encoding_hint="utf-8")
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    entries = []
    for tr in soup.select("table.basetable tr, table tr"):
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        horse_a = tr.select_one("a[href*='/db/horse/']")
        if not horse_a:
            continue
        name = " ".join(horse_a.get_text(" ", strip=True).split())
        jockey_a = tr.select_one("a[href*='/db/jockey/']")
        waku_txt = tds[0].get_text(strip=True)
        no_txt = tds[1].get_text(strip=True)
        entries.append({
            "waku": waku_txt if waku_txt.isdigit() else "",
            "no": no_txt if no_txt.isdigit() else "",
            "nameJa": name,
            "name": name,
            "horseId": "",
            "sexAge": "",
            "jockey": jockey_a.get_text(strip=True) if jockey_a else "",
            "carry": "",
        })
    return entries


def is_card_fresh_and_final(existing_card: dict | None, now_jst: datetime, ttl_hours: float = 6.0) -> bool:
    """Skip re-fetching if a racecard already has final post numbers (no) and was updated recently."""
    if not existing_card:
        return False
    entries = existing_card.get("entries") or []
    if len(entries) < 4:
        return False
    with_no = sum(1 for e in entries if str(e.get("no") or "").strip().isdigit())
    if with_no < len(entries) * 0.8:
        return False  # Still 特別登録 (no final 馬番 yet) — re-fetch to catch official 出馬表!
    ts_str = existing_card.get("updatedAt") or ""
    if not ts_str:
        return False
    try:
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return (now_jst - dt).total_seconds() < ttl_hours * 3600
    except Exception:
        return False


def fetch_date_with_fallback(
    yyyymmdd: str,
    venue_names: list[str],
    existing_cards: dict,
    now_jst: datetime,
) -> tuple[str, list[dict]]:
    """Try netkeiba -> JRA -> sports.yahoo.co.jp -> keibalab for ALL 1R-12R races."""
    # 1. netkeiba
    links = netkeiba_race_list(yyyymmdd)
    results = []
    skipped = 0
    if links:
        for rl in links[:40]:
            if is_card_fresh_and_final(existing_cards.get(rl["raceId"]), now_jst):
                skipped += 1
                continue
            entries = netkeiba_entries(rl["raceId"])
            if entries:
                results.append({**rl, "entries": entries})
        if results or skipped > 0:
            print(f"  netkeiba date={yyyymmdd}: fetched={len(results)}, cached_skip={skipped}, total_links={len(links)}")
            return "netkeiba", results
    print(f"[FALLBACK] date={yyyymmdd}: netkeiba returned 0 entries; trying jra.go.jp")

    # 2. JRA official
    j_links = jra_race_links(yyyymmdd)
    for rl in j_links[:36]:
        if is_card_fresh_and_final(existing_cards.get(rl["raceId"]), now_jst):
            skipped += 1
            continue
        entries = jra_entries_from_url(rl["href"])
        if entries:
            results.append({**rl, "entries": entries})
    if results or skipped > 0:
        return "jra", results
    print(f"[FALLBACK] date={yyyymmdd}: jra.go.jp returned 0 entries; trying sports.yahoo.co.jp")

    # 3. Yahoo! JAPAN Sports Navi Keiba
    y_links = yahoo_race_links(yyyymmdd)
    for rl in y_links[:36]:
        if is_card_fresh_and_final(existing_cards.get(rl["raceId"]), now_jst):
            skipped += 1
            continue
        entries = yahoo_entries_from_url(rl["href"])
        if entries:
            results.append({**rl, "entries": entries})
    if results or skipped > 0:
        return "sports_yahoo", results
    print(f"[FALLBACK] date={yyyymmdd}: sports.yahoo.co.jp returned 0 entries; trying keibalab.jp")

    # 4. Keibalab (all 1R-12R per venue)
    k_links = keibalab_race_links(yyyymmdd, venue_names)
    for rl in k_links:
        if is_card_fresh_and_final(existing_cards.get(rl["raceId"]), now_jst):
            skipped += 1
            continue
        entries = keibalab_entries_from_url(rl["href"])
        if entries:
            results.append({**rl, "entries": entries})
    if results or skipped > 0:
        return "keibalab", results

    return "none", []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-dates", type=int, default=2)
    args = parser.parse_args()

    now_jst = datetime.now(JST)
    targets = find_target_races(now_jst)
    if not targets:
        print("No races in active update window; skipping cleanly.")
        return 0

    latest = load_json(LATEST_JSON, {"schemaVersion": "1.0", "updatedAt": "", "raceDataCount": 0, "officialPrev4": {}})
    brd = load_json(BRD_JSON, {})
    dates = sorted({t["_date"].replace("-", "") for t in targets})[: args.max_dates]

    new_cards = 0
    seen_horse_names = set()
    sources_used = {}

    for d in dates:
        venues = sorted({str(t.get("venue") or "").strip() for t in targets if t["_date"].replace("-", "") == d and t.get("venue")})
        source_name, cards = fetch_date_with_fallback(d, venues, latest.get('liveRacecards') or {}, now_jst)
        sources_used[d] = source_name
        print(f"[SOURCE] date={d} -> {source_name} ({len(cards)} racecards across 1R-12R)")
        for card in cards:
            entries = card["entries"]
            for e in entries:
                if e.get("nameJa"):
                    seen_horse_names.add(e["nameJa"])
            if not args.dry_run:
                latest.setdefault("liveRacecards", {})[card["raceId"]] = {
                    "date": d,
                    "title": card["title"],
                    "raceId": card["raceId"],
                    "source": source_name,
                    "entriesCount": len(entries),
                    "entries": entries,
                    "postTime": _LAST_POST_TIMES.get(card["raceId"]) or _LAST_POST_TIMES.get(card.get("href", "")) or (latest.get("liveRacecards", {}).get(card["raceId"], {}).get("postTime") or ""),
                    "updatedAt": now_jst.isoformat(),
                }
            new_cards += 1

    # Save pending unseen horse names queue for update_horses.py (auto-purges mojibake)
    pending_file = DATA_DIR / "horses/_pending_queue.json"
    if not args.dry_run:
        existing_pending = {n for n in load_json(pending_file, []) if is_clean_name(n)}
        clean_new = {n for n in seen_horse_names if is_clean_name(n)}
        merged = sorted(existing_pending | clean_new)
        if merged != load_json(pending_file, []):
            save_json(pending_file, merged, compact=True)

    if not args.dry_run and new_cards > 0:
        latest["updatedAt"] = now_jst.strftime("%Y-%m-%dT%H:%M:%S+09:00")
        latest["raceDataCount"] = len(brd)
        latest["lastSourcesUsed"] = sources_used
        save_json(LATEST_JSON, latest, compact=True)
        print(f"Updated latest.json with {new_cards} live racecards (sources={sources_used}).")
    else:
        print(f"No live updates written (new_cards={new_cards}, sources={sources_used}, dry_run={args.dry_run}).")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"\n### Race Updater Sources\n- Updated cards: **{new_cards}**\n- Sources by date: `{sources_used}`\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
