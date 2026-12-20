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
FB_GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v26.0").strip() or "v26.0"
FB_GRAPH_BASE = f"https://graph.facebook.com/{FB_GRAPH_VERSION}"


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"posted": [], "last_posted_date": None}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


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


def facebook_config() -> tuple[str, str, int]:
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    page_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    try:
        start_day = int(os.getenv("FB_START_DAY", "11"))
    except ValueError:
        start_day = 11
    return page_id, page_token, start_day


def post_to_facebook(day_num: int, video_path: Path, caption: str, state: dict) -> bool:
    """Publish one Reel to the Facebook Page. Returns True if published now.

    Day 1-10 are already scheduled on the Page by hand, so FB_START_DAY
    (default 11) prevents duplicate posts for those days.
    """
    page_id, page_token, start_day = facebook_config()
    if day_num < start_day:
        print(f"Facebook: Day {day_num} is before FB_START_DAY={start_day}; skipping (already scheduled on the Page).")
        return False
    fb_posted_days = {entry["day"] for entry in state.get("facebook_posted", [])}
    if day_num in fb_posted_days:
        print(f"Facebook: Day {day_num} already posted; skipping.")
        return False
    if not page_id or not page_token:
        print("Facebook: FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN secrets missing; skipping Facebook post.")
        return False
    if not video_path.exists():
        print(f"Facebook: video file missing for Day {day_num}: {video_path.name}")
        return False

    title = caption.splitlines()[0].strip()[:100] if caption.strip() else f"Day {day_num} Trading Basics"

    # Phase 1: start the Reel upload session.
    start_resp = requests.post(
        f"{FB_GRAPH_BASE}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": page_token},
        timeout=60,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]
    print(f"Facebook: upload session started for Day {day_num}, video ID {video_id}")

    # Phase 2: upload the MP4 bytes. rupload needs the literal "OAuth" scheme.
    file_bytes = video_path.read_bytes()
    upload_resp = requests.post(
        upload_url,
        headers={
            "Authorization": f"OAuth {page_token}",
            "offset": "0",
            "file_size": str(len(file_bytes)),
        },
        data=file_bytes,
        timeout=300,
    )
    upload_resp.raise_for_status()
    if not upload_resp.json().get("success", False):
        raise RuntimeError(f"Facebook upload phase failed: {upload_resp.text[:500]}")

    # Phase 3: finish and publish with the caption.
    finish_resp = requests.post(
        f"{FB_GRAPH_BASE}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "title": title,
            "description": caption,
            "access_token": page_token,
        },
        timeout=60,
    )
    finish_resp.raise_for_status()
    # A 200 from finish means Facebook accepted the Reel (response may carry
    # success and/or post_id). From here on, never treat it as failed:
    # re-uploading would create a duplicate Reel.
    print(f"Facebook: finish accepted for Day {day_num}: {finish_resp.text[:300]}")

    # Poll until Facebook finishes processing/publishing (best effort only).
    try:
        for _ in range(30):
            status_resp = requests.get(
                f"{FB_GRAPH_BASE}/{video_id}",
                params={"fields": "status", "access_token": page_token},
                timeout=30,
            )
            status_resp.raise_for_status()
            status = status_resp.json().get("status", {})
            video_status = status.get("video_status")
            publish_status = status.get("publishing_phase", {}).get("publish_status")
            print(f"Facebook: Day {day_num} status video={video_status} publish={publish_status}")
            if publish_status == "published" or video_status == "ready":
                break
            if video_status in {"error", "upload_failed", "expired"}:
                print(f"Facebook: processing reported {video_status} for Day {day_num}; check the Page manually.")
                break
            time.sleep(10)
    except Exception as exc:
        print(f"Facebook: status poll failed for Day {day_num} (Reel already accepted): {exc}")

    state.setdefault("facebook_posted", []).append(
        {
            "day": day_num,
            "file": video_path.name,
            "video_id": video_id,
            "posted_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )
    save_state(state)
    print(f"SUCCESS! Facebook Day {day_num} published as video ID: {video_id}")
    return True


def catch_up_facebook(state: dict) -> bool:
    """Post the oldest missed Facebook Reel (IG posted, FB not), if any.

    Returns True if a Facebook Reel was published in this run, so the caller
    does not publish a second Facebook Reel the same day.
    """
    page_id, page_token, start_day = facebook_config()
    if not page_id or not page_token:
        return False
    fb_posted_days = {entry["day"] for entry in state.get("facebook_posted", [])}
    missed = [
        entry["day"]
        for entry in state.get("posted", [])
        if entry["day"] >= start_day and entry["day"] not in fb_posted_days
    ]
    if not missed:
        return False
    day_num = min(missed)
    video_path = next(iter(sorted(CONTENT_DIR.glob(f"day{day_num}_*.mp4"))), None)
    if video_path is None:
        print(f"Facebook catch-up: no video file found for Day {day_num}.")
        return False
    caption_path = CONTENT_DIR / f"day{day_num}_caption.txt"
    caption = caption_path.read_text(encoding="utf-8").strip() if caption_path.exists() else ""
    print(f"Facebook catch-up: posting missed Day {day_num}.")
    return post_to_facebook(day_num, video_path, caption, state)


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
        if now_ist.hour != target_hr:
            print("Not today's chosen posting hour yet. Skipping safely.")
            return 0

    next_item = find_next_day(posted_days)
    if not next_item:
        # No Instagram video left, but a missed Facebook Reel may still be due.
        if not dry_run:
            try:
                catch_up_facebook(state)
            except Exception as exc:  # never crash the run over Facebook
                print(f"Facebook catch-up failed (will retry next run): {exc}")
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
        page_id, page_token, fb_start_day = facebook_config()
        print("DRY RUN enabled — skipping Instagram upload.")
        print(f"Would post video: {video_path.name}")
        print(f"Would use caption preview:\n{caption[:200]}")
        if day_num < fb_start_day:
            print(f"Facebook: Day {day_num} < FB_START_DAY={fb_start_day}, would skip (already scheduled on the Page).")
        elif page_id and page_token:
            print(f"Facebook: would also publish Day {day_num} Reel to the Page.")
        else:
            print("Facebook: FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN secrets missing, would skip.")
        return 0

    if not token or not ig_user_id or not raw_base_url:
        raise ValueError("Missing IG_ACCESS_TOKEN, IG_USER_ID, or VIDEO_BASE_URL environment variable.")

    # Post any missed Facebook Reel first (one Facebook Reel per day max).
    fb_posted_today = False
    try:
        fb_posted_today = catch_up_facebook(state)
    except Exception as exc:  # never block Instagram over Facebook
        print(f"Facebook catch-up failed (will retry next run): {exc}")

    video_url = f"{raw_base_url}/{video_path.name}"
    print(f"Creating Reel container for {video_url}...")

    create_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": token,
        },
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

    # Facebook + YouTube failures must never fail the run: the workflow only
    # commits state.json on success, and losing that commit would re-post
    # the same Instagram video tomorrow.
    if fb_posted_today:
        print("Facebook: already posted one Reel today (catch-up); today's Day will go tomorrow.")
    else:
        try:
            post_to_facebook(day_num, video_path, caption, state)
        except Exception as exc:
            print(f"Facebook post failed for Day {day_num} (will catch up next run): {exc}")

    try:
        make_youtube_public(day_num)
    except Exception as exc:
        print(f"YouTube publish failed for Day {day_num}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
