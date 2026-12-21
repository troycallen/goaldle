"""
Goaldle Automated Goal Ingestion, Batch Queue & QA Approval CLI

Zero-manual-download workflow:
  1. Auto-discover top goals from r/soccer into goal_queue.csv:
       python cv-pipeline/discover_goals.py --timeframe week
  2. Batch download, blur, generate QA contact sheets & upload to R2 as drafts:
       python cv-pipeline/ingest_goal.py --batch-queue --upload-r2
  3. Glance at the Original-vs-Blurred PNGs in cv-pipeline/qa_previews/ and approve:
       python cv-pipeline/ingest_goal.py --list-drafts
       python cv-pipeline/ingest_goal.py --approve 14 15 16

Also supports single-clip ingestion (--input / --url) and --batch-reprocess.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from blur_video import GoaldleBlurPipeline, reencode_for_web


REPO_ROOT = Path(__file__).resolve().parent.parent
CV_API_DIR = REPO_ROOT / "cv-api"
GOALS_DB_PATH = CV_API_DIR / "data" / "goals_db.json"
PLAYERS_DB_PATH = CV_API_DIR / "data" / "players_db.json"
ORIGINALS_DIR = CV_API_DIR / "goals" / "originals"
BLURRED_DIR = CV_API_DIR / "goals" / "blurred"
QA_DIR = Path(__file__).resolve().parent / "qa_previews"
DEFAULT_QUEUE_PATH = Path(__file__).resolve().parent / "goal_queue.csv"
ENV_FILE_PATH = Path(__file__).resolve().parent / ".env"


def load_dotenv_file(path: Path = ENV_FILE_PATH) -> None:
    """Load key=value pairs from cv-pipeline/.env into os.environ (without overwriting existing vars)."""
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def load_json(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def next_available_date(goals: list) -> str:
    """Find the next unscheduled UTC date starting from tomorrow."""
    used = {g.get("scheduled_date") for g in goals if g.get("scheduled_date")}
    day = datetime.now(timezone.utc).date() + timedelta(days=1)
    while day.strftime("%Y-%m-%d") in used:
        day += timedelta(days=1)
    return day.strftime("%Y-%m-%d")


def next_goal_id(goals: list) -> str:
    return str(max([int(g["id"]) for g in goals if str(g.get("id", "")).isdigit()] + [0]) + 1)


def download_clip(url: str, start: Optional[str], end: Optional[str], out_path: Path) -> None:
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        raise RuntimeError("yt-dlp is required for --url / --batch-queue downloads. Install with: pip install yt-dlp")

    cmd = [
        yt_dlp,
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
    ]
    if start or end:
        section = f"*{start or '0:00'}-{end or 'inf'}"
        cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]
    cmd.append(url)
    subprocess.run(cmd, check=True)


def trim_local_clip(src: Path, start: Optional[str], end: Optional[str], out_path: Path) -> None:
    if not start and not end:
        shutil.copy2(src, out_path)
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to trim clips with --start/--end.")
    cmd = [ffmpeg, "-y"]
    if start:
        cmd += ["-ss", start]
    cmd += ["-i", str(src)]
    if end:
        cmd += ["-to", end]
    cmd += ["-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", str(out_path)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def verify_player_exists(scorer: str) -> bool:
    players = load_json(PLAYERS_DB_PATH)
    return any(p["name"].lower() == scorer.lower() for p in players)


def upload_to_r2(local_path: Path, object_key: str) -> bool:
    """Upload a processed video to Cloudflare R2 if R2 env vars are configured."""
    bucket = os.environ.get("R2_BUCKET")
    endpoint = os.environ.get("R2_ENDPOINT_URL")
    access_key = os.environ.get("R2_ACCESS_KEY_ID")
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")

    if not all([bucket, endpoint, access_key, secret_key]):
        return False

    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )
    client.upload_file(
        str(local_path),
        bucket,
        object_key,
        ExtraArgs={
            "ContentType": "video/mp4",
            "CacheControl": "public, max-age=31536000, immutable",
        },
    )
    print(f"  Uploaded to R2: s3://{bucket}/{object_key}")
    return True


def ingest_single(
    source_video: Path,
    scorer: str,
    pipeline: GoaldleBlurPipeline,
    keep_audio: bool = False,
    upload_r2: bool = False,
    cleanup_local: bool = False,
    status: str = "draft",
    scheduled_date: Optional[str] = None,
    source_url: Optional[str] = None,
) -> dict:
    ORIGINALS_DIR.mkdir(parents=True, exist_ok=True)
    BLURRED_DIR.mkdir(parents=True, exist_ok=True)
    QA_DIR.mkdir(parents=True, exist_ok=True)

    clip_uuid = uuid.uuid4().hex[:12]
    original_out = ORIGINALS_DIR / f"{clip_uuid}.mp4"
    blurred_out = BLURRED_DIR / f"{clip_uuid}.mp4"
    qa_sheet_out = QA_DIR / f"{clip_uuid}_qa.png"
    original_key = f"originals/{clip_uuid}.mp4"
    blurred_key = f"blurred/{clip_uuid}.mp4"

    print(f"\nIngesting goal for '{scorer}' -> UUID {clip_uuid}")
    reencode_for_web(
        input_path=str(source_video),
        output_path=str(original_out),
        audio_source=str(source_video),
        crf=24,
        max_height=720,
    )
    info = pipeline.process_file(
        input_path=str(original_out),
        output_path=str(blurred_out),
        max_height=720,
        strip_audio=not keep_audio,
        qa_sheet_path=str(qa_sheet_out),
    )
    print(
        f"  Blurred clip ready: {blurred_out.name} "
        f"({info['output_size_mb']} MB, {info['duration_sec']}s, hud_masked={info['hud_masked']})"
    )
    if info.get("qa_sheet"):
        print(f"  QA contact sheet:   {qa_sheet_out}")
    for w in info.get("warnings", []):
        print(f"  [QA WARN] {w}")

    r2_configured = bool(os.environ.get("R2_BUCKET"))
    if upload_r2 or r2_configured:
        ok_orig = upload_to_r2(original_out, original_key)
        ok_blur = upload_to_r2(blurred_out, blurred_key)
        if upload_r2 and not (ok_orig and ok_blur):
            raise RuntimeError(
                "R2 upload requested but R2_BUCKET, R2_ENDPOINT_URL, R2_ACCESS_KEY_ID, or R2_SECRET_ACCESS_KEY is missing."
            )
        if cleanup_local and ok_orig and ok_blur:
            original_out.unlink(missing_ok=True)
            blurred_out.unlink(missing_ok=True)
            print("  Cleaned up local .mp4 files (stored on R2 only)")

    entry = {
        "uuid": clip_uuid,
        "original_video": f"cv-api/goals/{original_key}",
        "blurred_video": f"cv-api/goals/{blurred_key}",
        "original_key": original_key,
        "blurred_key": blurred_key,
        "scorer": scorer,
        "status": status,
        "scheduled_date": scheduled_date or "",
        "qa_sheet": str(qa_sheet_out.relative_to(REPO_ROOT)).replace("\\", "/"),
        "qa_warnings": info.get("warnings", []),
        "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    if source_url:
        entry["source_url"] = source_url
    return entry


def process_batch_queue(
    queue_path: Path,
    pipeline: GoaldleBlurPipeline,
    keep_audio: bool = False,
    upload_r2: bool = False,
    cleanup_local: bool = False,
) -> None:
    if not queue_path.exists():
        raise FileNotFoundError(f"Queue CSV not found: {queue_path}. Run discover_goals.py first.")

    goals = load_json(GOALS_DB_PATH)
    existing_urls = {g.get("source_url") for g in goals if g.get("source_url")}
    remaining_rows = []
    added_count = 0

    with open(queue_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or ["url", "start", "end", "scorer", "scheduled_date"]
        rows = list(reader)

    for row in rows:
        url = (row.get("url") or "").strip()
        scorer = (row.get("scorer") or "").strip()
        if not url or not scorer or url in existing_urls:
            continue

        if not verify_player_exists(scorer):
            print(f"[skip] Scorer '{scorer}' not in players_db.json")
            remaining_rows.append(row)
            continue

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                clip_path = Path(tmpdir) / "clip.mp4"
                download_clip(url, (row.get("start") or "").strip() or None, (row.get("end") or "").strip() or None, clip_path)
                sched = (row.get("scheduled_date") or "").strip() or next_available_date(goals)
                entry = ingest_single(
                    clip_path,
                    scorer,
                    pipeline,
                    keep_audio=keep_audio,
                    upload_r2=upload_r2,
                    cleanup_local=cleanup_local,
                    status="draft",
                    scheduled_date=sched,
                    source_url=url,
                )
            entry["id"] = next_goal_id(goals)
            goals.append(entry)
            existing_urls.add(url)
            added_count += 1
            save_json(GOALS_DB_PATH, goals)
        except Exception as exc:
            print(f"[error] Failed to ingest {scorer} ({url}): {exc}")
            remaining_rows.append(row)

    # Rewrite queue with only failed/unprocessed rows
    with open(queue_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(remaining_rows)

    print(f"\nBatch queue complete: ingested {added_count} draft goals. Review QA sheets in {QA_DIR}, then run --approve.")


def batch_reprocess(pipeline: GoaldleBlurPipeline, keep_audio: bool = False, upload_r2: bool = False) -> None:
    goals = load_json(GOALS_DB_PATH)
    updated = []

    for goal in goals:
        rel = goal["original_video"].replace("cv-api/", "")
        src = CV_API_DIR / rel
        if not src.exists():
            print(f"[skip] Original video missing for {goal['scorer']}: {src}")
            updated.append(goal)
            continue

        entry = ingest_single(
            src,
            goal["scorer"],
            pipeline,
            keep_audio=keep_audio,
            upload_r2=upload_r2,
            status=goal.get("status", "approved"),
            scheduled_date=goal.get("scheduled_date") or None,
        )
        entry["id"] = goal["id"]
        updated.append(entry)

    save_json(GOALS_DB_PATH, updated)
    print(f"\nBatch reprocess complete! Updated {len(updated)} goals in {GOALS_DB_PATH}")


def list_drafts() -> None:
    goals = load_json(GOALS_DB_PATH)
    drafts = [g for g in goals if g.get("status") == "draft"]
    if not drafts:
        print("No draft goals waiting for review.")
        return
    print(f"Draft goals pending QA ({len(drafts)}):")
    for g in drafts:
        warns = f" | WARNINGS: {', '.join(g.get('qa_warnings', []))}" if g.get("qa_warnings") else ""
        print(f"  ID {g['id']:>3} | {g.get('scheduled_date', 'unscheduled')} | {g['scorer']} | QA: {g.get('qa_sheet', '-')}{warns}")


def sync_existing_to_r2() -> None:
    """Upload all existing local original + blurred clips in goals_db.json to Cloudflare R2."""
    goals = load_json(GOALS_DB_PATH)
    uploaded = 0
    for g in goals:
        orig_rel = g["original_video"].replace("cv-api/", "")
        blur_rel = g["blurred_video"].replace("cv-api/", "")
        orig_path = CV_API_DIR / orig_rel
        blur_path = CV_API_DIR / blur_rel

        orig_key = g.get("original_key") or orig_rel.replace("goals/", "", 1)
        blur_key = g.get("blurred_key") or blur_rel.replace("goals/", "", 1)

        if orig_path.exists():
            if not upload_to_r2(orig_path, orig_key):
                raise RuntimeError("Missing R2 env vars. Fill in cv-pipeline/.env first.")
            g["original_key"] = orig_key
            uploaded += 1
        if blur_path.exists():
            if not upload_to_r2(blur_path, blur_key):
                raise RuntimeError("Missing R2 env vars. Fill in cv-pipeline/.env first.")
            g["blurred_key"] = blur_key
            uploaded += 1

    save_json(GOALS_DB_PATH, goals)
    print(f"\nR2 sync complete: uploaded {uploaded} files and updated keys in {GOALS_DB_PATH}")


def approve_goals(goal_ids: List[str], approve_all: bool = False) -> None:
    goals = load_json(GOALS_DB_PATH)
    target_set = set(goal_ids)
    approved = 0
    for g in goals:
        if g.get("status") == "draft" and (approve_all or str(g.get("id")) in target_set):
            g["status"] = "approved"
            if not g.get("scheduled_date"):
                g["scheduled_date"] = next_available_date(goals)
            approved += 1
            print(f"  Approved Goal #{g['id']} ({g['scorer']}) -> scheduled for {g['scheduled_date']}")
    save_json(GOALS_DB_PATH, goals)
    print(f"Approved {approved} goal(s). Commit & push goals_db.json to publish!")


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest, QA, and approve goals for Goaldle")
    parser.add_argument("--input", help="Local video file path")
    parser.add_argument("--url", help="Video URL (YouTube, r/soccer hosts, etc.) to download via yt-dlp")
    parser.add_argument("--start", help="Optional clip start timestamp (e.g. 0:12)")
    parser.add_argument("--end", help="Optional clip end timestamp (e.g. 0:19)")
    parser.add_argument("--scorer", help="Exact goal scorer name (must match players_db.json)")
    parser.add_argument("--scheduled-date", help="Optional YYYY-MM-DD schedule date")
    parser.add_argument("--batch-queue", action="store_true", help="Process all URLs in cv-pipeline/goal_queue.csv")
    parser.add_argument("--queue", default=str(DEFAULT_QUEUE_PATH), help="Path to queue CSV file")
    parser.add_argument("--batch-reprocess", action="store_true", help="Re-blur all existing goals in goals_db.json")
    parser.add_argument("--list-drafts", action="store_true", help="List draft goals pending QA approval")
    parser.add_argument("--approve", nargs="+", metavar="ID", help="Approve draft goal ID(s) for live play")
    parser.add_argument("--approve-all-drafts", action="store_true", help="Approve all current draft goals")
    parser.add_argument("--model", default="yolo11x-seg.pt", help="YOLO segmentation model")
    parser.add_argument("--sam3", action="store_true", help="Use Meta SAM 3 VideoSemanticPredictor")
    parser.add_argument(
        "--style",
        choices=["frosted_glass", "frosted_white", "shaded_silhouette", "fine_mosaic", "silhouette", "pixelate", "blur"],
        default="frosted_glass",
    )
    parser.add_argument("--keep-audio", action="store_true", help="Keep audio in blurred clip")
    parser.add_argument("--no-hud-mask", action="store_true", help="Disable automatic scoreboard masking")
    parser.add_argument("--upload-r2", action="store_true", help="Require uploading clips to Cloudflare R2")
    parser.add_argument("--cleanup-local", action="store_true", help="Delete local .mp4 files after successful R2 upload")
    parser.add_argument("--sync-r2", action="store_true", help="Upload all existing local clips in goals_db.json to R2")
    args = parser.parse_args()

    load_dotenv_file()

    if args.sync_r2:
        sync_existing_to_r2()
        return
    if args.list_drafts:
        list_drafts()
        return
    if args.approve or args.approve_all_drafts:
        approve_goals(args.approve or [], approve_all=args.approve_all_drafts)
        return

    pipeline = GoaldleBlurPipeline(
        model_name=args.model,
        use_sam3=args.sam3,
        style=args.style,
        mask_hud=not args.no_hud_mask,
    )

    if args.batch_queue:
        process_batch_queue(
            Path(args.queue),
            pipeline,
            keep_audio=args.keep_audio,
            upload_r2=args.upload_r2,
            cleanup_local=args.cleanup_local,
        )
        return

    if args.batch_reprocess:
        batch_reprocess(pipeline, keep_audio=args.keep_audio, upload_r2=args.upload_r2)
        return

    if not args.scorer or (not args.input and not args.url):
        parser.error("Provide --scorer and --input/--url, or use --batch-queue / --batch-reprocess / --list-drafts / --approve.")

    if not verify_player_exists(args.scorer):
        print(f"[warn] '{args.scorer}' was not found in {PLAYERS_DB_PATH}. Add them so users can guess them!")

    goals = load_json(GOALS_DB_PATH)
    with tempfile.TemporaryDirectory() as tmpdir:
        clip_path = Path(tmpdir) / "clip.mp4"
        if args.url:
            download_clip(args.url, args.start, args.end, clip_path)
        else:
            trim_local_clip(Path(args.input), args.start, args.end, clip_path)

        entry = ingest_single(
            clip_path,
            args.scorer,
            pipeline,
            keep_audio=args.keep_audio,
            upload_r2=args.upload_r2,
            status="draft",
            scheduled_date=args.scheduled_date or next_available_date(goals),
            source_url=args.url,
        )

    entry["id"] = next_goal_id(goals)
    goals.append(entry)
    save_json(GOALS_DB_PATH, goals)
    print(f"\nAdded Goal #{entry['id']} ({args.scorer}) as DRAFT. Inspect {entry['qa_sheet']} and run --approve {entry['id']}.")


if __name__ == "__main__":
    main()
