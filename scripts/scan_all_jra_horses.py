#!/usr/bin/env python3
"""
JRA 現役賽馬＋血統親馬（退役種牡馬／繁殖牝馬）＋全生涯所有級別戰績掃描工具
--------------------------------------------------------------------------
用途：
  在你的本機掃描 db.netkeiba.com 的公開馬匹資料，輸出 jra_horses_raw.jsonl。
  1. 自動抓每匹馬的基本資料、血統、賞金、通算戰績。
  2. 預設抓取「生涯所有級別完整比賽成績」（新馬～G1、地方、海外、含 raceId／通過順位／上がり3F／賠率／人氣／馬場／馬體重／賞金）。
  3. 自動「順藤摸瓜」抓取父馬（sire）、母馬（dam）、母父（bms）並自動去重。
  掃完後把 jra_horses_raw.jsonl 傳回來，就能一次整理、去重並補齊繁中譯名。

安裝套件（只需執行一次）：
  pip install requests beautifulsoup4

執行方式：
  # 1. 先掃你現有 horses.json 裡的 1,006 匹 + 全戰績 + 父／母／母父（推薦）
  python scan_all_jra_horses.py --mode list --horses data/horses.json --pedigree-depth 1

  # 2. 掃描 JRA 全部現役登錄馬 + 全戰績 + 父／母／母父（數量龐大，建議掛著跑）
  python scan_all_jra_horses.py --mode active --max-pages 120 --pedigree-depth 1

  # 3. 測試前 5 匹是否正常
  python scan_all_jra_horses.py --mode list --horses data/horses.json --limit 5 --pedigree-depth 1

  # 中途關掉沒關係，重新執行同一行指令會自動跳過已掃描過的馬！
"""

from __future__ import annotations

import argparse
import json
import random
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,zh-TW;q=0.8,en;q=0.6",
}


def now_jst() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def polite_get(session: requests.Session, url: str, timeout: int = 20) -> requests.Response:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            r = session.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 429:
                wait = 15 * (attempt + 1)
                print(f"  [429 請求過快] 休息 {wait} 秒後重試...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding or "euc-jp"
            return r
        except Exception as exc:
            last_err = exc
            wait = 3 * (attempt + 1)
            time.sleep(wait)
    raise RuntimeError(f"無法讀取 {url} ({last_err})")


def load_done_and_parents(out_path: Path) -> tuple[set[str], list[str]]:
    done: set[str] = set()
    parent_ids: list[str] = []
    if not out_path.exists():
        return done, parent_ids
    with out_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("horseId"):
                    done.add(str(obj["horseId"]))
                elif obj.get("queryName"):
                    done.add(f"name:{obj['queryName']}")
                pids = obj.get("pedigreeIds") or {}
                for k in ("sireId", "damId", "bmsId"):
                    pid = pids.get(k)
                    if pid:
                        parent_ids.append(str(pid))
            except json.JSONDecodeError:
                continue
    return done, parent_ids


def append_jsonl(out_path: Path, obj: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def parse_earnings_jpy(text: str) -> int | None:
    cleaned = text.replace(",", "").strip()
    total = 0
    matched = False
    m_oku = re.search(r"(\d+)\s*億", cleaned)
    if m_oku:
        total += int(m_oku.group(1)) * 100_000_000
        matched = True
    m_man = re.search(r"(\d+)\s*万", cleaned)
    if m_man:
        total += int(m_man.group(1)) * 10_000
        matched = True
    return total if matched else None


def parse_record(text: str) -> dict[str, int] | None:
    m = re.search(r"\[\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)\s*\]", text)
    if not m:
        return None
    w, s, t, u = (int(x) for x in m.groups())
    return {"starts": w + s + t + u, "wins": w, "seconds": s, "thirds": t, "unplaced": u}


def extract_horse_id_from_href(href: str) -> str | None:
    m = re.search(r"/horse/(?:ped/)?([0-9a-zA-Z]{10})/?", href or "")
    return m.group(1) if m else None


def extract_race_id_from_href(href: str) -> str | None:
    m = re.search(r"/race/(\d{12})/?", href or "")
    return m.group(1) if m else None


def search_horse_id(session: requests.Session, query_name: str, expected_trainer: str = "") -> str | None:
    encoded = quote_plus(query_name, encoding="euc-jp", errors="ignore")
    url = f"https://db.netkeiba.com/?pid=horse_list&word={encoded}&match=partial_name"
    r = polite_get(session, url)

    m_redirect = re.search(r"/horse/([0-9a-zA-Z]{10})/?", r.url)
    if m_redirect and "/horse/" in r.url:
        return m_redirect.group(1)

    soup = BeautifulSoup(r.text, "html.parser")
    candidates: list[tuple[int, str]] = []
    for tr in soup.select("table.nk_tb_common tr")[1:]:
        link = tr.select_one('a[href*="/horse/"]')
        if not link:
            continue
        hid = extract_horse_id_from_href(link.get("href", ""))
        if not hid:
            continue
        hname = link.get_text(strip=True)
        row_text = tr.get_text(" ", strip=True)
        score = 0
        if hname == query_name:
            score += 10
        elif query_name in hname:
            score += 3
        if expected_trainer and expected_trainer[:2] in row_text:
            score += 5
        candidates.append((score, hid))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1]))
    return candidates[0][1]


