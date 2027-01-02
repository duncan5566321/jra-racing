#!/usr/bin/env python3
"""Recompute summary counts & updatedAt in data/meta.json after an update run."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
META_JSON = DATA_DIR / "meta.json"


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    meta = load_json(META_JSON, {"schemaVersion": "2.0-decoupled"})
    names_pkg = load_json(DATA_DIR / "horses/names.json", {"names": {}})
    idx_pkg = load_json(DATA_DIR / "horses/index.json", {"horses": []})
    courses_pkg = load_json(DATA_DIR / "courses.json", {"courses": []})
    r26 = load_json(DATA_DIR / "schedule/2026_races.json", [])
    r27 = load_json(DATA_DIR / "schedule/2027_races.json", [])
    brd = load_json(DATA_DIR / "schedule/builtin_race_data.json", {})

    horses = idx_pkg.get("horses") or []
    names_map = names_pkg.get("names") or {}
    translated = sum(1 for v in names_map.values() if (v.get("zh") or "").strip())
    hkjc = sum(1 for v in names_map.values() if v.get("isHKJC"))

    meta["generatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta["coursesCount"] = len(courses_pkg.get("courses") or [])
    meta["races2026Count"] = len(r26)
    meta["races2027Count"] = len(r27)
    meta["builtinRaceDataCount"] = len(brd)
    meta["horsesTotalProfiles"] = len(horses)
    meta["horsesMainList"] = sum(1 for h in horses if h.get("role") == "list")
    meta["horsesActiveCount"] = sum(1 for h in horses if h.get("active") is True)
    meta["horsesPedigreeParents"] = sum(1 for h in horses if h.get("role") != "list")
    meta["horsesTotalCareerRaces"] = sum(int(h.get("races") or 0) for h in horses)
    meta["namesTranslatedCount"] = translated
    meta["namesHkjcVerifiedCount"] = hkjc
    meta["namesManualCount"] = translated - hkjc

    META_JSON.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = (
        f"### JRA Auto-Update Summary\n"
        f"- Updated: `{meta['generatedAt']}`\n"
        f"- Courses: **{meta['coursesCount']}**\n"
        f"- Races: 2026 **{meta['races2026Count']}** / 2027 **{meta['races2027Count']}**\n"
        f"- Horses: **{meta['horsesTotalProfiles']}** ({meta['horsesMainList']} main + {meta['horsesPedigreeParents']} parents)\n"
        f"- Translated Names: **{meta['namesTranslatedCount']}** ({meta['namesHkjcVerifiedCount']} HKJC verified)\n"
    )
    print(summary)
    gh_sum = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_sum:
        with open(gh_sum, "a", encoding="utf-8") as f:
            f.write(summary + "\n")


if __name__ == "__main__":
    main()
