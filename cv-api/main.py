"""
Goaldle Web API (Lightweight — decoupled from PyTorch/YOLO)

All video blurring now runs offline via `cv-pipeline/ingest_goal.py`, so the
web server stays fast, uses minimal RAM, and never exposes raw player filenames
or answers before a session ends.
"""

import os
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from game_logic import GoaldleGame
from simple_stats import SimpleStatsManager

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="Goaldle API", version="2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)

db_path = os.path.join(BASE_DIR, "data", "players_db.json")
game = GoaldleGame(db_path)
stats = SimpleStatsManager()


class StartGameRequest(BaseModel):
    date_key: Optional[str] = None  # YYYY-MM-DD (UTC), defaults to today


class GuessRequest(BaseModel):
    session_id: str
    player_name: str


class SessionRequest(BaseModel):
    session_id: str


class GameResult(BaseModel):
    player_name: str
    is_winner: bool
    total_guesses: int
    time_taken: Optional[int] = None


def _read_html(filename: str) -> str:
    with open(os.path.join(BASE_DIR, filename), "r", encoding="utf-8") as f:
        return f.read()


NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/", response_class=HTMLResponse)
async def root():
    return Response(content=_read_html("goaldle-game.html"), media_type="text/html", headers=NO_CACHE_HEADERS)


@app.get("/game", response_class=HTMLResponse)
async def serve_game():
    return Response(content=_read_html("goaldle-game.html"), media_type="text/html", headers=NO_CACHE_HEADERS)


@app.get("/faq", response_class=HTMLResponse)
async def serve_faq():
    return Response(content=_read_html("faq.html"), media_type="text/html", headers=NO_CACHE_HEADERS)


@app.get("/contact", response_class=HTMLResponse)
async def serve_contact():
    return Response(content=_read_html("contact.html"), media_type="text/html", headers=NO_CACHE_HEADERS)


@app.api_route("/favicon.png", methods=["GET", "HEAD"])
async def serve_favicon():
    return FileResponse(
        os.path.join(BASE_DIR, "favicon.png"),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.api_route("/favicon.ico", methods=["GET", "HEAD"])
async def serve_favicon_ico():
    return FileResponse(
        os.path.join(BASE_DIR, "favicon.ico"),
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/sitemap.xml")
async def serve_sitemap():
    return FileResponse(os.path.join(BASE_DIR, "sitemap.xml"), media_type="application/xml")


@app.get("/robots.txt")
async def serve_robots():
    return FileResponse(os.path.join(BASE_DIR, "robots.txt"), media_type="text/plain")


@app.get("/googleb088480d1e6dc59e.html")
async def serve_google_verification():
    return FileResponse(os.path.join(BASE_DIR, "googleb088480d1e6dc59e.html"), media_type="text/html")


@app.get("/health")
async def health():
    return {"status": "ok", "goals_loaded": len(game.video_manager.goals_db), "players_loaded": len(game.players)}


# === OPAQUE MEDIA ENDPOINTS (no player names in URLs) ===

@app.get("/media/play/{session_id}")
async def stream_blurred_video(session_id: str):
    """Stream or redirect to the blurred gameplay video via an opaque session token."""
    session = game.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    remote_url = game.video_manager.resolve_remote_blurred_url(session.goal)
    if remote_url:
        return RedirectResponse(url=remote_url, status_code=307)

    blurred_path = game.video_manager.resolve_blurred_file(session.goal)
    if not blurred_path:
        raise HTTPException(status_code=404, detail="Blurred video file not found")

    return FileResponse(
        blurred_path,
        media_type="video/mp4",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/media/reveal/{session_id}")
async def stream_reveal_video(session_id: str):
    """Stream or redirect to the unblurred reveal video ONLY after the session has ended."""
    session = game.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if not session.game_over:
        raise HTTPException(status_code=403, detail="Finish the game or give up before viewing the reveal")

    remote_url = game.video_manager.resolve_remote_original_url(session.goal)
    if remote_url:
        return RedirectResponse(url=remote_url, status_code=307)

    original_path = game.video_manager.resolve_original_file(session.goal)
    if not original_path:
        raise HTTPException(status_code=404, detail="Original video file not found")

    return FileResponse(
        original_path,
        media_type="video/mp4",
        headers={"Cache-Control": "private, max-age=3600"},
    )


# === GAME ENDPOINTS ===

@app.get("/game/players")
async def get_players():
    return JSONResponse(content={"players": game.get_available_players()})


@app.get("/game/dates")
async def get_available_dates():
    """Return all playable daily/archive dates up to today (UTC)."""
    dates = game.video_manager.get_available_dates()
    return JSONResponse(content={"dates": dates})


@app.post("/game/start-with-video")
async def start_game_with_video(payload: Optional[StartGameRequest] = None):
    """Start an isolated game session for today or a past archive date."""
    req = payload or StartGameRequest()
    try:
        game_state = game.start_new_game(date_key=req.date_key)
        session_id = game_state["session_id"]
        return JSONResponse(
            content={
                "success": True,
                "game_state": game_state,
                "video_data": {
                    "video_url": f"/media/play/{session_id}",
                    "video_type": "url",
                },
            }
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/game/start-player")
async def start_player_mode(payload: Optional[StartGameRequest] = None):
    """Start a daily text-only Player guessing session (LoLdle Classic style)."""
    req = payload or StartGameRequest()
    try:
        game_state = game.start_player_game(date_key=req.date_key)
        return JSONResponse(content={"success": True, "game_state": game_state})
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/game/start-career")
async def start_career_mode(payload: Optional[StartGameRequest] = None):
    """Start a daily Career Path (Transfer Trail) session."""
    req = payload or StartGameRequest()
    try:
        game_state = game.start_career_game(date_key=req.date_key)
        return JSONResponse(content={"success": True, "game_state": game_state})
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/game/guess")
async def make_guess(request: GuessRequest):
    result = game.make_guess(request.session_id, request.player_name)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return JSONResponse(content=result)


@app.post("/game/give-up")
async def give_up(request: SessionRequest):
    result = game.give_up(request.session_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return JSONResponse(content={"success": True, **result})


@app.get("/game/state/{session_id}")
async def get_game_state(session_id: str):
    state = game.get_game_state(session_id)
    if not state:
        raise HTTPException(status_code=404, detail="Session not found")
    return JSONResponse(content=state)


# === STATS ENDPOINTS ===

@app.get("/stats")
async def get_stats():
    return JSONResponse(content=stats.get_stats_summary())


@app.get("/stats/detailed")
async def get_detailed_stats():
    return JSONResponse(content=stats.get_detailed_stats())


@app.post("/stats/record-game")
async def record_game(game_result: GameResult):
    stats.record_game(
        player_name=game_result.player_name,
        is_winner=game_result.is_winner,
        total_guesses=game_result.total_guesses,
        time_taken=game_result.time_taken,
    )
    return JSONResponse(content={"success": True, "message": "Game recorded"})


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8001))
    uvicorn.run(app, host="0.0.0.0", port=port)