def parse_race_history(soup: BeautifulSoup, max_races: int = 0) -> list[dict[str, str]]:
    """
    Parse db.netkeiba.com table.db_h_race_results by dynamic header mapping
    so columns stay aligned even when optional columns appear/disappear.
    max_races=0 means capture ALL career starts across every grade/class.
    """
    table = soup.select_one("table.db_h_race_results")
    if not table:
        return []

    headers = [re.sub(r"\s+", "", th.get_text(strip=True)) for th in table.select("thead th")]
    tb = table.select_one("tbody")
    if not tb:
        return []

    rows = tb.select("tr")
    if max_races > 0:
        rows = rows[:max_races]

    header_map = {
        "日付": "date",
        "開催": "venue",
        "天気": "weather",
        "R": "raceNo",
        "レース名": "raceName",
        "頭数": "runners",
        "枠番": "waku",
        "馬番": "no",
        "オッズ": "odds",
        "人気": "popularity",
        "着順": "rank",
        "騎手": "jockey",
        "斤量": "carry",
        "距離": "distance",
        "馬場": "trackCond",
        "タイム": "time",
        "着差": "margin",
        "通過": "passing",
        "ペース": "pace",
        "上り": "last3f",
        "馬体重": "bodyWeight",
        "賞金": "prizeMan",
    }

    history: list[dict[str, str]] = []
    for tr in rows:
        tds = tr.select("td")
        if len(tds) < 10:
            continue
        item: dict[str, str] = {}
        for i, td in enumerate(tds):
            if i >= len(headers):
                break
            h_label = headers[i]
            field = header_map.get(h_label)
            if not field:
                continue
            val = re.sub(r"\s+", " ", td.get_text(" ", strip=True))
            if val != "":
                item[field] = val
            if field == "raceName":
                a = td.select_one('a[href*="/race/"]')
                if a:
                    rid = extract_race_id_from_href(a.get("href", ""))
                    if rid:
                        item["raceId"] = rid
        if item.get("date") or item.get("raceName"):
            history.append(item)
    return history


