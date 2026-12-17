import json
import os
import subprocess
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

IG_USERNAME = os.environ.get("IG_USERNAME", "ai.girl_s").strip()
DRIVE_BASE = os.environ.get("DRIVE_BASE", f"gdrive:IG_Auto_YT/{IG_USERNAME}").strip()
YT_PRIVACY = os.environ.get("YT_PRIVACY", "public").strip()  # public / unlisted / private
YT_TOKEN_JSON = os.environ["YT_TOKEN_JSON"]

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


def make_title_and_desc(stem: str, caption: str) -> tuple[str, str]:
  first_line = next((ln.strip() for ln in caption.splitlines() if ln.strip()), "")
  if first_line:
    title = first_line
  else:
    title = f"{IG_USERNAME} Reel"
  if "#shorts" not in title.lower() and len(title) <= 91:
    title = f"{title} #shorts"
  title = title[:100]

  desc = caption if caption else f"Reel from @{IG_USERNAME}"
  if "#shorts" not in desc.lower():
    desc = f"{desc}\n\n#shorts"
  return title, desc[:5000]


def main() -> None:
  uploaded = load_uploaded()
  all_mp4s = list_drive_mp4s()
  pending = [name for name in all_mp4s if name not in uploaded]

  print(f"Total on Drive: {len(all_mp4s)} | Uploaded: {len(uploaded)} | Pending: {len(pending)}")
  if not pending:
    print("No pending reels to upload.")
    return

  target = pending[0]  # oldest first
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

  title, description = make_title_and_desc(stem, caption)
  youtube = build_youtube_client()

  body = {
      "snippet": {
          "title": title,
          "description": description,
          "categoryId": "22",
      },
      "status": {
          "privacyStatus": YT_PRIVACY,
          "selfDeclaredMadeForKids": False,
      },
  }

  media = MediaFileUpload(str(local_mp4), mimetype="video/mp4", chunksize=-1, resumable=True)
  print(f"Uploading {target} -> YouTube ({YT_PRIVACY}) | Title: {title}")
  request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
  response = None
  while response is None:
    _, response = request.next_chunk()

  video_id = response.get("id")
  print(f"Uploaded successfully! Video ID: {video_id}")

  uploaded.add(target)
  save_uploaded(uploaded)


if __name__ == "__main__":
  main()
