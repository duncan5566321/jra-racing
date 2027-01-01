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
    """IMPORTANT: db.netkeiba.com requires UTF-8 encoding + match=b."""
    url = f"https://db.netkeiba.com/horse/list.html?word={quote(name_ja, encoding='utf-8')}&match=b"
    try:
        time.sleep(random.uniform(1.2, 2.4))
        r = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
        if r.status_code != 200:
            return None
        m = re.search(r"/horse/([0-9a-zA-Z]{10})/?", r.url)
        if m:
            return m.group(1)
        m2 = re.search(r"/horse/([0-9a-zA-Z]{10})/?", r.text)
        return m2.group(1) if m2 else None
    except Exception as exc:
        print(f"[WARN] search failed for {name_ja}: {exc}")
        return None


def fetch_profile(horse_id: str) -> dict | None:
    url = f"https://db.netkeiba.com/horse/{horse_id}/"
    try:
        time.sleep(random.uniform(1.2, 2.4))
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            print(f"[WARN] profile HTTP {r.status_code}: {url}")
            return None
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
            "pedigree": ped,
            "pedigreeIds": ped_ids,
            "status": "ok",
        }
    except Exception as exc:
        print(f"[WARN] profile error for {horse_id}: {exc}")
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-horses", type=int, default=15)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    pending = load_json(PENDING_FILE, [])
    if not pending:
        print("Pending horse queue empty; nothing to scan.")
        return 0

    names_pkg = load_json(NAMES_JSON, {"schemaVersion": "1.0", "names": {}})
    names_map = names_pkg.setdefault("names", {})
    idx_pkg = load_json(INDEX_JSON, {"schemaVersion": "1.0", "horses": []})
    idx_list = idx_pkg.setdefault("horses", [])
    known_ja = {h.get("ja") for h in idx_list if h.get("ja")}

    to_fetch = [n for n in pending if n not in known_ja][: args.max_horses]
    remaining = [n for n in pending if n not in set(to_fetch)]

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
            "trainer": "",
            "affiliation": "",
            "earningsJpy": 0,
            "starts": 0,
            "wins": 0,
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
