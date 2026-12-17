import http.cookiejar
import os
import random
import subprocess
import time
from pathlib import Path
import instaloader

IG_USERNAME = os.environ.get("IG_USERNAME", "ai.girl_s").strip()
DRIVE_BASE = os.environ.get("DRIVE_BASE", f"gdrive:IG_Auto_YT/{IG_USERNAME}").strip()
MAX_DOWNLOADS = int(os.environ.get("MAX_DOWNLOADS", "0") or "0")  # 0 = all new reels
COOKIES_PATH = Path("cookies.txt")
STATE_FILE = Path("downloaded_ids.txt")
DL_DIR = Path("downloads")
DL_DIR.mkdir(exist_ok=True)


def run(cmd: list[str]) -> subprocess.CompletedProcess:
  return subprocess.run(cmd, check=False, text=True, capture_output=True)


def load_state() -> set[str]:
  res = run(["rclone", "copyto", f"{DRIVE_BASE}/downloaded_ids.txt", str(STATE_FILE)])
  if res.returncode == 0 and STATE_FILE.exists():
    return {
        line.strip()
        for line in STATE_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
  STATE_FILE.touch()
  return set()


def save_state(done_ids: set[str]) -> None:
  STATE_FILE.write_text("\n".join(sorted(done_ids)) + "\n", encoding="utf-8")
  res = run(["rclone", "copyto", str(STATE_FILE), f"{DRIVE_BASE}/downloaded_ids.txt"])
  if res.returncode != 0:
    print("State upload warning:", res.stderr)


def build_loader() -> instaloader.Instaloader:
  L = instaloader.Instaloader(quiet=True)
  if COOKIES_PATH.exists() and COOKIES_PATH.read_text(encoding="utf-8").strip():
    # Strip #HttpOnly_ prefix so MozillaCookieJar loads sessionid too
    raw = COOKIES_PATH.read_text(encoding="utf-8", errors="ignore")
    cleaned = "\n".join(
        line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        for line in raw.splitlines()
    )
    COOKIES_PATH.write_text(cleaned + "\n", encoding="utf-8")

    jar = http.cookiejar.MozillaCookieJar(str(COOKIES_PATH))
    jar.load(ignore_discard=True, ignore_expires=True)
    cookies_dict = {c.name: c.value for c in jar if "instagram.com" in c.domain}
    print(f"Loaded {len(cookies_dict)} IG cookies | sessionid present: {'sessionid' in cookies_dict}")

    L.context._session.cookies.update(jar)
    if "csrftoken" in cookies_dict:
      L.context._session.headers["X-CSRFToken"] = cookies_dict["csrftoken"]

    logged_in_user = L.test_login()
    if logged_in_user:
      L.context.username = logged_in_user
      print(f"Authenticated as: {logged_in_user}")
    else:
      print("WARNING: test_login() returned None — cookies may be expired or blocked.")
  else:
    print("WARNING: cookies.txt is empty or missing!")
  return L


def main() -> None:
  done_ids = load_state()
  print(f"Already downloaded on Drive: {len(done_ids)} reels")

  L = build_loader()
  profile = instaloader.Profile.from_username(L.context, IG_USERNAME)

  new_count = 0
  for post in profile.get_posts():
    if not post.is_video:
      continue
    if post.shortcode in done_ids:
      continue

    if MAX_DOWNLOADS > 0 and new_count >= MAX_DOWNLOADS:
      print(f"Reached MAX_DOWNLOADS={MAX_DOWNLOADS}, stopping for this run.")
      break

    date_prefix = post.date_utc.strftime("%Y%m%d_%H%M%S")
    base_name = f"{date_prefix}_{post.shortcode}"
    mp4_path = DL_DIR / f"{base_name}.mp4"
    txt_path = DL_DIR / f"{base_name}.txt"

    try:
      print(f"Downloading {base_name}...")
      resp = L.context._session.get(post.video_url, stream=True, timeout=60)
      resp.raise_for_status()
      with open(mp4_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1024 * 64):
          if chunk:
            f.write(chunk)

      caption = (post.caption or "").strip()
      if caption:
        txt_path.write_text(caption, encoding="utf-8")

      up = run(["rclone", "copy", str(DL_DIR), f"{DRIVE_BASE}/reels"])
      if up.returncode != 0:
        raise RuntimeError(f"rclone copy failed: {up.stderr}")

      done_ids.add(post.shortcode)
      save_state(done_ids)

      mp4_path.unlink(missing_ok=True)
      txt_path.unlink(missing_ok=True)

      new_count += 1
      print(f"Saved {base_name} to Drive ({new_count} this run)")
      time.sleep(random.uniform(3, 7))
    except Exception as e:
      print(f"Failed on {post.shortcode}: {e}")
      mp4_path.unlink(missing_ok=True)
      txt_path.unlink(missing_ok=True)

  print(f"Sync complete. New reels saved: {new_count}")


if __name__ == "__main__":
  main()
