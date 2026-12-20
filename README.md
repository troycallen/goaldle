# Goaldle v2

Daily soccer goal guessing game with offline computer-vision player anonymization.

## What Changed in v2

- **Upgraded CV Blurring (`cv-pipeline/blur_video.py`)**:
  - Uses `yolo11x-seg.pt` at high resolution (`imgsz=1280`, `conf=0.18`) to catch distant players and diving goalkeepers.
  - Temporal track persistence & mask propagation eliminates frame-to-frame blinking.
  - Desaturated frosted silhouette / pixelate / blur modes prevent kit colors from bleeding through.
  - Automatic static HUD / scoreboard / broadcast-logo masking.
  - `ffmpeg` H.264 re-encoding (`-crf 24 -movflags +faststart -an`) shrinks blurred clips ~10-15x and strips spoiler commentary.
- **One-Command Goal Ingestion (`cv-pipeline/ingest_goal.py`)**:
  - Accepts a local `.mp4` or a video URL (`--url`, `--start`, `--end` via `yt-dlp`), assigns opaque UUID filenames, compresses both blurred and reveal clips, and updates `cv-api/data/goals_db.json`.
- **Lightweight Web API (`cv-api/main.py`)**:
  - Decoupled from PyTorch/YOLO/OpenCV (`requirements-railway.txt` is now just FastAPI + Uvicorn + Pydantic).
  - Per-session isolated game state with deterministic **Daily Challenge** (UTC) and **Practice Mode**.
  - Opaque streaming endpoints (`/media/play/{session_id}` and `/media/reveal/{session_id}`) with zero answer leaks in URLs or JSON responses.

## Usage

### 1. Run the Web App Locally

```bash
pip install -r requirements-railway.txt
cd cv-api
python main.py
# Open http://localhost:8001
```

### 2. Ingest & Blur New Goals (Offline)

Install `ffmpeg` and the CV dependencies once (works best on a GPU machine or Google Colab):

```bash
pip install -r cv-pipeline/requirements-cv.txt
```

Ingest a single goal from a local clip or URL:

```bash
# From a local file
python cv-pipeline/ingest_goal.py --input path/to/goal.mp4 --scorer "Cristiano Ronaldo"

# Directly from a YouTube URL with timestamps
python cv-pipeline/ingest_goal.py --url "https://youtu.be/..." --start 0:12 --end 0:19 --scorer "Cristiano Ronaldo"

# Re-process all existing goals in goals_db.json with v2 blur + UUID filenames
python cv-pipeline/ingest_goal.py --batch-reprocess
```