def fetch_profile(
    session: requests.Session,
    horse_id: str,
    role: str = "active",
    depth: int = 0,
    max_races: int = 0,
) -> dict[str, Any]:
    url = f"https://db.netkeiba.com/horse/{horse_id}/"
    r = polite_get(session, url)
    soup = BeautifulSoup(r.text, "html.parser")

    rec: dict[str, Any] = {
        "horseId": horse_id,
        "role": role,
        "pedigreeDepth": depth,
        "sourceUrl": url,
        "scannedAt": now_jst(),
    }

    title_el = soup.select_one(".horse_title h1")
    if title_el:
        rec["nameJa"] = re.sub(r"\s+", " ", title_el.get_text(strip=True))

    eng_el = soup.select_one(".horse_title .eng_name a, .horse_title .eng_name")
    if eng_el:
        rec["nameEn"] = re.sub(r"\s+", " ", eng_el.get_text(strip=True))

    txt_01 = soup.select_one(".horse_title .txt_01")
    if txt_01:
        header = txt_01.get_text(" ", strip=True)
        rec["statusLine"] = header
        rec["isActive"] = "現役" in header
        rec["isRetired"] = ("抹消" in header) or ("引退" in header) or ("繁殖" in header) or ("種牡馬" in header)
        for coat in ["黒鹿毛", "青鹿毛", "鹿毛", "栗毛", "栃栗毛", "芦毛", "白毛", "青毛"]:
            if coat in header:
                rec["coat"] = coat
                break
        m_sex = re.search(r"(牡|牝|セ)", header)
        if m_sex:
            rec["sex"] = m_sex.group(1)

    for tr in soup.select("table.db_prof_table tr"):
        th, td = tr.select_one("th"), tr.select_one("td")
        if not th or not td:
            continue
        label = th.get_text(strip=True)
        val = re.sub(r"\s+", " ", td.get_text(" ", strip=True))
        if label == "生年月日":
            m_d = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", val)
            if m_d:
                rec["birthDate"] = f"{int(m_d.group(1)):04d}-{int(m_d.group(2)):02d}-{int(m_d.group(3)):02d}"
                rec["birthYear"] = int(m_d.group(1))
        elif label == "調教師":
            m_aff = re.search(r"\((美浦|栗東|地方|海外)\)", val)
            if m_aff:
                rec["affiliation"] = m_aff.group(1)
            rec["trainer"] = re.sub(r"\(.*?\)", "", val).strip()
        elif label == "馬主":
            rec["owner"] = val
        elif label == "生産者":
            rec["breeder"] = val
        elif "獲得賞金" in label:
            if "地方" in label:
                rec["earningsNarRaw"] = val
                rec["earningsNarJpy"] = parse_earnings_jpy(val)
            else:
                rec["earningsRaw"] = val
                rec["earningsJpy"] = parse_earnings_jpy(val)
        elif label == "通算成績":
            rec["careerRaw"] = val
            rec["careerRecord"] = parse_record(val)

    def parse_ped_from_soup(ped_soup: BeautifulSoup) -> bool:
        table = ped_soup.select_one("table.blood_table")
        if not table:
            return False
        # Parse 5-gen /ped/ page by rowspan cells (col 0: sire/dam) or 2-gen fallback
        sire_a = dam_a = bms_a = None
        rows = table.select("tr")
        # In netkeiba /horse/ped/{id}/, col 0 has two rowspan=16 cells: row 0 = sire, row 16 = dam; row 16 col 1 = bms
        for tr in rows:
            for td in tr.select("td"):
                rs = td.get("rowspan")
                if rs == "16" and td.select_one("a[href*='/horse/']"):
                    a = td.select_one("a[href*='/horse/']")
                    if sire_a is None:
                        sire_a = a
                    elif dam_a is None:
                        dam_a = a
                elif rs == "8" and dam_a is not None and bms_a is None and td.select_one("a[href*='/horse/']"):
                    bms_a = td.select_one("a[href*='/horse/']")
        if sire_a and dam_a:
            rec["pedigree"] = {
                "sire": sire_a.get_text(strip=True),
                "dam": dam_a.get_text(strip=True),
                "bms": bms_a.get_text(strip=True) if bms_a else "",
            }
            rec["pedigreeIds"] = {
                "sireId": extract_horse_id_from_href(sire_a.get("href", "")),
                "damId": extract_horse_id_from_href(dam_a.get("href", "")),
                "bmsId": extract_horse_id_from_href(bms_a.get("href", "")) if bms_a else None,
            }
            return True
        blood_els = [a for a in table.select("td a[href*='/horse/']") if a.get_text(strip=True)]
        if len(blood_els) >= 6:
            rec["pedigree"] = {
                "sire": blood_els[0].get_text(strip=True),
                "dam": blood_els[3].get_text(strip=True),
                "bms": blood_els[4].get_text(strip=True),
            }
            rec["pedigreeIds"] = {
                "sireId": extract_horse_id_from_href(blood_els[0].get("href", "")),
                "damId": extract_horse_id_from_href(blood_els[3].get("href", "")),
                "bmsId": extract_horse_id_from_href(blood_els[4].get("href", "")),
            }
            return True
        return False

    if not parse_ped_from_soup(soup):
        try:
            ped_url = f"https://db.netkeiba.com/horse/ped/{horse_id}/"
            ped_resp = polite_get(session, ped_url)
            parse_ped_from_soup(BeautifulSoup(ped_resp.text, "html.parser"))
        except Exception as exc:
            rec["pedigreeError"] = str(exc)[:120]

    # Full career race history across all classes/grades
    # Try main page first, then dedicated /horse/result/{horse_id}/ page
    history = parse_race_history(soup, max_races=max_races)
    if not history:
        try:
            res_url = f"https://db.netkeiba.com/horse/result/{horse_id}/"
            res_resp = polite_get(session, res_url)
            history = parse_race_history(BeautifulSoup(res_resp.text, "html.parser"), max_races=max_races)
        except Exception as exc:
            rec["historyError"] = str(exc)[:120]
    rec["raceHistoryCount"] = len(history)
    rec["raceHistory"] = history

    return rec


