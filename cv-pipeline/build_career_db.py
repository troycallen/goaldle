"""
Build `cv-api/data/career_db.json` from Wikidata SPARQL for Goaldle's Career Path & Daily Player modes.

Fetches chronological senior club stints (start/end years) for the most notable footballers
in `cv-api/data/players_db.json` (ordered by Wikipedia sitelinks so every daily target is a
recognizable household name).
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAYERS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "players_db.json"
CAREER_DB_PATH = REPO_ROOT / "cv-api" / "data" / "career_db.json"
SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"

# Reuse clean club normalizations
CLUB_CLEAN = {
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
    "Southampton F.C.": "Southampton",
    "Paris Saint-Germain F.C.": "PSG",
    "Paris Saint-Germain": "PSG",
    "Olympique Lyonnais": "Lyon",
    "Olympique de Marseille": "Marseille",
    "Juventus F.C.": "Juventus",
    "Juventus FC": "Juventus",
    "FC Internazionale Milano": "Inter Milan",
    "A.C. Milan": "AC Milan",
    "SSC Napoli": "Napoli",
    "A.S. Roma": "AS Roma",
    "Inter Miami CF": "Inter Miami",
    "Al-Nassr FC": "Al-Nassr",
    "Al-Hilal SFC": "Al-Hilal",
    "Borussia Dortmund": "Borussia Dortmund",
    "Bayer 04 Leverkusen": "Bayer Leverkusen",
    "FC Porto": "Porto",
    "S.L. Benfica": "Benfica",
    "Sporting CP": "Sporting CP",
    "AFC Ajax": "Ajax",
    "PSV Eindhoven": "PSV Eindhoven",
    "Sevilla FC": "Sevilla",
    "Valencia CF": "Valencia",
    "Villarreal CF": "Villarreal",
    "AS Monaco FC": "Monaco",
    "Lille OSC": "Lille",
    "S.S. Lazio": "Lazio",
    "ACF Fiorentina": "Fiorentina",
    "Atalanta BC": "Atalanta",
    "Santos FC": "Santos",
    "CR Flamengo": "Flamengo",
    "Boca Juniors": "Boca Juniors",
    "Club Atlético Boca Juniors": "Boca Juniors",
    "River Plate": "River Plate",
    "Club Atlético River Plate": "River Plate",
    "LA Galaxy": "LA Galaxy",
    "Los Angeles FC": "LAFC",
}

SKIP_CLUB_TOKENS = (
    "national",
    "olympic",
    "under-",
    "u23",
    "u21",
    "u20",
    "u19",
    "u18",
    "u17",
    "u16",
    "youth",
    "academy",
    "ii",
    " b",
    "castilla",
    "atlètic",
    "juvenil",
    "primavera",
    "reserves",
    "all-stars",
    "xi",
    "selection",
)


def clean_club(raw: str) -> str:
    c = raw.strip()
    if not c or (c.startswith("Q") and c[1:].isdigit()):
        return ""
    low = c.lower()
    if any(tok in low for tok in SKIP_CLUB_TOKENS):
        return ""
    if c in CLUB_CLEAN:
        return CLUB_CLEAN[c]
    for suf in (" F.C.", " FC", " C.F.", " CF", " S.C.", " SC", " A.F.C.", " S.A.D."):
        if c.endswith(suf) and len(c) > len(suf) + 2:
            c = c[: -len(suf)].strip()
    return CLUB_CLEAN.get(c, c)


def fetch_top_careers(limit_players: int = 220) -> list[dict]:
    players = json.load(open(PLAYERS_DB_PATH, encoding="utf-8-sig"))
    player_names = {p["name"].lower(): p["name"] for p in players}

    # Query top footballers by sitelinks with club stints & start/end years
    query = """
    SELECT ?playerLabel ?sitelinks ?clubLabel ?start ?end WHERE {
      {
        SELECT ?player ?sitelinks WHERE {
          ?player wdt:P31 wd:Q5 ;
                  wdt:P106 wd:Q937857 ;
                  wdt:P21 wd:Q6581097 ;
                  wdt:P569 ?dob ;
                  wikibase:sitelinks ?sitelinks .
          FILTER(?sitelinks >= 75)
          FILTER(YEAR(?dob) >= 1968 && YEAR(?dob) <= 2008)
          FILTER NOT EXISTS { ?player wdt:P570 ?dod . }
        }
        ORDER BY DESC(?sitelinks)
        LIMIT 350
      }
      ?player p:P54 ?stmt .
      ?stmt ps:P54 ?club .
      OPTIONAL { ?stmt pq:P580 ?start . }
      OPTIONAL { ?stmt pq:P582 ?end . }
      SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
    }
    """
    url = f"{SPARQL_ENDPOINT}?{urllib.parse.urlencode({'query': query, 'format': 'json'})}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "GoaldleCareerBuilder/1.0 (https://goaldle.com)",
            "Accept": "application/sparql-results+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    by_player: dict[str, dict] = {}
    for row in data.get("results", {}).get("bindings", []):
        name = (row.get("playerLabel", {}).get("value") or "").strip()
        if name.lower() not in player_names:
            continue
        canonical = player_names[name.lower()]
        club = clean_club(row.get("clubLabel", {}).get("value") or "")
        if not club:
            continue
        start_raw = (row.get("start", {}).get("value") or "")[:4]
        end_raw = (row.get("end", {}).get("value") or "")[:4]
        if not start_raw.isdigit():
            continue
        sy = int(start_raw)
        if sy < 1985 or sy > 2026:
            continue
        ey = int(end_raw) if end_raw.isdigit() else None
        sl = int(row.get("sitelinks", {}).get("value") or 0)

        entry = by_player.setdefault(canonical, {"name": canonical, "sitelinks": sl, "stints": []})
        entry["stints"].append((sy, ey, club))

    results = []
    for canonical, info in sorted(by_player.items(), key=lambda kv: kv[1]["sitelinks"], reverse=True):
        # Sort chronologically and deduplicate/merge identical adjacent stints
        stints_sorted = sorted(set(info["stints"]), key=lambda x: (x[0], x[1] or 9999))
        merged = []
        for sy, ey, club in stints_sorted:
            if merged and merged[-1]["club"] == club and abs(sy - (merged[-1]["_ey"] or sy)) <= 1:
                if ey is None or (merged[-1]["_ey"] is not None and ey > merged[-1]["_ey"]):
                    merged[-1]["_ey"] = ey
            else:
                merged.append({"club": club, "_sy": sy, "_ey": ey})

        if len(merged) < 2 or len(merged) > 12:
            continue

        clean_stints = []
        for idx, m in enumerate(merged):
            sy, ey = m["_sy"], m["_ey"]
            if ey is None:
                yr = f"{sy}–present" if idx == len(merged) - 1 else f"{sy}–"
            elif ey == sy:
                yr = str(sy)
            else:
                yr = f"{sy}–{ey}"
            clean_stints.append({"club": m["club"], "years": yr})

        results.append({
            "name": canonical,
            "sitelinks": info["sitelinks"],
            "clubs": clean_stints,
        })
        if len(results) >= limit_players:
            break

    return results


def main():
    print("Querying Wikidata for top footballer careers...")
    careers = fetch_top_careers(limit_players=220)
    with open(CAREER_DB_PATH, "w", encoding="utf-8") as f:
        json.dump(careers, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(careers)} recognizable player careers to {CAREER_DB_PATH}")
    for sample in careers[:8]:
        clubs_str = " -> ".join(f"{c['club']} ({c['years']})" for c in sample["clubs"])
        print(f"  {sample['name']}: {clubs_str}")


if __name__ == "__main__":
    main()
