"""Sara IG -> YouTube, Drive-free.

Har run: Instagram reels list (gallery-dl + IG_COOKIES), state/uploaded_ids.json
se duplicate check, sabse purani bachi reel download, song check + Gemini
metadata (purana logic), YouTube upload private + publishAt = upload + 3h.
State repo me commit back hota hai (workflow step).
"""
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
DEFAULT_PRIVACY = os.environ.get("YT_PRIVACY", "public").strip()
YT_TOKEN_JSON = os.environ.get("YT_TOKEN_JSON", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "").strip() in ("1", "true", "yes")
# Is date (IST) se pehle ki reels "pehle handle ho chuki" mani jati hain:
# last successful Drive upload 24 Dec 2026 tha, 25 Dec se runs fail the.
# State file me cutoff ho to wahi chalega; ye sirf pehle seed ke liye hai.
SEED_CUTOFF_IST = os.environ.get("SEED_CUTOFF_IST", "2026-12-25T00:00:00+05:30").strip()
MAX_LIST = int(os.environ.get("MAX_LIST", "60") or "60")

STATE_FILE = Path("state/uploaded_ids.json")
COOKIES_PATH = Path("cookies.txt")
TMP_DIR = Path("tmp_upload")
TMP_DIR.mkdir(exist_ok=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess:
  return subprocess.run(cmd, check=False, text=True, capture_output=True)


def load_state() -> dict:
  if STATE_FILE.exists():
    try:
      data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
      if isinstance(data, dict):
        data.setdefault("uploaded", [])
        data.setdefault("cutoff_ist", SEED_CUTOFF_IST)
        return data
    except Exception as e:
      raise RuntimeError(f"State file kharab hai, duplicate risk - ruk raha hu: {e}")
  return {"cutoff_ist": SEED_CUTOFF_IST, "uploaded": []}


def save_state(state: dict) -> None:
  STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
  STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _parse_dt(value) -> datetime | None:
  if value is None:
    return None
  if isinstance(value, (int, float)):
    return datetime.fromtimestamp(value, tz=timezone.utc)
  s = str(value).strip()
  for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
    try:
      dt = datetime.strptime(s.replace("Z", "+0000"), fmt)
      return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
      pass
  try:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
  except ValueError:
    return None


def _collect_entries(obj, out: list[dict]) -> None:
  """gallery-dl -j output se reel entries nikalo (structure version par badalta hai)."""
  if isinstance(obj, dict):
    media_id = obj.get("media_id") or obj.get("id") or obj.get("pk")
    date = _parse_dt(obj.get("date") or obj.get("taken_at") or obj.get("timestamp"))
    ext = str(obj.get("extension") or "").lower()
    is_video = ext == "mp4" or bool(obj.get("video_url")) or obj.get("media_type") == 2
    if media_id and date and is_video:
      out.append({
          "media_id": str(media_id),
          "shortcode": str(obj.get("shortcode") or obj.get("code") or ""),
          "date": date,
          "caption": str(obj.get("description") or obj.get("caption") or "").strip(),
          "video_url": str(obj.get("video_url") or obj.get("url") or ""),
      })
    for v in obj.values():
      _collect_entries(v, out)
  elif isinstance(obj, list):
    for v in obj:
      _collect_entries(v, out)


def list_ig_reels() -> list[dict]:
  cmd = ["gallery-dl", "-j", "--range", f"1-{MAX_LIST}",
         f"https://www.instagram.com/{IG_USERNAME}/reels/"]
  if COOKIES_PATH.exists() and COOKIES_PATH.stat().st_size:
    cmd[2:2] = ["--cookies", str(COOKIES_PATH)]
  res = run(cmd)
  if res.returncode != 0 and not res.stdout.strip():
    raise RuntimeError(f"gallery-dl list fail (IG cookies expire?): {res.stderr[-500:]}")
  entries: list[dict] = []
  try:
    _collect_entries(json.loads(res.stdout), entries)
  except Exception:
    for line in res.stdout.splitlines():
      line = line.strip()
      if line.startswith(("{", "[")):
        try:
          _collect_entries(json.loads(line), entries)
        except Exception:
          pass
  # dedupe by media_id, purani pehle
  seen, uniq = set(), []
  for e in sorted(entries, key=lambda x: x["date"]):
    if e["media_id"] not in seen:
      seen.add(e["media_id"])
      uniq.append(e)
  return uniq


def download_reel(entry: dict) -> Path:
  local = TMP_DIR / f"{entry['date']:%Y%m%d_%H%M%S}_{entry['media_id']}.mp4"
  if entry["shortcode"]:
    cmd = ["gallery-dl", "--directory", str(TMP_DIR),
           "--filename", local.name, "--filter", "extension == 'mp4'",
           f"https://www.instagram.com/reel/{entry['shortcode']}/"]
    if COOKIES_PATH.exists() and COOKIES_PATH.stat().st_size:
      cmd[1:1] = ["--cookies", str(COOKIES_PATH)]
    res = run(cmd)
    if local.exists() and local.stat().st_size:
      return local
    print(f"gallery-dl single download warning: {res.stderr[-300:]}")
  if entry["video_url"].startswith("http"):
    r = requests.get(entry["video_url"], timeout=120)
    r.raise_for_status()
    local.write_bytes(r.content)
    return local
  raise RuntimeError(f"Reel download nahi hua: {entry['media_id']}")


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
  state = load_state()
  cutoff = _parse_dt(state["cutoff_ist"])
  done_ids = {str(u.get("media_id")) for u in state["uploaded"]}
  reels = list_ig_reels()
  pending = [r for r in reels if r["date"] >= cutoff and r["media_id"] not in done_ids]
  print(f"IG reels listed: {len(reels)} | cutoff {state['cutoff_ist']} | "
        f"already uploaded: {len(done_ids)} | pending: {len(pending)}")
  for r in pending:
    print(f"  pending {r['date'].astimezone(timezone(timedelta(hours=5, minutes=30))):%Y-%m-%d %H:%M IST} "
          f"id={r['media_id']} code={r['shortcode']} caption={r['caption'][:60]!r}")
  if not pending:
    print("No pending reels to upload.")
    save_state(state)
    return
  target = pending[0]  # sabse purani bachi hui, ek run me ek hi
  if DRY_RUN:
    print(f"DRY_RUN: upload hota -> {target['media_id']} ({target['shortcode']}). Kuch upload nahi kiya.")
    return

  youtube = build_youtube_client()
  try:
    latest_queued = schedule_existing_private(youtube)
  except Exception as e:
    print(f"WARNING: schedule-existing check fail, upload jaari: {e}")
    latest_queued = None

  local_mp4 = download_reel(target)
  caption = target["caption"]
  privacy_status, audio_msg = check_copyright_audio(local_mp4)
  print("Audio Check:", audio_msg)
  title, description, tags = generate_metadata_with_gemini(caption)
  print(f"Generated Title: {title} | Tags: {len(tags)}")

  publish_dt = datetime.now(timezone.utc) + timedelta(hours=3)
  if latest_queued and latest_queued + timedelta(hours=3) > publish_dt:
    publish_dt = latest_queued + timedelta(hours=3)
  body = {
      "snippet": {"title": title, "description": description, "tags": tags, "categoryId": "22"},
      "status": {"privacyStatus": "private", "publishAt": _rfc3339(publish_dt),
                 "selfDeclaredMadeForKids": False},
  }
  print(f"Scheduling new upload publishAt {_rfc3339(publish_dt)} (upload + 3h)")
  media = MediaFileUpload(str(local_mp4), mimetype="video/mp4", chunksize=-1, resumable=True)
  request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
  response = None
  while response is None:
    _, response = request.next_chunk()
  video_id = response.get("id")
  print(f"Uploaded successfully! Video ID: {video_id} (private, scheduled)")

  state["uploaded"].append({
      "media_id": target["media_id"],
      "shortcode": target["shortcode"],
      "ig_date_ist": target["date"].astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(),
      "video_id": video_id,
      "publish_at_utc": _rfc3339(publish_dt),
      "title": title,
  })
  save_state(state)
  print("State save ho gaya (workflow commit back karega).")


if __name__ == "__main__":
  main()
