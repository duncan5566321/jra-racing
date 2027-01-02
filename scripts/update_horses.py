#!/usr/bin/env python3
"""Incremental horse profile updater for the decoupled data/ architecture.

Key rules:
  - Uses db.netkeiba.com UTF-8 + match=b search (euc-jp + partial_name is broken!).
  - NEVER overwrites existing curated Traditional Chinese names in data/horses/names.json.
  - Appends unseen horses to names.json with zh="" and needsTranslation=true (or keeps existing zh).
  - Writes individual profiles to data/horses/profiles/<horseId>.json and syncs data/horses/index.json.
"""
import argparse
import json
import random
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
NAMES_JSON = DATA_DIR / "horses/names.json"
INDEX_JSON = DATA_DIR / "horses/index.json"
PROFILES_DIR = DATA_DIR / "horses/profiles"
PENDING_FILE = DATA_DIR / "horses/_pending_queue.json"
BUILTIN_RACE_DATA_JSON = DATA_DIR / "schedule/builtin_race_data.json"
SKIP_GAP_SOURCES = {"sire_manual_batch", "retired_top200_batch", "retired_raced_batch"}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,zh-TW;q=0.9,en;q=0.8",
}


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


def search_horse_id_utf8(name_ja: str) -> str | None:
    """Multi-source horse ID search (cross-domain fallback to avoid single-domain HTTP 403).
    Order: Sports Navi (Yahoo JP) -> 競馬ラボ (keibalab.jp) -> db.netkeiba.com.
    """
    q_utf8 = quote(name_ja, encoding="utf-8")
    # 1. Sports Navi (Yahoo JP)
    try:
        time.sleep(random.uniform(0.8, 1.4))
        r = requests.get(f"https://sports.yahoo.co.jp/keiba/directory/horse/search/?keyword={q_utf8}", headers=HEADERS, timeout=20, allow_redirects=True)
        if r.status_code == 200:
            m_url = re.search(r"/keiba/directory/horse/([0-9a-zA-Z]{10})/?", r.url)
            if m_url:
                return m_url.group(1)
            soup = BeautifulSoup(r.text, "lxml")
            for a in soup.select('a[href*="/keiba/directory/horse/"]'):
                txt = " ".join(a.get_text(" ", strip=True).split())
                if txt == name_ja:
                    mh = re.search(r"/keiba/directory/horse/([0-9a-zA-Z]{10})/?", a.get("href", ""))
                    if mh:
                        return mh.group(1)
        else:
            print(f"  [DEBUG] SportsNavi HTTP {r.status_code}")
    except Exception as exc:
        print(f"  [WARN] SportsNavi search error ({name_ja}): {exc}")

    # 2. 競馬ラボ (keibalab.jp)
    try:
        time.sleep(random.uniform(0.8, 1.4))
        r = requests.get(f"https://www.keibalab.jp/db/search/?target=horse&word={q_utf8}", headers=HEADERS, timeout=20, allow_redirects=True)
        if r.status_code == 200:
            m_url = re.search(r"/db/horse/([0-9a-zA-Z]{10})/?", r.url)
            if m_url:
                return m_url.group(1)
            soup = BeautifulSoup(r.text, "lxml")
            for a in soup.select('a[href*="/db/horse/"]'):
                txt = " ".join(a.get_text(" ", strip=True).split())
                if txt == name_ja:
                    mh = re.search(r"/db/horse/([0-9a-zA-Z]{10})/?", a.get("href", ""))
                    if mh:
                        return mh.group(1)
        else:
            print(f"  [DEBUG] Keibalab HTTP {r.status_code}")
    except Exception as exc:
        print(f"  [WARN] Keibalab search error ({name_ja}): {exc}")

    # 3. db.netkeiba.com fallback (with mandatory input=UTF-8)
    candidates = [
        f"https://db.netkeiba.com/horse/list.html?word={q_utf8}&match=b&input=UTF-8",
        f"https://db.netkeiba.com/?pid=horse_list&word={q_utf8}&match=b&input=UTF-8",
    ]
    for idx, url in enumerate(candidates):
        try:
            time.sleep(random.uniform(0.8, 1.4))
            r = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
            if r.status_code != 200:
                print(f"  [DEBUG] netkeiba HTTP {r.status_code} on #{idx+1}")
                continue
            m = re.search(r"/horse/([0-9a-zA-Z]{10})/?$", r.url)
            if m:
                return m.group(1)
            html = r.content.decode("euc_jp", errors="replace") if "euc" in (r.headers.get("Content-Type") or "").lower() else r.text
            soup = BeautifulSoup(html, "lxml")
            for a in soup.select('table.nk_tb_common a[href*="/horse/"], table a[href*="/horse/"]'):
                txt = " ".join(a.get_text(" ", strip=True).split())
                if txt == name_ja:
                    mh = re.search(r"/horse/([0-9a-zA-Z]{10})/?", a.get("href", ""))
                    if mh:
                        return mh.group(1)
        except Exception as exc:
            print(f"  [WARN] netkeiba search error ({name_ja}, #{idx+1}): {exc}")
    return None

