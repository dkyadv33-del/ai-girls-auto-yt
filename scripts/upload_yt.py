import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

IG_USERNAME = os.environ.get("IG_USERNAME", "ai.girl_s").strip()
DRIVE_BASE = os.environ.get("DRIVE_BASE", f"gdrive:IG_Auto_YT/{IG_USERNAME}").strip()
DEFAULT_PRIVACY = os.environ.get("YT_PRIVACY", "public").strip()
YT_TOKEN_JSON = os.environ["YT_TOKEN_JSON"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

UPLOADED_FILE = Path("uploaded_ids.txt")
TMP_DIR = Path("tmp_upload")
TMP_DIR.mkdir(exist_ok=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess:
  return subprocess.run(cmd, check=False, text=True, capture_output=True)


def load_uploaded() -> set[str]:
  res = run(["rclone", "copyto", f"{DRIVE_BASE}/uploaded_ids.txt", str(UPLOADED_FILE)])
  if res.returncode == 0 and UPLOADED_FILE.exists():
    return {
        line.strip()
        for line in UPLOADED_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
  UPLOADED_FILE.touch()
  return set()


def save_uploaded(uploaded: set[str]) -> None:
  UPLOADED_FILE.write_text("\n".join(sorted(uploaded)) + "\n", encoding="utf-8")
  res = run(["rclone", "copyto", str(UPLOADED_FILE), f"{DRIVE_BASE}/uploaded_ids.txt"])
  if res.returncode != 0:
    raise RuntimeError(f"Failed to upload state file: {res.stderr}")


def list_drive_mp4s() -> list[str]:
  res = run(["rclone", "lsf", "--files-only", "--include", "*.mp4", f"{DRIVE_BASE}/reels"])
  if res.returncode != 0:
    if "invalid_grant" in res.stderr or "expired or revoked" in res.stderr:
      raise RuntimeError(
          "DRIVE TOKEN EXPIRED: rclone gdrive token expire/revoke ho gaya hai. "
          "Fix: rclone config reconnect gdrive: chalakar naya rclone.conf "
          "GitHub secret RCLONE_CONF me update karo. "
          f"({res.stderr.strip()})"
      )
    raise RuntimeError(f"rclone lsf failed: {res.stderr}")
  return sorted(line.strip() for line in res.stdout.splitlines() if line.strip())


def build_youtube_client():
  data = json.loads(YT_TOKEN_JSON)
  creds = Credentials.from_authorized_user_info(
      data, scopes=["https://www.googleapis.com/auth/youtube.upload"]
  )
  if not creds.valid:
    creds.refresh(Request())
  return build("youtube", "v3", credentials=creds)


async def _shazam_check(audio_path: Path) -> dict | None:
  from shazamio import Shazam
  shazam = Shazam()
  return await shazam.recognize(str(audio_path))


def check_copyright_audio(mp4_path: Path) -> tuple[str, str]:
  """Returns (privacy_status, log_message)."""
  clip_path = TMP_DIR / "sample_audio.mp3"
  clip_path.unlink(missing_ok=True)
  ff = run([
      "ffmpeg", "-y", "-i", str(mp4_path),
      "-t", "20", "-vn", "-acodec", "libmp3lame",
      "-ar", "44100", "-ac", "1", str(clip_path),
  ])
  if ff.returncode != 0 or not clip_path.exists():
    return "unlisted", "Audio extract skipped/failed -> uploading safely as unlisted."

  try:
    result = asyncio.run(_shazam_check(clip_path))
    track = result.get("track") if isinstance(result, dict) else None
    if track:
      title = track.get("title", "Unknown")
      artist = track.get("subtitle", "Unknown")
      return "private", f"COPYRIGHT RISK: Detected '{title}' by {artist} -> uploading as private."
    return DEFAULT_PRIVACY, f"No commercial song matched -> uploading as {DEFAULT_PRIVACY}."
  except Exception as e:
    return "unlisted", f"Audio check error ({e}) -> uploading safely as unlisted."
  finally:
    clip_path.unlink(missing_ok=True)


def generate_metadata_with_gemini(caption: str) -> tuple[str, str, list[str]]:
  fallback_first = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")
  fallback_title = fallback_first if fallback_first else f"{IG_USERNAME} Short"
  if "#shorts" not in fallback_title.lower() and len(fallback_title) <= 91:
    fallback_title = f"{fallback_title} #shorts"
  fallback_title = fallback_title[:100]
  fallback_desc = caption if caption else f"Follow for more! #{IG_USERNAME.replace('.', '')} #shorts"
  if "#shorts" not in fallback_desc.lower():
    fallback_desc = f"{fallback_desc}\n\n#shorts"

  if not GEMINI_API_KEY:
    return fallback_title, fallback_desc[:5000], ["shorts", "reels", "viral", "ai"]

  prompt = f"""Generate YouTube Shorts metadata for an Instagram reel from @{IG_USERNAME}.
Original Instagram caption:
{caption if caption else "(no caption provided)"}

Return ONLY valid JSON with keys:
- "title": catchy short title under 75 chars ending with #shorts
- "description": 1-2 engaging sentences + 5 relevant hashtags including #shorts
- "tags": array of 8 to 12 concise SEO keywords (no # symbol)"""

  try:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    resp = requests.post(
        url,
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
        timeout=30,
    )
    resp.raise_for_status()
    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    title = str(parsed.get("title") or fallback_title).strip()[:100]
    if "#shorts" not in title.lower() and len(title) <= 91:
      title = f"{title} #shorts"
    desc = str(parsed.get("description") or fallback_desc).strip()[:5000]
    raw_tags = parsed.get("tags") or []
    tags = [str(t).lstrip("#").strip()[:30] for t in raw_tags if str(t).strip()][:15]
    return title, desc, tags
  except Exception as e:
    print(f"Gemini metadata fallback ({e})")
    return fallback_title, fallback_desc[:5000], ["shorts", "reels", "viral", "ai"]



def _rfc3339(dt):
  return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def schedule_existing_private(youtube):
  """Schedule all existing private (unscheduled) videos: first in ~1h, then every 3h.
  Returns the latest publishAt already queued (or None)."""
  latest = None
  try:
    ch = youtube.channels().list(part="contentDetails", mine=True).execute()
    items = ch.get("items") or []
    if not items:
      print("Schedule check: no channel found for token.")
      return None
    uploads_pl = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    video_ids = []
    page = None
    while True:
      resp = youtube.playlistItems().list(
          part="contentDetails", playlistId=uploads_pl, maxResults=50, pageToken=page
      ).execute()
      for it in resp.get("items", []):
        video_ids.append(it["contentDetails"]["videoId"])
      page = resp.get("nextPageToken")
      if not page:
        break
    videos = []
    for i in range(0, len(video_ids), 50):
      resp = youtube.videos().list(
          part="snippet,status", id=",".join(video_ids[i:i + 50])
      ).execute()
      videos.extend(resp.get("items", []))
    now = datetime.now(timezone.utc)
    queued = []
    pending_private = []
    for v in videos:
      status = v.get("status", {})
      publish_at = status.get("publishAt")
      if status.get("privacyStatus") == "private" and publish_at:
        try:
          dt = datetime.fromisoformat(publish_at.replace("Z", "+00:00"))
          if dt > now:
            queued.append(dt)
        except ValueError:
          pass
      elif status.get("privacyStatus") == "private":
        pending_private.append(v)
    pending_private.sort(key=lambda v: v.get("snippet", {}).get("publishedAt", ""))
    print(f"Schedule check: {len(pending_private)} private unscheduled, {len(queued)} already scheduled.")
    slot = now + timedelta(hours=1)
    if queued:
      slot = max(slot, max(queued) + timedelta(hours=3))
    for v in pending_private:
      title = v.get("snippet", {}).get("title", "")
      youtube.videos().update(
          part="status",
          body={
              "id": v["id"],
              "status": {
                  "privacyStatus": "private",
                  "publishAt": _rfc3339(slot),
                  "selfDeclaredMadeForKids": False,
              },
          },
      ).execute()
      print(f"Scheduled existing {v['id']} | {title} | publishAt {_rfc3339(slot)}")
      latest = slot
      slot += timedelta(hours=3)
    if queued:
      latest = max([d for d in queued] + ([latest] if latest else []))
    return latest
  except Exception as e:
    # Non-blocking: purane private schedule na ho paye (jaise YT token me
    # sirf youtube.upload scope ho) tab bhi naya upload rukna nahi chahiye.
    # Naye upload ka publishAt videos.insert se lagta hai, uske liye
    # youtube.upload scope hi kaafi hai. Existing videos ko API se
    # schedule karne ke liye token me youtube.force-ssl (ya youtube)
    # scope chahiye hoga.
    print(f"WARNING: Schedule existing private skipped (upload jaari rahega): {e}")
    return latest


def main() -> None:
  youtube_early = build_youtube_client()
  try:
    latest_queued = schedule_existing_private(youtube_early)
  except Exception as e:
    print(f"WARNING: schedule-existing check fail, upload jaari: {e}")
    latest_queued = None
  uploaded = load_uploaded()
  all_mp4s = list_drive_mp4s()
  pending = [name for name in all_mp4s if name not in uploaded]

  print(f"Total on Drive: {len(all_mp4s)} | Uploaded: {len(uploaded)} | Pending: {len(pending)}")
  if not pending:
    print("No pending reels to upload.")
    return

  target = pending[0]
  stem = target[:-4]
  local_mp4 = TMP_DIR / target
  local_txt = TMP_DIR / f"{stem}.txt"

  res = run(["rclone", "copyto", f"{DRIVE_BASE}/reels/{target}", str(local_mp4)])
  if res.returncode != 0 or not local_mp4.exists():
    raise RuntimeError(f"Failed to download {target}: {res.stderr}")

  caption = ""
  txt_res = run(["rclone", "copyto", f"{DRIVE_BASE}/reels/{stem}.txt", str(local_txt)])
  if txt_res.returncode == 0 and local_txt.exists():
    caption = local_txt.read_text(encoding="utf-8", errors="ignore").strip()

  # 1. Pre-upload copyright audio check
  privacy_status, audio_msg = check_copyright_audio(local_mp4)
  print("Audio Check:", audio_msg)

  # 2. Generate SEO title, description & tags
  title, description, tags = generate_metadata_with_gemini(caption)
  print(f"Generated Title: {title} | Tags: {len(tags)}")

  # 3. Upload to YouTube
  youtube = youtube_early
  publish_dt = datetime.now(timezone.utc) + timedelta(hours=3)
  if latest_queued and latest_queued + timedelta(hours=3) > publish_dt:
    publish_dt = latest_queued + timedelta(hours=3)
  privacy_status = "private"
  body = {
      "snippet": {
          "title": title,
          "description": description,
          "tags": tags,
          "categoryId": "22",
      },
      "status": {
          "privacyStatus": "private",
          "publishAt": _rfc3339(publish_dt),
          "selfDeclaredMadeForKids": False,
      },
  }
  print(f"Scheduling new upload publishAt {_rfc3339(publish_dt)} (upload + 3h)")

  media = MediaFileUpload(str(local_mp4), mimetype="video/mp4", chunksize=-1, resumable=True)
  print(f"Uploading {target} -> YouTube ({privacy_status})")
  request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
  response = None
  while response is None:
    _, response = request.next_chunk()

  video_id = response.get("id")
  print(f"Uploaded successfully! Video ID: {video_id} ({privacy_status})")

  uploaded.add(target)
  save_uploaded(uploaded)


if __name__ == "__main__":
  main()
