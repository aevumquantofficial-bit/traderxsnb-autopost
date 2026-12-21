import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONTENT_DIR = ROOT / "content"
STATE_FILE = ROOT / "state.json"

GRAPH_API_VERSION = "v22.0"
GRAPH_BASE = f"https://graph.instagram.com/{GRAPH_API_VERSION}"


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"posted": [], "last_posted_date": None}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def make_youtube_public(day_num: int) -> None:
    client_id = os.getenv("YT_CLIENT_ID", "").strip()
    client_secret = os.getenv("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YT_REFRESH_TOKEN", "").strip()
    yt_file = ROOT / "yt_videos.json"

    if not (client_id and client_secret and refresh_token and yt_file.exists()):
        print("YouTube credentials or yt_videos.json missing; skipping YouTube publish.")
        return

    videos = json.loads(yt_file.read_text(encoding="utf-8"))
    target = next((v for v in videos if v.get("day") == day_num), None)
    if not target:
        print(f"No YouTube video entry found for Day {day_num}.")
        return
    if target.get("status") == "public":
        print(f"YouTube Day {day_num} is already public.")
        return

    tok_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    tok_resp.raise_for_status()
    access_token = tok_resp.json()["access_token"]

    vid = target["video_id"]
    upd_resp = requests.put(
        "https://www.googleapis.com/youtube/v3/videos?part=status",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"id": vid, "status": {"privacyStatus": "public"}},
        timeout=30,
    )
    upd_resp.raise_for_status()
    target["status"] = "public"
    yt_file.write_text(json.dumps(videos, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"SUCCESS! YouTube Day {day_num} ({vid}) is now PUBLIC.")


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def find_next_day(posted_days: set[int]):
    mp4_files = []
    for p in CONTENT_DIR.glob("day*_*.mp4"):
        m = re.match(r"day(\d+)_", p.name)
        if m:
            mp4_files.append((int(m.group(1)), p))
    mp4_files.sort(key=lambda x: x[0])

    for day_num, video_path in mp4_files:
        if day_num not in posted_days:
            caption_path = CONTENT_DIR / f"day{day_num}_caption.txt"
            thumb_path = CONTENT_DIR / f"day{day_num}_thumbnail_traderxsnb.jpg"
            return day_num, video_path, caption_path, thumb_path
    return None


def wait_for_container(container_id: str, token: str, timeout_sec: int = 300) -> None:
    start = time.time()
    while time.time() - start < timeout_sec:
        r = requests.get(
            f"{GRAPH_BASE}/{container_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        status = data.get("status_code")
        print(f"Container {container_id} status: {status}")
        if status == "FINISHED":
            return
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Container failed: {data}")
        time.sleep(10)
    raise TimeoutError(f"Timed out waiting for container {container_id}")


def main() -> int:
    dry_run = os.getenv("DRY_RUN", "false").lower() == "true"
    jitter_max_minutes = int(os.getenv("JITTER_MAX_MINUTES", "0"))
    raw_base_url = os.getenv("VIDEO_BASE_URL", "").rstrip("/")
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    ig_user_id = os.getenv("IG_USER_ID", "").strip()

    state = load_state()
    posted_days = {entry["day"] for entry in state.get("posted", [])}
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Safety check 1: Never post more than 1 video per UTC day
    if not dry_run and state.get("last_posted_date") == today_utc:
        print(f"Safety stop: Already posted today ({today_utc}). Exiting.")
        return 0

    # Window check: pick 1 random hour per day between WINDOW_START_HOUR_IST and WINDOW_END_HOUR_IST
    start_hr = int(os.getenv("WINDOW_START_HOUR_IST", "0"))
    end_hr = int(os.getenv("WINDOW_END_HOUR_IST", "0"))
    if not dry_run and start_hr and end_hr and end_hr >= start_hr:
        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        today_ist = now_ist.strftime("%Y-%m-%d")
        span = (end_hr - start_hr) + 1
        digest = int(hashlib.sha256(today_ist.encode("utf-8")).hexdigest(), 16)
        target_hr = start_hr + (digest % span)
        print(f"Today ({today_ist}) target hour IST: {target_hr}:00 (current IST: {now_ist.strftime('%H:%M')})")
        if now_ist.hour < target_hr:
            print("Not today's chosen posting hour yet. Skipping safely.")
            return 0

    next_item = find_next_day(posted_days)
    if not next_item:
        print("All videos have been posted. Nothing left to do.")
        return 0

    day_num, video_path, caption_path, _thumb_path = next_item
    caption = caption_path.read_text(encoding="utf-8").strip() if caption_path.exists() else ""
    print(f"Selected: Day {day_num} -> {video_path.name} (caption length: {len(caption)})")

    if jitter_max_minutes > 0 and not dry_run:
        delay_sec = random.randint(0, jitter_max_minutes * 60)
        print(f"Applying random timing jitter: sleeping {delay_sec // 60}m {delay_sec % 60}s...")
        time.sleep(delay_sec)

    if dry_run:
        print("DRY RUN enabled — skipping Instagram upload.")
        print(f"Would post video: {video_path.name}")
        print(f"Would use caption preview:\n{caption[:200]}")
        return 0

    if not token or not ig_user_id or not raw_base_url:
        raise ValueError("Missing IG_ACCESS_TOKEN, IG_USER_ID, or VIDEO_BASE_URL environment variable.")

    video_url = f"{raw_base_url}/{video_path.name}"
    cover_url = f"{raw_base_url}/{_thumb_path.name}" if _thumb_path.exists() else None
    print(f"Creating Reel container for {video_url}...")

    media_payload = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "access_token": token,
    }
    if cover_url:
        media_payload["cover_url"] = cover_url
        print(f"Using thumbnail cover_url: {cover_url}")

    create_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        data=media_payload,
        timeout=60,
    )
    create_resp.raise_for_status()
    container_id = create_resp.json()["id"]
    print(f"Created container: {container_id}")

    wait_for_container(container_id, token)

    print("Publishing Reel...")
    publish_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        data={
            "creation_id": container_id,
            "access_token": token,
        },
        timeout=60,
    )
    publish_resp.raise_for_status()
    media_id = publish_resp.json()["id"]
    print(f"SUCCESS! Published Day {day_num} as media ID: {media_id}")

    state.setdefault("posted", []).append(
        {
            "day": day_num,
            "file": video_path.name,
            "media_id": media_id,
            "posted_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )
    state["last_posted_date"] = today_utc
    save_state(state)

    make_youtube_public(day_num)
    return 0


if __name__ == "__main__":
    sys.exit(main())