def fetch_profile(horse_id: str) -> dict | None:
    url = f"https://db.netkeiba.com/horse/{horse_id}/"
    try:
        time.sleep(random.uniform(1.2, 2.4))
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            print(f"[WARN] profile HTTP {r.status_code}: {url}; trying keibalab fallback")
            kl_url = f"https://www.keibalab.jp/db/horse/{horse_id}/profile.html"
            kr = requests.get(kl_url, headers=HEADERS, timeout=20)
            if kr.status_code != 200:
                print(f"[WARN] keibalab profile HTTP {kr.status_code}: {kl_url}")
                return None
            ksoup = BeautifulSoup(kr.text, "lxml")
            kh1 = ksoup.select_one("h1")
            kname = " ".join(kh1.get_text(" ", strip=True).split()) if kh1 else ""
            kped = {"sire": "", "dam": "", "bms": ""}
            ktrainer = kaff = kowner = ""
            kstarts = kwins = kearn = 0
            for tr in ksoup.select("tr"):
                th, td = tr.select_one("th"), tr.select_one("td")
                if not th or not td:
                    continue
                k, v = th.get_text(strip=True), " ".join(td.get_text(" ", strip=True).split())
                if "父馬" in k: kped["sire"] = v
                elif "母馬" in k: kped["dam"] = v
                elif "馬主" in k: kowner = v
                elif "調教師" in k:
                    mt = re.match(r"^([^\(（]+)(?:[\(（]([^\)）]+)[\)）])?", v)
                    if mt: ktrainer, kaff = mt.group(1).strip(), (mt.group(2) or "").strip()
                elif "通算成績" in k:
                    mr = re.search(r"(\d+)戦(\d+)勝", v)
                    if mr: kstarts, kwins = int(mr.group(1)), int(mr.group(2))
                elif "獲得賞金" in k:
                    mo = re.search(r"(\d+)億", v)
                    mm = re.search(r"([\d,]+)万", v)
                    kearn = (int(mo.group(1)) * 100000000 if mo else 0) + (int(mm.group(1).replace(",", "")) * 10000 if mm else 0)
            if not kname:
                return None
            return {
                "horseId": horse_id, "role": "list", "sourceUrl": kl_url,
                "scannedAt": datetime.now(JST).isoformat(timespec="seconds"),
                "nameJa": kname, "nameEn": "", "statusLine": "現役",
                "isActive": True, "isRetired": False,
                "trainer": ktrainer, "affiliation": kaff, "owner": kowner,
                "career": {"starts": kstarts, "wins": kwins, "earningsJpy": kearn},
                "pedigree": kped, "pedigreeIds": {"sireId": "", "damId": "", "bmsId": ""},
                "status": "ok",
            }
        raw = r.content
        head = raw[:4096].decode("ascii", errors="ignore").lower()
        ct = (r.headers.get("Content-Type") or "").lower()
        cands = []
        if "utf-8" in ct or "utf-8" in head: cands.append("utf-8")
        if "euc-jp" in ct or "euc-jp" in head: cands.append("euc_jp")
        for f in ("utf-8", "euc_jp", "cp932"):
            if f not in cands: cands.append(f)
        html = None
        for enc in cands:
            try:
                html = raw.decode(enc)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        if html is None:
            html = raw.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "lxml")
        h1 = soup.select_one("div.horse_title h1")
        if not h1:
            return None
        name_ja = " ".join(h1.get_text(" ", strip=True).replace("\xa0", " ").split())
        en_el = soup.select_one("div.horse_title p.eng_name")
        name_en = " ".join(en_el.get_text(" ", strip=True).split()) if en_el else ""
        status_el = soup.select_one("div.horse_title p.txt_01")
        status_line = " ".join(status_el.get_text(" ", strip=True).replace("\xa0", " ").split()) if status_el else ""

        ped = {"sire": "", "dam": "", "bms": ""}
        ped_ids = {"sireId": "", "damId": "", "bmsId": ""}
        links = soup.select("table.blood_table a")
        if len(links) >= 1:
            ped["sire"] = links[0].get_text(strip=True)
            m = re.search(r"/horse/(?:ped/)?([0-9a-zA-Z]{10})", links[0].get("href", ""))
            if m:
                ped_ids["sireId"] = m.group(1)
        if len(links) >= 4:
            ped["dam"] = links[3].get_text(strip=True)
            m = re.search(r"/horse/(?:ped/)?([0-9a-zA-Z]{10})", links[3].get("href", ""))
            if m:
                ped_ids["damId"] = m.group(1)
        if len(links) >= 5:
            ped["bms"] = links[4].get_text(strip=True)
            m = re.search(r"/horse/(?:ped/)?([0-9a-zA-Z]{10})", links[4].get("href", ""))
            if m:
                ped_ids["bmsId"] = m.group(1)

        trainer = ""
        affiliation = ""
        owner = ""
        starts = 0
        wins = 0
        earnings_jpy = 0
        prof_table = soup.select_one("table.db_prof_table")
        if prof_table:
            for tr in prof_table.select("tr"):
                th = tr.select_one("th")
                td = tr.select_one("td")
                if not th or not td:
                    continue
                k = th.get_text(strip=True)
                v = " ".join(td.get_text(" ", strip=True).split())
                if "調教師" in k:
                    m_tr = re.match(r"^([^\(（]+)(?:[\(（]([^\)）]+)[\)）])?", v)
                    if m_tr:
                        trainer = m_tr.group(1).strip()
                        affiliation = (m_tr.group(2) or "").strip()
                elif "馬主" in k:
                    owner = v
                elif "通算成績" in k:
                    m_rec = re.search(r"(\d+)戦(\d+)勝", v)
                    if m_rec:
                        starts = int(m_rec.group(1))
                        wins = int(m_rec.group(2))
                elif "獲得賞金" in k:
                    m_man = re.search(r"([\d,]+)万", v)
                    if m_man:
                        earnings_jpy = int(m_man.group(1).replace(",", "")) * 10000

        return {
            "horseId": horse_id,
            "role": "list",
            "sourceUrl": url,
            "scannedAt": datetime.now(JST).isoformat(timespec="seconds"),
            "nameJa": name_ja,
            "nameEn": name_en,
            "statusLine": status_line,
            "isActive": "現役" in status_line,
            "isRetired": "現役" not in status_line,
            "trainer": trainer,
            "affiliation": affiliation,
            "owner": owner,
            "career": {"starts": starts, "wins": wins, "earningsJpy": earnings_jpy},
            "pedigree": ped,
            "pedigreeIds": ped_ids,
            "status": "ok",
        }
    except Exception as exc:
        print(f"[WARN] profile error for {horse_id}: {exc}")
        return None