def iter_active_jra_ids(session: requests.Session, max_pages: int, delay: float) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        url = (
            "https://db.netkeiba.com/?pid=horse_list"
            "&act=1&under_age=2&list=100&sort=prize"
            f"&page={page}"
        )
        print(f"[收集現役馬清單] 第 {page}/{max_pages} 頁 ...")
        r = polite_get(session, url)
        soup = BeautifulSoup(r.text, "html.parser")
        links = soup.select('table.nk_tb_common tr td a[href*="/horse/"]')
        page_new = 0
        for a in links:
            hid = extract_horse_id_from_href(a.get("href", ""))
            if not hid or hid in seen:
                continue
            seen.add(hid)
            ids.append(hid)
            page_new += 1
        print(f"  -> 本頁新增 {page_new} 匹（累計 {len(ids)} 匹）")
        if page_new == 0:
            break
        time.sleep(delay + random.uniform(0.2, 0.8))
    return ids


def enqueue_parents(
    queue: deque[tuple[str, str, int]],
    queued_ids: set[str],
    done_ids: set[str],
    pedigree_ids: dict[str, Any] | None,
    next_depth: int,
    max_depth: int,
) -> int:
    if next_depth > max_depth or not pedigree_ids:
        return 0
    added = 0
    for key, role in (("sireId", "sire"), ("damId", "dam"), ("bmsId", "bms")):
        pid = pedigree_ids.get(key)
        if not pid:
            continue
        pid = str(pid)
        if pid in done_ids or pid in queued_ids:
            continue
        queued_ids.add(pid)
        queue.append((pid, role, next_depth))
        added += 1
    return added


