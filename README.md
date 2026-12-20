# GOALDLE

**Play now at [goaldle.com](https://goaldle.com)**

A daily soccer goal guessing game. Watch famous goals with players masked out using computer vision and guess who scored.

## How to Play

1. 🎥 Watch the blurred goal video
2. 🔍 Use context clues
3. ⌨️ Type a player name and submit your guess
4. 📊 Get feedback and try again (max 6 attempts)

## Technology Stack

- **Backend**: Python, FastAPI, Uvicorn
- **Frontend**: HTML/CSS/JavaScript
- **Computer Vision**: YOLO11, SAM 2.1, OpenCV, FFmpeg

## Local Development

```bash
pip install -r requirements-railway.txt
cd cv-api
python main.py
```

Then open `http://localhost:8001` in your browser.

## Adding New Goals

```bash
pip install -r cv-pipeline/requirements-cv.txt

# Process a single clip (local file or URL)
python cv-pipeline/ingest_goal.py --input path/to/goal.mp4 --scorer "Player Name"

# Or auto-discover recent goals and batch process
python cv-pipeline/discover_goals.py --timeframe week
python cv-pipeline/ingest_goal.py --batch-queue
```
