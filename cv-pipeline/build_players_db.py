"""
Expand & refresh `cv-api/data/players_db.json` from Wikidata SPARQL.

Fetches the most notable male association footballers (ordered by Wikipedia
sitelink count so only genuinely recognizable current stars & legends are
included), maps positions to Goaldle's exact categories, preserves all existing
entries in `players_db.json`, and saves clean UTF-8 (no BOM).

Usage:
  python cv-pipeline/build_players_db.py --limit 1200
"""

from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAYERS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "players_db.json"

SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"

SPARQL_QUERY_TEMPLATE = """
SELECT ?player ?playerLabel ?dob ?height ?countryLabel ?posLabel ?teamLabel ?sitelinks WHERE {{
  ?player wdt:P31 wd:Q5 ;
          wdt:P106 wd:Q937857 ;
          wdt:P21 wd:Q6581097 ;
          wdt:P569 ?dob ;
          wdt:P2048 ?height ;
          wdt:P1532 ?country ;
          wdt:P413 ?pos ;
          wdt:P54 ?team ;
          wikibase:sitelinks ?sitelinks .
  FILTER(?sitelinks >= 45)
  FILTER(YEAR(?dob) >= 1955 && YEAR(?dob) <= 2009)
  FILTER NOT EXISTS {{ ?player wdt:P570 ?dod . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}
ORDER BY DESC(?sitelinks)
LIMIT {raw_limit}
"""

POSITION_MAP = {
    "forward": "Striker",
    "striker": "Striker",
    "centre-forward": "Striker",
    "center-forward": "Striker",
    "second striker": "Striker",
    "winger": "Winger",
    "left winger": "Winger",
    "right winger": "Winger",
    "midfielder": "Midfielder",
    "central midfielder": "Midfielder",
    "attacking midfielder": "Midfielder",
    "defensive midfielder": "Midfielder",
    "wide midfielder": "Midfielder",
    "left midfielder": "Midfielder",
    "right midfielder": "Midfielder",
    "defender": "Centre Back",
    "centre-back": "Centre Back",
    "center-back": "Centre Back",
    "sweeper": "Centre Back",
    "full-back": "Wing Back",
    "left-back": "Wing Back",
    "right-back": "Wing Back",
    "wing-back": "Wing Back",
    "goalkeeper": "Goalkeeper",
}

COUNTRY_NORMALIZE = {
    "United Kingdom": "England",
    "Republic of Ireland": "Ireland",
    "People's Republic of China": "China",
    "Côte d'Ivoire": "Ivory Coast",
    "Czechia": "Czech Republic",
    "United States of America": "United States",
    "Korea Republic": "South Korea",
    "Bosnia and Herzegovina": "Bosnia",
    "Kingdom of the Netherlands": "Netherlands",
}

TEAM_NORMALIZE = {
    "FC Barcelona": "Barcelona",
    "Real Madrid CF": "Real Madrid",
    "Atlético Madrid": "Atletico Madrid",
    "Atlético de Madrid": "Atletico Madrid",
    "FC Bayern Munich": "Bayern Munich",
    "Chelsea F.C.": "Chelsea",
    "Liverpool F.C.": "Liverpool",
    "Arsenal F.C.": "Arsenal",
    "Manchester United F.C.": "Manchester United",
    "Manchester City F.C.": "Manchester City",
    "Tottenham Hotspur F.C.": "Tottenham",
    "West Ham United F.C.": "West Ham",
    "Newcastle United F.C.": "Newcastle",
    "Aston Villa F.C.": "Aston Villa",
    "Everton F.C.": "Everton",
    "Leicester City F.C.": "Leicester",
    "Crystal Palace F.C.": "Crystal Palace",
    "Brighton & Hove Albion F.C.": "Brighton",
    "Fulham F.C.": "Fulham",
    "Brentford F.C.": "Brentford",
    "Wolverhampton Wanderers F.C.": "Wolves",
    "Southampton F.C.": "Southampton",
    "Paris Saint-Germain F.C.": "PSG",
    "Paris Saint-Germain": "PSG",
    "Olympique Lyonnais": "Lyon",
    "Olympique de Marseille": "Marseille",
    "Juventus F.C.": "Juventus",
    "Juventus FC": "Juventus",
    "Inter Milan": "Inter Milan",
    "FC Internazionale Milano": "Inter Milan",
    "A.C. Milan": "AC Milan",
    "AC Milan": "AC Milan",
    "SSC Napoli": "Napoli",
    "A.S. Roma": "AS Roma",
    "AS Roma": "AS Roma",
    "Inter Miami CF": "Inter Miami",
    "Al-Nassr FC": "Al-Nassr",
    "Al-Hilal SFC": "Al-Hilal",
    "Borussia Dortmund": "Borussia Dortmund",
    "Bayer 04 Leverkusen": "Bayer Leverkusen",
    "RB Leipzig": "RB Leipzig",
    "FC Porto": "Porto",
    "S.L. Benfica": "Benfica",
    "Sporting CP": "Sporting CP",
    "AFC Ajax": "Ajax",
    "PSV Eindhoven": "PSV Eindhoven",
}


