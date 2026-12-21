import hashlib
import json
import os
import random
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


class VideoManager:
    def __init__(self, goals_db_path: Optional[str] = None, goals_dir: Optional[str] = None):
        base_dir = os.path.dirname(os.path.abspath(__file__))

        if goals_db_path is None:
            possible_paths = [
                os.path.join(base_dir, "data", "goals_db.json"),
                os.path.join(os.getcwd(), "data", "goals_db.json"),
                "data/goals_db.json",
            ]
            for path in possible_paths:
                if os.path.exists(path):
                    goals_db_path = path
                    break
            if goals_db_path is None:
                raise FileNotFoundError(f"goals_db.json not found. Searched: {possible_paths}")

        self.base_dir = base_dir
        self.goals_db_path = goals_db_path
        self.goals_dir = goals_dir or os.path.join(base_dir, "goals")
        self.blurred_dir = os.path.join(self.goals_dir, "blurred")
        self.media_base_url = os.environ.get(
            "MEDIA_BASE_URL", "https://pub-f87376b234ca48da9ee0cdb326bce7ee.r2.dev"
        ).rstrip("/")
        os.makedirs(self.blurred_dir, exist_ok=True)

        with open(goals_db_path, "r", encoding="utf-8-sig") as f:
            self.goals_db: List[Dict[str, Any]] = json.load(f)

    def get_all_goals(self) -> List[Dict[str, Any]]:
        """Return only approved/live goals (hides drafts pending QA)."""
        return [g for g in self.goals_db if g.get("status", "approved") != "draft"]

    def get_available_dates(self, today_str: Optional[str] = None) -> List[str]:
        """Return sorted list of playable scheduled dates up to and including today (UTC)."""
        today = today_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        dates = sorted({
            g["scheduled_date"]
            for g in self.get_all_goals()
            if g.get("scheduled_date") and g["scheduled_date"] <= today
        })
        return dates

    def get_daily_goal(self, date_str: Optional[str] = None) -> Dict[str, Any]:
        """Pick the scheduled goal for `date_str` (UTC), falling back to deterministic hashing."""
        live_goals = self.get_all_goals()
        if not live_goals:
            raise ValueError("No approved goals available in goals_db.json")

        day_key = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for goal in live_goals:
            if goal.get("scheduled_date") == day_key:
                return goal

        digest = hashlib.sha256(f"goaldle-{day_key}".encode("utf-8")).hexdigest()
        index = int(digest[:8], 16) % len(live_goals)
        return live_goals[index]

    def get_random_goal(self, exclude_id: Optional[str] = None) -> Dict[str, Any]:
        """Pick a random approved goal for practice mode, avoiding repeating the previous goal."""
        live_goals = self.get_all_goals()
        if not live_goals:
            raise ValueError("No approved goals available in goals_db.json")
        pool = [g for g in live_goals if str(g.get("id")) != str(exclude_id)]
        return random.choice(pool if pool else live_goals)

    def get_goal_by_id(self, goal_id: str) -> Optional[Dict[str, Any]]:
        for goal in self.goals_db:
            if str(goal.get("id")) == str(goal_id):
                return goal
        return None

    def _resolve_path(self, db_path: str) -> str:
        rel = db_path.replace("\\", "/")
        if rel.startswith("cv-api/"):
            rel = rel[len("cv-api/") :]
        return os.path.join(self.base_dir, rel)

    def resolve_blurred_file(self, goal: Dict[str, Any]) -> Optional[str]:
        path = self._resolve_path(goal["blurred_video"])
        return path if os.path.exists(path) else None

    def resolve_original_file(self, goal: Dict[str, Any]) -> Optional[str]:
        path = self._resolve_path(goal["original_video"])
        return path if os.path.exists(path) else None

    def resolve_remote_blurred_url(self, goal: Dict[str, Any]) -> Optional[str]:
        """Return Cloudflare R2 / CDN URL if MEDIA_BASE_URL is configured."""
        if not self.media_base_url:
            return None
        key = goal.get("blurred_key") or goal["blurred_video"].replace("cv-api/goals/", "")
        return f"{self.media_base_url}/{key.lstrip('/')}"

    def resolve_remote_original_url(self, goal: Dict[str, Any]) -> Optional[str]:
        """Return Cloudflare R2 / CDN reveal URL if MEDIA_BASE_URL is configured."""
        if not self.media_base_url:
            return None
        key = goal.get("original_key") or goal["original_video"].replace("cv-api/goals/", "")
        return f"{self.media_base_url}/{key.lstrip('/')}"
