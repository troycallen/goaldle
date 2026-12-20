"""
Goaldle Automatic Goal Discovery CLI (YouTube Official League Feeds + yt-dlp)

Pulls recent short-form goal clips from official football league YouTube RSS
feeds (zero API keys, never blocked) or any YouTube playlist/search via yt-dlp,
matches the scorer against `cv-api/data/players_db.json`, and appends new
candidates directly into `cv-pipeline/goal_queue.csv`.

Usage:
  # Scan official league YouTube feeds (Premier League, Bundesliga, MLS, etc.):
  python cv-pipeline/discover_goals.py

  # Or search YouTube for iconic goal shorts for players in players_db.json:
  python cv-pipeline/discover_goals.py --search "Premier League iconic goal" --limit 30

  # Or pull from any YouTube playlist URL:
  python cv-pipeline/discover_goals.py --playlist "https://www.youtube.com/playlist?list=..."

  # Then batch-download, SAM 2.1 blur, QA & upload:
  python cv-pipeline/ingest_goal.py --batch-queue --upload-r2
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAYERS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "players_db.json"
GOALS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "goals_db.json"
DEFAULT_QUEUE_PATH = Path(__file__).resolve().parent / "goal_queue.csv"

# Official football league YouTube channels (public Atom RSS feeds)
LEAGUE_CHANNELS: Dict[str, str] = {
    "Premier League": "UCG5qGWdu8nIRZqJ_GgDwQ-w",
    "Bundesliga": "UC6UL29enLNe4mqwTfAyeNuw",
    "MLS": "UCSZbXT5TLLW_i-5W8FZpFsg",
    "Serie A": "UCBJeMCIeLQos7wacox4hmLQ",
    "La Liga": "UCTv-Xahzll3Y1d7qX-0J19A",
    "Ligue 1": "UCQsH5XtqOWoT3qLyOEfzfBg",
}

# Skip non-goal chatter (press conferences, podcasts, FPL, parades)
SKIP_KEYWORDS = (
    "press conference",
    "interview",
    "podcast",
    "fpl",
    "deadline",
    "parade",
    "reacts to",
    "reaction",
    "training",
    "unboxing",
    "behind the scenes",
    "live",
)

GOAL_HINT_KEYWORDS = (
    "goal",
    "strike",
    "volley",
    "free kick",
    "free-kick",
    "screamer",
    "golazo",
    "banger",
    "finish",
    "winner",
    "curler",
    "bicycle",
    "chip",
    "hat-trick",
    "hat trick",
    "lob",
    "rocket",
)


def load_player_names() -> List[str]:
    with open(PLAYERS_DB_PATH, "r", encoding="utf-8-sig") as f:
        players = json.load(f)
    return sorted([p["name"] for p in players], key=len, reverse=True)


def match_scorer_in_title(title: str, player_names: List[str]) -> Optional[str]:
    title_lower = title.lower()
    for full_name in player_names:
        if full_name.lower() in title_lower:
            return full_name
    for full_name in player_names:
        parts = full_name.split()
        if len(parts) >= 2 and len(parts[-1]) >= 5:
            surname = parts[-1].lower()
            if re.search(rf"\b{re.escape(surname)}\b", title_lower):
                return full_name
    return None


def fetch_league_rss_entries() -> List[Dict[str, str]]:
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    items: List[Dict[str, str]] = []
    for league, channel_id in LEAGUE_CHANNELS.items():
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            xml_bytes = urllib.request.urlopen(rss_url, timeout=12).read()
            root = ET.fromstring(xml_bytes)
            for entry in root.findall("atom:entry", ns):
                title_el = entry.find("atom:title", ns)
                link_el = entry.find("atom:link", ns)
                if title_el is not None and link_el is not None:
                    items.append(
                        {
                            "source": league,
                            "title": (title_el.text or "").strip(),
                            "url": link_el.attrib.get("href", "").strip(),
                        }
                    )
        except Exception as exc:
            print(f"  [warn] {league} feed skipped: {exc}")
    return items


def fetch_ytdlp_entries(target: str, limit: int = 30) -> List[Dict[str, str]]:
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        raise RuntimeError("yt-dlp not found. Install with: pip install yt-dlp")
    cmd = [yt_dlp, "--flat-playlist", "--dump-single-json", "--playlist-end", str(limit), target]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    data = json.loads(res.stdout)
    entries = data.get("entries") or []
    items: List[Dict[str, str]] = []
    for e in entries:
        vid_id = e.get("id")
        url = e.get("webpage_url") or e.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
        title = (e.get("title") or "").strip()
        duration = e.get("duration")
        # Prefer short clips (<= 60s) when duration metadata is present
        if duration and duration > 75:
            continue
        if url and title:
            items.append({"source": "yt-dlp", "title": title, "url": url})
    return items


def load_existing_urls(queue_path: Path) -> Set[str]:
    seen: Set[str] = set()
    if queue_path.exists():
        with open(queue_path, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("url"):
                    seen.add(row["url"].strip())
    if GOALS_DB_PATH.exists():
        with open(GOALS_DB_PATH, "r", encoding="utf-8-sig") as f:
            for g in json.load(f):
                if g.get("source_url"):
                    seen.add(g["source_url"].strip())
    return seen


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-discover goal clips into goal_queue.csv")
    parser.add_argument("--search", help="Optional YouTube search query (e.g. 'Premier League goal shorts')")
    parser.add_argument("--playlist", help="Optional YouTube playlist URL to scan")
    parser.add_argument("--limit", type=int, default=30, help="Max videos to scan for --search/--playlist")
    parser.add_argument("--max-duration", type=str, default="0:12", help="Default clip end trim (e.g. 0:12)")
    parser.add_argument("--shorts-only", action="store_true", help="Only include YouTube Shorts URLs")
    parser.add_argument("--queue", default=str(DEFAULT_QUEUE_PATH), help="Output CSV queue path")
    args = parser.parse_args()

    queue_path = Path(args.queue)
    player_names = load_player_names()
    seen_urls = load_existing_urls(queue_path)

    if args.playlist:
        print(f"Scanning YouTube playlist ({args.limit} max)...")
        entries = fetch_ytdlp_entries(args.playlist, limit=args.limit)
    elif args.search:
        print(f"Searching YouTube for '{args.search}' ({args.limit} max)...")
        entries = fetch_ytdlp_entries(f"ytsearch{args.limit}:{args.search}", limit=args.limit)
    else:
        print(f"Scanning {len(LEAGUE_CHANNELS)} official football league YouTube feeds...")
        entries = fetch_league_rss_entries()

    new_rows = []
    for item in entries:
        title = item["title"]
        url = item["url"]
        title_lower = title.lower()

        if not url or url in seen_urls:
            continue
        if args.shorts_only and "/shorts/" not in url:
            continue
        if any(bad in title_lower for bad in SKIP_KEYWORDS):
            continue

        scorer = match_scorer_in_title(title, player_names)
        if not scorer:
            continue

        is_short = "/shorts/" in url
        has_goal_word = any(kw in title_lower for kw in GOAL_HINT_KEYWORDS)
        if not (is_short or has_goal_word):
            continue

        seen_urls.add(url)
        new_rows.append(
            {
                "url": url,
                "start": "0:00",
                "end": args.max_duration,
                "scorer": scorer,
                "scheduled_date": "",
                "source_title": f"[{item['source']}] {title}"[:120],
            }
        )

    file_exists = queue_path.exists()
    fieldnames = ["url", "start", "end", "scorer", "scheduled_date", "source_title"]
    with open(queue_path, "a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerows(new_rows)

    print(f"Added {len(new_rows)} new goal candidate(s) to {queue_path}")
    for row in new_rows:
        print(f"  + {row['scorer']}: {row['source_title']} -> {row['url']}")


if __name__ == "__main__":
    main()