def map_position(raw: str) -> Optional[str]:
    low = raw.strip().lower()
    if low in POSITION_MAP:
        return POSITION_MAP[low]
    for key, val in POSITION_MAP.items():
        if key in low:
            return val
    return None


def parse_height_cm(raw: str) -> Optional[int]:
    try:
        val = float(raw)
    except ValueError:
        return None
    if 1.4 <= val <= 2.2:
        val *= 100.0
    cm = int(round(val))
    return cm if 155 <= cm <= 212 else None


def parse_age(dob_str: str) -> Optional[int]:
    try:
        dt = datetime.fromisoformat(dob_str.replace("Z", "+00:00")).date()
    except ValueError:
        return None
    today = date.today()
    age = today.year - dt.year - ((today.month, today.day) < (dt.month, dt.day))
    return age if 16 <= age <= 75 else None


def clean_team_name(raw: str) -> str:
    t = raw.strip()
    if t in TEAM_NORMALIZE:
        return TEAM_NORMALIZE[t]
    # Skip national/youth/olympic teams as club name
    low_t = t.lower()
    if any(tok in low_t for tok in ("national", "olympic", "under-", "u21", "u20", "u19", "u18", "u17")):
        return ""
    for suffix in (" F.C.", " FC", " C.F.", " CF", " S.C.", " SC", " A.F.C."):
        if t.endswith(suffix) and len(t) > len(suffix) + 2:
            t = t[: -len(suffix)].strip()
    return TEAM_NORMALIZE.get(t, t)


def fetch_wikidata_players(raw_limit: int = 8000) -> List[Dict]:
    query = SPARQL_QUERY_TEMPLATE.format(raw_limit=raw_limit)
    url = f"{SPARQL_ENDPOINT}?{urllib.parse.urlencode({'query': query, 'format': 'json'})}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GoaldlePlayerBuilder/2.0 (https://goaldle.com)",
            "Accept": "application/sparql-results+json",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("results", {}).get("bindings", [])


def main() -> None:
    parser = argparse.ArgumentParser(description="Expand Goaldle players_db.json from Wikidata")
    parser.add_argument("--limit", type=int, default=1200, help="Target max total players")
    args = parser.parse_args()

    with open(PLAYERS_DB_PATH, "r", encoding="utf-8-sig") as f:
        existing: List[Dict] = json.load(f)

    seen_names = {p["name"].lower() for p in existing}
    print(f"Loaded {len(existing)} existing players. Querying Wikidata...")

    bindings = fetch_wikidata_players(raw_limit=10000)
    print(f"Received {len(bindings)} raw rows from Wikidata. Deduplicating & cleaning...")

    candidates: Dict[str, Dict] = {}
    for row in bindings:
        name = (row.get("playerLabel", {}).get("value") or "").strip()
        if not name or name.startswith("Q") and name[1:].isdigit():
            continue
        if name.lower() in seen_names or name.lower() in candidates:
            continue

        team = clean_team_name(row.get("teamLabel", {}).get("value") or "")
        if not team:
            continue

        pos = map_position(row.get("posLabel", {}).get("value") or "")
        if not pos or pos == "Goalkeeper":
            continue

        dob_raw = (row.get("dob", {}).get("value") or "")[:10]
        age = parse_age(dob_raw)
        height_cm = parse_height_cm(row.get("height", {}).get("value") or "")
        country = (row.get("countryLabel", {}).get("value") or "").strip()
        country = COUNTRY_NORMALIZE.get(country, country)
        if not age or not height_cm or not country or country.startswith("Q"):
            continue

        candidates[name.lower()] = {
            "name": name,
            "team": team,
            "position": pos,
            "nationality": country,
            "birth_date": dob_raw,
            "age": age,
            "height": f"{height_cm}cm",
        }
        if len(existing) + len(candidates) >= args.limit:
            break

    merged = existing + list(candidates.values())
    with open(PLAYERS_DB_PATH, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, ensure_ascii=False)

    print(f"Added {len(candidates)} new players -> Total in players_db.json: {len(merged)}")


if __name__ == "__main__":
    main()