def collect_missing_from_catalog(names_map: dict, known_ja: set[str]) -> list[str]:
    found = []
    seen = set(known_ja)
    brd = load_json(BUILTIN_RACE_DATA_JSON, {})
    if isinstance(brd, dict):
        for rdata in brd.values():
            for e in (rdata.get("entries") or []):
                nm = str(e.get("name") or "").strip()
                if nm and nm not in seen and not all(ord(c) < 128 for c in nm):
                    seen.add(nm)
                    found.append(nm)
    for nm, info in names_map.items():
        if nm in seen or all(ord(c) < 128 for c in nm):
            continue
        if (info or {}).get("source", "") in SKIP_GAP_SOURCES:
            continue
        seen.add(nm)
        found.append(nm)
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-horses", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    names_pkg = load_json(NAMES_JSON, {"schemaVersion": "1.0", "names": {}})
    names_map = names_pkg.setdefault("names", {})
    idx_pkg = load_json(INDEX_JSON, {"schemaVersion": "1.0", "horses": []})
    idx_list = idx_pkg.setdefault("horses", [])
    known_ja = {h.get("ja") for h in idx_list if h.get("ja")}

    pending = load_json(PENDING_FILE, [])
    if not isinstance(pending, list):
        pending = []
    auto_missing = collect_missing_from_catalog(names_map, known_ja)
    merged_queue = []
    for n in auto_missing + pending:
        if n and n not in known_ja and n not in merged_queue:
            merged_queue.append(n)
    if not merged_queue:
        print("Pending horse queue empty; nothing to scan.")
        return 0

    to_fetch = merged_queue[: args.max_horses]
    remaining = [n for n in merged_queue if n not in set(to_fetch)]

    added_profiles = 0
    added_names = 0
    for name_ja in to_fetch:
        print(f"[SCAN] {name_ja} ...")
        hid = search_horse_id_utf8(name_ja)
        if not hid:
            print(f"  -> not found")
            continue
        prof_path = PROFILES_DIR / f"{hid}.json"
        if prof_path.exists():
            print(f"  -> already exists: {hid}")
            continue
        prof = fetch_profile(hid)
        if not prof:
            continue
        if args.dry_run:
            print(f"  -> [dry-run] would save {hid} ({prof['nameEn']})")
            continue

        # Never overwrite curated translations
        if prof["nameJa"] not in names_map:
            names_map[prof["nameJa"]] = {
                "zh": "",
                "en": prof.get("nameEn") or "",
                "isHKJC": False,
                "needsTranslation": True,
                "source": "auto_pending",
            }
            added_names += 1
        cur_zh = names_map[prof["nameJa"]].get("zh") or ""
        cur_hkjc = bool(names_map[prof["nameJa"]].get("isHKJC"))
        prof["nameZh"] = cur_zh
        prof["isHKJC"] = cur_hkjc
        save_json(prof_path, prof, compact=True)
        idx_list.append({
            "id": hid,
            "role": "list",
            "ja": prof["nameJa"],
            "zh": cur_zh,
            "en": prof.get("nameEn") or "",
            "isHKJC": cur_hkjc,
            "sex": "",
            "birthYear": None,
            "active": prof["isActive"],
            "trainer": prof.get("trainer", ""),
            "affiliation": prof.get("affiliation", ""),
            "earningsJpy": (prof.get("career") or {}).get("earningsJpy", 0),
            "starts": (prof.get("career") or {}).get("starts", 0),
            "wins": (prof.get("career") or {}).get("wins", 0),
            "sire": prof["pedigree"].get("sire", ""),
            "dam": prof["pedigree"].get("dam", ""),
            "bms": prof["pedigree"].get("bms", ""),
            "races": 0,
        })
        added_profiles += 1

    if not args.dry_run:
        if added_names:
            names_pkg["totalNames"] = len(names_map)
            save_json(NAMES_JSON, names_pkg, compact=False)
        if added_profiles:
            idx_pkg["totalHorses"] = len(idx_list)
            save_json(INDEX_JSON, idx_pkg, compact=True)
        if remaining:
            save_json(PENDING_FILE, remaining, compact=True)
        elif PENDING_FILE.exists():
            PENDING_FILE.unlink()
    print(f"Done: +{added_profiles} profiles, +{added_names} pending names, {len(remaining)} queued.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
