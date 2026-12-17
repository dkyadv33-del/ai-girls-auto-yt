import json
import os
import subprocess
from pathlib import Path

IG_USERNAME = os.environ.get("IG_USERNAME", "ai.girl_s").strip()
DRIVE_BASE = os.environ.get("DRIVE_BASE", f"gdrive:IG_Auto_YT/{IG_USERNAME}").strip()
MAX_DOWNLOADS = int(os.environ.get("MAX_DOWNLOADS", "0") or "0")  # 0 = all new reels
COOKIES_PATH = Path("cookies.txt")
ARCHIVE_FILE = Path("downloaded_ids.txt")
DL_DIR = Path("downloads")
DL_DIR.mkdir(exist_ok=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess:
  return subprocess.run(cmd, check=False, text=True, capture_output=True)


def main() -> None:
  # 1. Pull existing archive from Drive (prevents duplicate downloads)
  res = run(["rclone", "copyto", f"{DRIVE_BASE}/downloaded_ids.txt", str(ARCHIVE_FILE)])
  if res.returncode == 0 and ARCHIVE_FILE.exists():
    existing = sum(1 for ln in ARCHIVE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())
    print(f"Existing archive entries on Drive: {existing}")
  else:
    ARCHIVE_FILE.touch()
    print("No existing archive found; starting fresh.")

  # 2. Run gallery-dl on Reels tab (writes .mp4 + .json metadata)
  cmd = [
      "gallery-dl",
      "--cookies", str(COOKIES_PATH),
      "--download-archive", str(ARCHIVE_FILE),
      "--directory", str(DL_DIR),
      "--filename", "{date:%Y%m%d_%H%M%S}_{media_id}.{extension}",
      "--filter", "extension == 'mp4'",
      "--write-metadata",
      "--sleep", "2-5",
  ]
  if MAX_DOWNLOADS > 0:
    cmd += ["--range", f"1-{MAX_DOWNLOADS}"]
  cmd.append(f"https://www.instagram.com/{IG_USERNAME}/reels/")

  print("Running:", " ".join(cmd))
  dl = subprocess.run(cmd, check=False, text=True)
  print(f"gallery-dl exit code: {dl.returncode}")

  # 3. Convert .mp4.json metadata sidecars -> clean .txt caption files
  for mp4 in sorted(DL_DIR.glob("*.mp4")):
    meta_file = Path(f"{mp4}.json")
    if not meta_file.exists():
      meta_file = mp4.with_suffix(".json")
    if meta_file.exists():
      try:
        meta = json.loads(meta_file.read_text(encoding="utf-8", errors="ignore"))
        caption = (meta.get("description") or "").strip()
        if caption:
          mp4.with_suffix(".txt").write_text(caption, encoding="utf-8")
      except Exception as e:
        print(f"Metadata parse warning for {mp4.name}: {e}")
      finally:
        meta_file.unlink(missing_ok=True)

  # Remove any stray json files
  for jf in DL_DIR.glob("*.json"):
    jf.unlink(missing_ok=True)

  mp4s = list(DL_DIR.glob("*.mp4"))
  print(f"New reels downloaded: {len(mp4s)}")

  # 4. Upload reels + captions to Google Drive
  if mp4s:
    up = run(["rclone", "copy", str(DL_DIR), f"{DRIVE_BASE}/reels"])
    if up.returncode != 0:
      raise RuntimeError(f"rclone copy failed: {up.stderr}")
    print("Uploaded new reels to Google Drive!")

  # 5. Save updated archive back to Drive
  if ARCHIVE_FILE.exists():
    st = run(["rclone", "copyto", str(ARCHIVE_FILE), f"{DRIVE_BASE}/downloaded_ids.txt"])
    if st.returncode != 0:
      print("Archive upload warning:", st.stderr)


if __name__ == "__main__":
  main()
