import hashlib
import json
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from video_manager import VideoManager


@dataclass
class ComparisonResult:
    attribute: str
    guess_value: str
    status: str  # "exact", "partial", "none"
    hint: str = ""


@dataclass
class GameSession:
    session_id: str
    mode: str  # "daily", "archive", "player", or "career"
    date_key: str
    goal: Optional[Dict[str, Any]]
    target_player: Dict[str, Any]
    guesses: List[Dict[str, Any]] = field(default_factory=list)
    max_guesses: int = 6
    is_winner: bool = False
    game_over: bool = False
    created_at: float = field(default_factory=time.time)
    career_clubs: Optional[List[Dict[str, str]]] = None


class GoaldleGame:
    SESSION_TTL_SECONDS = 60 * 60 * 24  # 24 hours

    def __init__(self, players_db_path: str = "data/players_db.json"):
        with open(players_db_path, "r", encoding="utf-8-sig") as f:
            self.players: List[Dict[str, Any]] = json.load(f)

        career_path = os.path.join(os.path.dirname(os.path.abspath(players_db_path)), "career_db.json")
        if os.path.exists(career_path):
            with open(career_path, "r", encoding="utf-8-sig") as f:
                self.careers: List[Dict[str, Any]] = json.load(f)
        else:
            self.careers = []

        self.video_manager = VideoManager()
        self.sessions: Dict[str, GameSession] = {}
        self.max_guesses = 6

        self.team_leagues = {
            # Premier League
            "Chelsea": "Premier League",
            "Liverpool": "Premier League",
            "Tottenham": "Premier League",
            "Manchester City": "Premier League",
            "Manchester United": "Premier League",
            "Arsenal": "Premier League",
            "West Ham": "Premier League",
            "Leicester": "Premier League",
            "Everton": "Premier League",
            "Aston Villa": "Premier League",
            "Crystal Palace": "Premier League",
            "Newcastle": "Premier League",
            "Southampton": "Premier League",
            "Watford": "Premier League",
            "Brighton": "Premier League",
            "Fulham": "Premier League",
            "Brentford": "Premier League",
            "Wolves": "Premier League",
            "West Brom": "Premier League",
            "Norwich": "Premier League",
            # La Liga
            "Barcelona": "La Liga",
            "Real Madrid": "La Liga",
            "Atletico Madrid": "La Liga",
            "Real Sociedad": "La Liga",
            "Valencia": "La Liga",
            # Bundesliga
            "Bayern Munich": "Bundesliga",
            "Borussia Dortmund": "Bundesliga",
            "Bayer Leverkusen": "Bundesliga",
            "Eintracht Frankfurt": "Bundesliga",
            # Serie A
            "AC Milan": "Serie A",
            "Inter Milan": "Serie A",
            "Juventus": "Serie A",
            "Napoli": "Serie A",
            "AS Roma": "Serie A",
            # Ligue 1
            "PSG": "Ligue 1",
            "Lyon": "Ligue 1",
            "Marseille": "Ligue 1",
            "Nice": "Ligue 1",
            "Rennes": "Ligue 1",
            "Saint-Etienne": "Ligue 1",
            "Toulouse": "Ligue 1",
            "Nantes": "Ligue 1",
            # MLS
            "Inter Miami": "MLS",
            "LAFC": "MLS",
            "Toronto FC": "MLS",
            "New York City FC": "MLS",
            "New York Red Bulls": "MLS",
            "New England Revolution": "MLS",
            "Philadelphia Union": "MLS",
            "Atlanta United": "MLS",
            "Columbus Crew": "MLS",
            "D.C. United": "MLS",
            "Real Salt Lake": "MLS",
            # Saudi Pro League
            "Al-Hilal": "Saudi Pro League",
            "Al-Nassr": "Saudi Pro League",
            "Al-Ittihad": "Saudi Pro League",
            "Al-Ahli": "Saudi Pro League",
            "Al-Ettifaq": "Saudi Pro League",
            # South America
            "Boca Juniors": "Primera División",
            "São Paulo": "Brasileirão",
            "Millonarios": "Liga BetPlay",
            "Santos": "Brasileirão",
            "Flamengo": "Brasileirão",
            "Palmeiras": "Brasileirão",
            "Corinthians": "Brasileirão",
            "Fluminense": "Brasileirão",
            "Botafogo": "Brasileirão",
            # Other leagues
            "Kawasaki Frontale": "J1 League",
            "Vissel Kobe": "J1 League",
            "PSV Eindhoven": "Eredivisie",
            "Porto": "Primeira Liga",
            "Fenerbahçe": "Süper Lig",
            "Besiktas": "Süper Lig",
            "Adana Demirspor": "Süper Lig",
            "Plymouth Argyle": "Championship",
        }

        self.country_continents = {
            # Europe
            "England": "Europe",
            "Spain": "Europe",
            "France": "Europe",
            "Germany": "Europe",
            "Italy": "Europe",
            "Portugal": "Europe",
            "Netherlands": "Europe",
            "Belgium": "Europe",
            "Croatia": "Europe",
            "Czech Republic": "Europe",
            "Norway": "Europe",
            "Poland": "Europe",
            "Sweden": "Europe",
            "Wales": "Europe",
            "Georgia": "Europe",
            "Serbia": "Europe",
            "Scotland": "Europe",
            "Denmark": "Europe",
            "Switzerland": "Europe",
            "Austria": "Europe",
            "Ukraine": "Europe",
            # South America
            "Argentina": "South America",
            "Brazil": "South America",
            "Uruguay": "South America",
            "Colombia": "South America",
            "Chile": "South America",
            "Peru": "South America",
            "Ecuador": "South America",
            "Bolivia": "South America",
            "Paraguay": "South America",
            # North America
            "United States": "North America",
            "Mexico": "North America",
            "Canada": "North America",
            "Costa Rica": "North America",
            "Honduras": "North America",
            # Africa
            "Egypt": "Africa",
            "Ivory Coast": "Africa",
            "Nigeria": "Africa",
            "Algeria": "Africa",
            "Senegal": "Africa",
            "Morocco": "Africa",
            "Tunisia": "Africa",
            "Ghana": "Africa",
            "Cameroon": "Africa",
            # Asia
            "South Korea": "Asia",
            "Japan": "Asia",
            "China": "Asia",
            "Thailand": "Asia",
            "Vietnam": "Asia",
        }

    def _prune_expired_sessions(self) -> None:
        cutoff = time.time() - self.SESSION_TTL_SECONDS
        expired = [sid for sid, s in self.sessions.items() if s.created_at < cutoff]
        for sid in expired:
            del self.sessions[sid]

    def get_session(self, session_id: str) -> Optional[GameSession]:
        self._prune_expired_sessions()
        return self.sessions.get(session_id)

    def start_new_game(
        self,
        date_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Start an isolated game session for today (UTC) or a past archive date."""
        self._prune_expired_sessions()
        today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        target_date = (date_key or today_key).strip()

        if target_date > today_key:
            raise PermissionError("Future daily challenges are locked until midnight UTC.")

        goal = self.video_manager.get_daily_goal(target_date)
        mode = "daily" if target_date == today_key else "archive"

        target_player_name = goal["scorer"]
        target_player = self.get_player_by_name(target_player_name)
        if not target_player:
            raise ValueError(f"Player '{target_player_name}' not found in players database")

        session_id = uuid.uuid4().hex
        session = GameSession(
            session_id=session_id,
            mode=mode,
            date_key=target_date,
            goal=goal,
            target_player=target_player,
            max_guesses=self.max_guesses,
        )
        self.sessions[session_id] = session

        # Intentionally OMIT player_name / target_player so the answer is never leaked!
        return {
            "session_id": session_id,
            "mode": mode,
            "date_key": target_date,
            "today_key": today_key,
            "goal_id": str(goal["id"]),
            "max_guesses": session.max_guesses,
            "attributes": ["name", "team", "position", "nationality", "age", "height"],
        }

    def _pick_scheduled_from_pool(self, pool: List[Any], target_date: str, seed: int) -> Any:
        """Deterministically pick a unique item per day starting from 2026-12-08 with zero repeats across the full pool."""
        epoch = date(2026, 12, 8)
        try:
            y, m, d = map(int, target_date.split("-"))
            day_offset = (date(y, m, d) - epoch).days
        except ValueError:
            day_offset = 0
        indices = list(range(len(pool)))
        rng = random.Random(seed)
        rng.shuffle(indices)
        return pool[indices[day_offset % len(indices)]]

    def start_player_game(self, date_key: Optional[str] = None) -> Dict[str, Any]:
        """Start a LoLdle-style text-only Daily Player session (attributes only, no video)."""
        self._prune_expired_sessions()
        today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        target_date = (date_key or today_key).strip()
        if target_date > today_key:
            raise PermissionError("Future daily challenges are locked until midnight UTC.")

        pool_names = [c["name"] for c in self.careers] if self.careers else [p["name"] for p in self.players]
        target_name = self._pick_scheduled_from_pool(pool_names, target_date, seed=20261208)
        target_player = self.get_player_by_name(target_name)
        if not target_player:
            target_player = self.get_player_by_name(self.players[0]["name"])

        session_id = uuid.uuid4().hex
        session = GameSession(
            session_id=session_id,
            mode="player",
            date_key=target_date,
            goal=None,
            target_player=target_player,
            max_guesses=self.max_guesses,
        )
        self.sessions[session_id] = session
        return {
            "session_id": session_id,
            "mode": "player",
            "date_key": target_date,
            "today_key": today_key,
            "goal_id": f"player-{target_date}",
            "max_guesses": session.max_guesses,
            "attributes": ["name", "team", "position", "nationality", "age", "height"],
        }

    def start_career_game(self, date_key: Optional[str] = None) -> Dict[str, Any]:
        """Start a Career Path (Transfer Trail) session using chronological club history."""
        self._prune_expired_sessions()
        today_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        target_date = (date_key or today_key).strip()
        if target_date > today_key:
            raise PermissionError("Future daily challenges are locked until midnight UTC.")

        if not self.careers:
            raise ValueError("Career database (career_db.json) is not available.")

        career_entry = self._pick_scheduled_from_pool(self.careers, target_date, seed=20261299)
        target_player = self.get_player_by_name(career_entry["name"])
        if not target_player:
            raise ValueError(f"Career player '{career_entry['name']}' not found in players database")

        session_id = uuid.uuid4().hex
        session = GameSession(
            session_id=session_id,
            mode="career",
            date_key=target_date,
            goal=None,
            target_player=target_player,
            max_guesses=self.max_guesses,
            career_clubs=career_entry["clubs"],
        )
        self.sessions[session_id] = session
        return {
            "session_id": session_id,
            "mode": "career",
            "date_key": target_date,
            "today_key": today_key,
            "goal_id": f"career-{target_date}",
            "max_guesses": session.max_guesses,
            "clubs": career_entry["clubs"],
            "attributes": ["name", "team", "position", "nationality", "age", "height"],
        }

    def _compute_dynamic_age(self, player: Dict[str, Any]) -> int:
        """Compute current age from birth_date (YYYY-MM-DD) in UTC, falling back to stored age."""
        dob = player.get("birth_date")
        if dob and isinstance(dob, str) and len(dob) >= 10:
            try:
                y, m, d = map(int, dob[:10].split("-"))
                today = datetime.now(timezone.utc).date()
                return today.year - y - ((today.month, today.day) < (m, d))
            except ValueError:
                pass
        return int(player["age"])

    def get_player_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        for player in self.players:
            if player["name"].lower() == name.lower():
                resolved = dict(player)
                resolved["age"] = self._compute_dynamic_age(player)
                return resolved
        return None

    def compare_age(self, guess_age: int, target_age: int) -> ComparisonResult:
        if guess_age == target_age:
            return ComparisonResult("age", str(guess_age), "exact")
        diff = abs(guess_age - target_age)
        direction = "higher" if target_age > guess_age else "lower"
        if diff <= 3:
            return ComparisonResult("age", str(guess_age), "partial", f"Target is {direction}")
        return ComparisonResult("age", str(guess_age), "none", f"Target is {direction}")

    def compare_height(self, guess_height: str, target_height: str) -> ComparisonResult:
        guess_cm = int(str(guess_height).replace("cm", "").strip())
        target_cm = int(str(target_height).replace("cm", "").strip())
        if guess_cm == target_cm:
            return ComparisonResult("height", guess_height, "exact")
        direction = "taller" if target_cm > guess_cm else "shorter"
        if abs(guess_cm - target_cm) <= 5:
            return ComparisonResult("height", guess_height, "partial", f"Target is {direction}")
        return ComparisonResult("height", guess_height, "none", f"Target is {direction}")

    def compare_team(self, guess_team: str, target_team: str) -> ComparisonResult:
        if guess_team == target_team:
            return ComparisonResult("team", guess_team, "exact")
        guess_league = self.team_leagues.get(guess_team, "Unknown")
        target_league = self.team_leagues.get(target_team, "Unknown")
        if guess_league == target_league and guess_league != "Unknown":
            return ComparisonResult("team", guess_team, "partial", f"Same league ({target_league})")
        return ComparisonResult("team", guess_team, "none")

    def compare_nationality(self, guess_country: str, target_country: str) -> ComparisonResult:
        if guess_country == target_country:
            return ComparisonResult("nationality", guess_country, "exact")
        guess_continent = self.country_continents.get(guess_country, "Unknown")
        target_continent = self.country_continents.get(target_country, "Unknown")
        if guess_continent == target_continent and guess_continent != "Unknown":
            return ComparisonResult("nationality", guess_country, "partial", f"Same continent ({target_continent})")
        return ComparisonResult("nationality", guess_country, "none")

    def compare_position(self, guess_pos: str, target_pos: str) -> ComparisonResult:
        if guess_pos == target_pos:
            return ComparisonResult("position", guess_pos, "exact")
        attacking = {"Striker", "Winger"}
        defensive = {"Centre Back", "Wing Back", "Goalkeeper"}
        guess_type = "attacking" if guess_pos in attacking else ("defensive" if guess_pos in defensive else "midfield")
        target_type = "attacking" if target_pos in attacking else ("defensive" if target_pos in defensive else "midfield")
        if guess_type == target_type:
            return ComparisonResult("position", guess_pos, "partial", f"Same type ({target_type})")
        return ComparisonResult("position", guess_pos, "none")

    def make_guess(self, session_id: str, player_name: str) -> Dict[str, Any]:
        session = self.get_session(session_id)
        if not session:
            return {"error": "Session expired or not found. Please start a new game."}

        if session.game_over or len(session.guesses) >= session.max_guesses:
            return {"error": "Game is already over"}

        guessed_player = self.get_player_by_name(player_name)
        if not guessed_player:
            return {"error": f"Player '{player_name}' not found in database"}

        if any(g["player"]["name"] == guessed_player["name"] for g in session.guesses):
            return {"error": "Player already guessed"}

        target = session.target_player
        comparisons = [
            ComparisonResult(
                "name",
                guessed_player["name"],
                "exact" if guessed_player["name"] == target["name"] else "none",
            ),
            self.compare_team(guessed_player["team"], target["team"]),
            self.compare_position(guessed_player["position"], target["position"]),
            self.compare_nationality(guessed_player["nationality"], target["nationality"]),
            self.compare_age(guessed_player["age"], target["age"]),
            self.compare_height(guessed_player["height"], target["height"]),
        ]

        # NEVER include target_value in guess comparisons!
        guess_result = {
            "player": guessed_player,
            "comparisons": [
                {
                    "attribute": c.attribute,
                    "guess_value": c.guess_value,
                    "status": c.status,
                    "hint": c.hint,
                }
                for c in comparisons
            ],
            "guess_number": len(session.guesses) + 1,
        }
        session.guesses.append(guess_result)

        session.is_winner = guessed_player["name"] == target["name"]
        session.game_over = session.is_winner or len(session.guesses) >= session.max_guesses

        result: Dict[str, Any] = {
            "session_id": session_id,
            "guess_result": guess_result,
            "is_winner": session.is_winner,
            "game_over": session.game_over,
            "guesses_remaining": session.max_guesses - len(session.guesses),
            "total_guesses": len(session.guesses),
        }

        if session.game_over:
            result["target_player"] = target
            if session.goal is not None:
                result["reveal_video_url"] = f"/media/reveal/{session_id}"

        return result

    def give_up(self, session_id: str) -> Dict[str, Any]:
        session = self.get_session(session_id)
        if not session:
            return {"error": "Session expired or not found"}

        session.game_over = True
        session.is_winner = False
        res: Dict[str, Any] = {
            "session_id": session_id,
            "game_over": True,
            "is_winner": False,
            "total_guesses": len(session.guesses),
            "target_player": session.target_player,
        }
        if session.goal is not None:
            res["reveal_video_url"] = f"/media/reveal/{session_id}"
        return res

    def get_game_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        session = self.get_session(session_id)
        if not session:
            return None
        return {
            "session_id": session.session_id,
            "mode": session.mode,
            "has_active_game": True,
            "guesses": session.guesses,
            "guesses_remaining": session.max_guesses - len(session.guesses),
            "is_winner": session.is_winner,
            "game_over": session.game_over,
            "target_player": session.target_player if session.game_over else None,
        }

    def get_available_players(self) -> List[str]:
        return sorted({player["name"] for player in self.players})
