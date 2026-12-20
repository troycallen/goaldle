"""
Goaldle Automatic Goal Discovery CLI

Fetches top-upvoted recent goal clips from r/soccer (no API key needed),
matches the scorer against `cv-api/data/players_db.json`, and appends new
candidates directly to `cv-pipeline/goal_queue.csv` so you never have to
manually search for or download goal videos.

Usage:
  python cv-pipeline/discover_goals.py --timeframe week --limit 25
  python cv-pipeline/ingest_goal.py --batch-queue --upload-r2
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAYERS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "players_db.json"
GOALS_DB_PATH = REPO_ROOT / "cv-api" / "data" / "goals_db.json"
DEFAULT_QUEUE_PATH = Path(__file__).resolve().parent / "goal_queue.csv"

# Video hosts that yt-dlp reliably handles
SUPPORTED_DOMAINS = (
    "streamin.",
    "streamff.",
    "streamable.com",
    "dubz.",
    "v.redd.it",
    "youtube.com",
    "youtu.be",
    "clippituser.tv",
    "caulse.com",
)

# Matches r/soccer goal titles like "Arsenal [2] - 1 Chelsea - Bukayo Saka 67'"
GOAL_SCORE_PATTERN = re.compile(r"\[\d+\]")


def load_player_names() -> List[str]:
    with open(PLAYERS_DB_PATH, "r", encoding="utf-8") as f:
        players = json.load(f)
    # Sort longest-first so full names match before shorter surnames
    return sorted([p["name"] for p in players], key=len, reverse=True)


def match_scorer_in_title(title: str, player_names: List[str]) -> Optional[str]:
    title_lower = title.lower()
    for full_name in player_names:
        if full_name.lower() in title_lower:
            return full_name
    # Fallback: match unique last name (5+ chars to avoid false positives)
    for full_name in player_names:
        parts = full_name.split()
        if len(parts) >= 2 and len(parts[-1]) >= 5:
            surname = parts[-1].lower()
            if re.search(rf"\b{re.escape(surname)}\b", title_lower):
                return full_name
    return None


def fetch_reddit_goals(timeframe: str = "week", limit: int = 50) -> List[Dict]:
    url = f"https://www.reddit.com/r/soccer/top.json?t={timeframe}&limit={min(limit, 100)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "GoaldleDiscoveryBot/2.0 (personal project)"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [child["data"] for child in data.get("data", {}).get("children", [])]


def load_existing_urls(queue_path: Path) -> Set[str]:
    seen: Set[str] = set()
    if queue_path.exists():
        with open(queue_path, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("url"):
                    seen.add(row["url"].strip())
    if GOALS_DB_PATH.exists():
        with open(GOALS_DB_PATH, "r", encoding="utf-8") as f:
            for g in json.load(f):
                if g.get("source_url"):
                    seen.add(g["source_url"].strip())
    return seen


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-discover goal clips into goal_queue.csv")
    parser.add_argument("--timeframe", choices=["day", "week", "month", "year"], default="week")
    parser.add_argument("--limit", type=int, default=60, help="Number of top r/soccer posts to scan")
    parser.add_argument("--min-upvotes", type=int, default=150, help="Minimum upvotes to include")
    parser.add_argument("--max-duration", type=str, default="0:12", help="Default clip end trim (e.g. 0:12)")
    parser.add_argument("--queue", default=str(DEFAULT_QUEUE_PATH), help="Output CSV queue path")
    args = parser.parse_args()

    queue_path = Path(args.queue)
    player_names = load_player_names()
    seen_urls = load_existing_urls(queue_path)

    print(f"Scanning top {args.limit} r/soccer posts ({args.timeframe})...")
    posts = fetch_reddit_goals(timeframe=args.timeframe, limit=args.limit)

    new_rows = []
    for post in posts:
        title = post.get("title", "")
        url = (post.get("url_overridden_by_dest") or post.get("url") or "").strip()
        score = int(post.get("score", 0))

        if score < args.min_upvotes or not url or url in seen_urls:
            continue
        if not GOAL_SCORE_PATTERN.search(title):
            continue
        if not any(domain in url.lower() for domain in SUPPORTED_DOMAINS):
            continue

        scorer = match_scorer_in_title(title, player_names)
        if not scorer:
            continue

        seen_urls.add(url)
        new_rows.append(
            {
                "url": url,
                "start": "0:00",
                "end": args.max_duration,
                "scorer": scorer,
                "scheduled_date": "",
                "source_title": title[:120],
                "upvotes": score,
            }
        )

    file_exists = queue_path.exists()
    fieldnames = ["url", "start", "end", "scorer", "scheduled_date", "source_title", "upvotes"]
    with open(queue_path, "a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        writer.writerows(new_rows)

    print(f"Added {len(new_rows)} new goal candidates to {queue_path}")
    for row in new_rows:
        print(f"  + [{row['upvotes']}↑] {row['scorer']}: {row['source_title']}")


if __name__ == "__main__":
    main()