def main() -> None:
    parser = argparse.ArgumentParser(description="掃描 JRA 現役賽馬、退役親馬與完整生涯比賽成績")
    parser.add_argument("--mode", choices=["list", "active"], default="list", help="list=依 horses.json 掃描；active=掃描全部現役登錄馬")
    parser.add_argument("--horses", default="data/horses.json", help="mode=list 時讀取的 JSON 路徑")
    parser.add_argument("--out", default="jra_horses_raw.jsonl", help="輸出檔名（JSONL，支援斷點續傳）")
    parser.add_argument("--delay", type=float, default=1.8, help="每筆請求間隔秒數")
    parser.add_argument("--limit", type=int, default=0, help="本次最多掃描幾匹（0=全部，含親馬）")
    parser.add_argument("--max-pages", type=int, default=120, help="mode=active 最多掃幾頁（每頁 100 匹）")
    parser.add_argument("--pedigree-depth", type=int, default=1, help="追抓血統親馬層數：0=不抓、1=父／母／母父、2=含祖父母")
    parser.add_argument("--max-races", type=int, default=0, help="每匹最多保留幾場戰績：0=生涯全部級別戰績（預設）")
    args = parser.parse_args()

    out_path = Path(args.out)
    done_ids, existing_parent_ids = load_done_and_parents(out_path)
    parent_queue: deque[tuple[str, str, int]] = deque()
    queued_ids: set[str] = set()
    session = requests.Session()

    if args.pedigree_depth >= 1:
        for pid in existing_parent_ids:
            if pid not in done_ids and pid not in queued_ids:
                queued_ids.add(pid)
                parent_queue.append((pid, "pedigree", 1))

    print(f"已完成紀錄：{len(done_ids)} 筆｜待補親馬佇列：{len(parent_queue)} 筆（輸出檔：{out_path}）")

    count = 0

    def hit_limit() -> bool:
        return args.limit > 0 and count >= args.limit

    if args.mode == "list":
        hp = Path(args.horses)
        if not hp.exists():
            raise SystemExit(f"找不到檔案：{hp}，請先確認路徑或改用 --mode active")
        data = json.loads(hp.read_text(encoding="utf-8"))
        horses = data.get("horses", data if isinstance(data, list) else [])
        print(f"清單總計 {len(horses)} 匹（親馬層數：{args.pedigree_depth}｜戰績：{'全部' if args.max_races == 0 else args.max_races}）")
        for idx, h in enumerate(horses, start=1):
            if hit_limit():
                break
            hid = h.get("horseId")
            qname = h.get("nameJa") or h.get("nameEn") or h.get("key") or ""
            if (hid and str(hid) in done_ids) or f"name:{qname}" in done_ids:
                continue
            count += 1
            print(f"[{count}] ({idx}/{len(horses)}) {qname}")
            try:
                if not hid:
                    hid = search_horse_id(session, qname, h.get("trainer", ""))
                    time.sleep(args.delay + random.uniform(0.1, 0.7))
                if not hid and h.get("nameEn") and h.get("nameEn") != qname:
                    hid = search_horse_id(session, h["nameEn"], h.get("trainer", ""))
                    time.sleep(args.delay + random.uniform(0.1, 0.7))
                if not hid:
                    append_jsonl(out_path, {"queryName": qname, "role": "list", "status": "not_found", "scannedAt": now_jst()})
                    done_ids.add(f"name:{qname}")
                    print("  -> 找不到 ID")
                else:
                    hid = str(hid)
                    prof = fetch_profile(session, hid, role="list", depth=0, max_races=args.max_races)
                    prof["queryName"] = qname
                    prof["status"] = "ok"
                    append_jsonl(out_path, prof)
                    done_ids.add(hid)
                    added_p = enqueue_parents(parent_queue, queued_ids, done_ids, prof.get("pedigreeIds"), 1, args.pedigree_depth)
                    print(f"  -> OK {hid} {prof.get('nameJa', '')}｜戰績 {prof['raceHistoryCount']} 場｜+{added_p} 親馬")
            except Exception as exc:
                append_jsonl(out_path, {"queryName": qname, "horseId": hid, "role": "list", "status": "error", "error": str(exc)[:200], "scannedAt": now_jst()})
                print(f"  -> 錯誤：{exc}")
            time.sleep(args.delay + random.uniform(0.2, 0.8))
    else:
        ids = iter_active_jra_ids(session, args.max_pages, args.delay)
        print(f"共收集 {len(ids)} 匹現役馬 ID（親馬層數：{args.pedigree_depth}｜戰績：{'全部' if args.max_races == 0 else args.max_races}）")
        for idx, hid in enumerate(ids, start=1):
            if hit_limit():
                break
            if hid in done_ids:
                continue
            count += 1
            print(f"[{count}] ({idx}/{len(ids)}) horseId={hid}")
            try:
                prof = fetch_profile(session, hid, role="active", depth=0, max_races=args.max_races)
                prof["status"] = "ok"
                append_jsonl(out_path, prof)
                done_ids.add(hid)
                added_p = enqueue_parents(parent_queue, queued_ids, done_ids, prof.get("pedigreeIds"), 1, args.pedigree_depth)
                print(f"  -> OK {prof.get('nameJa', '')}｜戰績 {prof['raceHistoryCount']} 場｜+{added_p} 親馬")
            except Exception as exc:
                append_jsonl(out_path, {"horseId": hid, "role": "active", "status": "error", "error": str(exc)[:200], "scannedAt": now_jst()})
                print(f"  -> 錯誤：{exc}")
            time.sleep(args.delay + random.uniform(0.2, 0.8))

    if args.pedigree_depth >= 1 and parent_queue and not hit_limit():
        print(f"\n開始補齊血統親馬（退役種牡馬／繁殖牝馬），佇列共 {len(parent_queue)} 匹...")
        while parent_queue and not hit_limit():
            pid, role, depth = parent_queue.popleft()
            if pid in done_ids:
                continue
            count += 1
            print(f"[{count}] [親馬 d={depth}/{role}] (剩餘 {len(parent_queue)}) horseId={pid}")
            try:
                prof = fetch_profile(session, pid, role=role, depth=depth, max_races=args.max_races)
                prof["status"] = "ok"
                append_jsonl(out_path, prof)
                done_ids.add(pid)
                added_p = enqueue_parents(parent_queue, queued_ids, done_ids, prof.get("pedigreeIds"), depth + 1, args.pedigree_depth)
                extra = f"｜+{added_p} 上代" if added_p else ""
                print(f"  -> OK {prof.get('nameJa', '')}｜戰績 {prof['raceHistoryCount']} 場{extra}")
            except Exception as exc:
                append_jsonl(out_path, {"horseId": pid, "role": role, "pedigreeDepth": depth, "status": "error", "error": str(exc)[:200], "scannedAt": now_jst()})
                print(f"  -> 錯誤：{exc}")
            time.sleep(args.delay + random.uniform(0.2, 0.8))

    print(f"\n完成！本次處理 {count} 匹，結果已存至 {out_path}")


if __name__ == "__main__":
    main()
