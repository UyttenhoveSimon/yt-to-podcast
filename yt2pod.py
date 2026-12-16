# /// script
# requires-python = ">=3.11"
# dependencies = ["yt-dlp[default]", "pyyaml"]
# ///
"""Turn YouTube channels, playlists and videos into podcast folders on any rclone remote.

Each feed in the config becomes one folder of tagged .m4a files. Sync that folder to a
phone (e.g. with FolderSync) and add it to AntennaPod with "Add local folder".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

STATE_PATH = ".yt2pod/state.json"
LOCK_PATH = ".yt2pod/lock.json"
LOCK_TTL = 3 * 3600  # a lock older than this is considered stale
MAX_ATTEMPTS = 3
LOAD_ATTEMPTS = 15  # minutes to wait for a remote that is not ready
DEFAULTS = {
    "codec": "opus",  # opus (smallest) or aac (.m4a, widest compatibility)
    "bitrate": "24k",  # mono; 24k opus is clear for speech, ~11 MB per hour
    "max_size": "1GB",  # per feed; oldest episodes are deleted beyond it
    "max_episodes": None,  # per feed; None = only max_size applies
    "lookback": 3,
    "min_duration": 120,
    # "original" keeps the uploader's own voice; a code like "fr" picks YouTube's dubbed
    # track in that language when there is one (falling back to the original).
    "audio_language": "original",
}
CODECS = {  # codec -> (extension, ffmpeg audio args)
    "opus": (".opus", ["-c:a", "libopus", "-vbr", "on"]),
    "aac": (".m4a", ["-c:a", "aac", "-movflags", "+faststart"]),
}
BOT_MARKERS = (
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "Sign in to confirm",
)


class BotBlocked(RuntimeError):
    """YouTube refuses this IP; retrying other videos is pointless."""


@dataclass
class Feed:
    id: str
    title: str
    sources: list[str] = field(default_factory=list)
    codec: str = DEFAULTS["codec"]
    bitrate: str = DEFAULTS["bitrate"]
    max_size: str | int | None = DEFAULTS["max_size"]
    max_episodes: int | None = DEFAULTS["max_episodes"]
    lookback: int = DEFAULTS["lookback"]
    min_duration: int = DEFAULTS["min_duration"]
    audio_language: str = DEFAULTS["audio_language"]

    def __post_init__(self) -> None:
        if self.codec not in CODECS:
            sys.exit(f"{self.id}: codec must be one of {', '.join(CODECS)}")
        self.max_bytes = parse_size(self.max_size)

    @property
    def folder(self) -> str:
        return safe_name(self.title)


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_size(value: str | int | None) -> int | None:
    """'1GB', '500 MB', 2e9 -> bytes (decimal units, like phones and clouds display)."""
    if value is None or isinstance(value, int | float):
        return value and int(value)
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGT]?)B?\s*", str(value), re.IGNORECASE)
    if not m:
        sys.exit(f"Invalid size: {value!r} (use e.g. 500MB, 1GB)")
    return int(float(m[1]) * 1000 ** " KMGT".index(m[2].upper() or " "))


def safe_name(text: str, limit: int = 120) -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .") or "untitled"


def load_config(path: Path) -> tuple[dict[str, Feed], str | None]:
    cfg = yaml.safe_load(path.read_text()) or {}
    defaults = {**DEFAULTS, **(cfg.get("defaults") or {})}
    feeds = {}
    for fid, spec in (cfg.get("feeds") or {}).items():
        spec = spec or {}
        feeds[fid] = Feed(
            id=fid,
            title=spec.get("title", fid),
            sources=list(spec.get("sources") or []),
            **{k: spec.get(k, defaults[k]) for k in DEFAULTS},
        )
    if not feeds:
        sys.exit(f"No feeds defined in {path}")
    return feeds, cfg.get("remote")


# --- rclone -------------------------------------------------------------------------


def rclone(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["rclone", *args], check=check, capture_output=True, text=True
    )


def join(remote: str, *parts: str) -> str:
    return "/".join([remote.rstrip("/"), *parts])


def cache_path(remote: str) -> Path:
    """Local copy of the state: tells "remote not ready" apart from "first run"."""
    digest = hashlib.sha1(remote.encode()).hexdigest()[:12]
    return Path.home() / ".cache" / "yt2pod" / f"state-{digest}.json"


def list_remote(remote: str) -> dict[str, int] | None:
    """Path -> size of files two levels deep (feed folders + state), None if unreachable."""
    res = rclone(
        "lsjson", "-R", "--max-depth", "2", "--files-only", remote, check=False
    )
    if res.returncode != 0:
        return None
    return {f["Path"]: f["Size"] for f in json.loads(res.stdout or "[]")}


def load_state(remote: str, tmp: Path) -> tuple[dict, dict[str, int]]:
    """Read the state, waiting for a remote that is not ready yet (e.g. a cloud drive
    still mounting after wake-up). Never silently start over: that re-downloads
    everything and orphans existing files."""
    cached = cache_path(remote).exists()
    local = tmp / "state.json"
    for attempt in range(1, LOAD_ATTEMPTS + 1):
        files = list_remote(remote)
        if files is not None:
            if STATE_PATH in files:
                res = rclone(
                    "copyto", join(remote, STATE_PATH), str(local), check=False
                )
                if res.returncode == 0:
                    try:
                        return json.loads(local.read_text()), files
                    except ValueError:
                        pass
            elif not cached:
                return {"feeds": {}}, files  # genuine first run
        log(f"remote not ready (attempt {attempt}/{LOAD_ATTEMPTS}), retrying in 60 s")
        time.sleep(60)
    sys.exit(
        f"ERROR: cannot read {join(remote, STATE_PATH)}. If this remote really is new, "
        f"delete {cache_path(remote)} and run again."
    )


def save_state(remote: str, tmp: Path, state: dict) -> None:
    local = tmp / "state.json"
    local.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    rclone("copyto", str(local), join(remote, STATE_PATH))
    cache = cache_path(remote)
    cache.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(local, cache)


EPISODE_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (.*) \[([\w-]{11})\]\.(opus|m4a)$")


def reconcile(feed: Feed, fstate: dict, files: dict[str, int]) -> None:
    """Make the state match the folder: adopt untracked episode files, forget missing ones."""
    prefix = feed.folder + "/"
    present = {
        f[len(prefix) :]: size for f, size in files.items() if f.startswith(prefix)
    }
    tracked = {e["file"] for e in fstate["episodes"]}
    tracked_ids = {e["id"] for e in fstate["episodes"]}
    for ep in [e for e in fstate["episodes"] if e["file"] not in present]:
        log(f"  forgetting missing file: {ep['file']}")
        fstate["episodes"].remove(ep)
        fstate["skipped"].append(ep["id"])
    for name, size in present.items():
        m = EPISODE_FILE.match(name)
        if not m or name in tracked or m[3] in tracked_ids:
            continue
        log(f"  adopting untracked file: {name}")
        fstate["episodes"].append(
            {
                "id": m[3],
                "file": name,
                "title": m[2],
                "published": f"{m[1]}T00:00:00+00:00",
                "size": size,
            }
        )


def acquire_lock(remote: str, tmp: Path) -> bool:
    """Prevent a laptop run and a GitHub run from writing the same remote at once."""
    res = rclone("cat", join(remote, LOCK_PATH), check=False)
    if res.returncode == 0 and res.stdout.strip():
        try:
            lock = json.loads(res.stdout)
            age = time.time() - lock["since"]
        except (ValueError, KeyError):
            age = LOCK_TTL
        if age < LOCK_TTL:
            log(
                f"Another run ({lock.get('host')}) started {age / 60:.0f} min ago; exiting. "
                f"Delete {join(remote, LOCK_PATH)} if it crashed."
            )
            return False
    local = tmp / "lock.json"
    host = (
        os.environ.get("GITHUB_RUN_ID")
        and f"github run {os.environ['GITHUB_RUN_ID']}"
        or platform.node()
    )
    local.write_text(json.dumps({"host": host, "since": time.time()}))
    rclone("copyto", str(local), join(remote, LOCK_PATH))
    return True


def release_lock(remote: str) -> None:
    rclone("deletefile", join(remote, LOCK_PATH), check=False)


# --- YouTube ------------------------------------------------------------------------


def ydl_opts(cookies: str | None, **extra) -> dict:
    # Pace requests like a person would: bursts of requests get an IP flagged as a bot.
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "sleep_interval_requests": 1,
        "sleep_interval": 5,
        "max_sleep_interval": 20,
        **extra,
    }
    if cookies:
        opts["cookiefile"] = cookies
    return opts


def normalize_source(url: str) -> str:
    """A bare channel URL lists tabs; point it at the uploads (no Shorts, no lives)."""
    if re.fullmatch(
        r"https?://(www\.)?youtube\.com/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)/?",
        url,
    ):
        return url.rstrip("/") + "/videos"
    return url


def check_bot(err: Exception) -> None:
    if any(m in str(err) for m in BOT_MARKERS):
        raise BotBlocked(
            "YouTube asks to confirm we're not a bot: this IP is flagged. A home IP is "
            "usually unblocked within hours; datacenter IPs need cookies (see README). "
            "Progress is saved; the next run resumes."
        ) from err


def list_source(
    url: str, lookback: int, cookies: str | None
) -> tuple[list[str], str | None]:
    """Newest video ids of a channel/playlist, plus the channel avatar URL if any."""
    opts = ydl_opts(cookies, extract_flat="in_playlist", playlistend=lookback)
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(normalize_source(url), download=False)
    except DownloadError as e:
        check_bot(e)
        log(f"  ! cannot list {url}: {e}")
        return [], None
    thumbs = {t.get("id"): t.get("url") for t in info.get("thumbnails") or []}
    avatar = thumbs.get("avatar_uncropped")
    entries = info.get("entries")
    if entries is None:
        return [info["id"]], None
    return [e["id"] for e in entries if e and e.get("id")][:lookback], avatar


def audio_format(language: str) -> str:
    if language == "original":
        return "bestaudio/best"
    return f"bestaudio[language^={language}]/bestaudio/best"


def fetch(
    video_id: str,
    feed: Feed,
    tmp: Path,
    cookies: str | None,
    manual: bool,
    published: datetime | None = None,
) -> tuple[Path, dict] | str:
    """Download and tag one episode. Returns (file, metadata) or a skip reason."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    work = tmp / video_id
    work.mkdir(exist_ok=True)
    opts = ydl_opts(
        cookies,
        format=audio_format(feed.audio_language),
        # "lang" first: the original track ranks above auto-dubbed ones. Then the
        # bitrate closest to 64k: no point fetching 160k audio to re-encode it at 24k.
        format_sort=["lang", "abr~64"],
        outtmpl=str(work / "src.%(ext)s"),
    )
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                return "retry:live"
            if not manual and (info.get("duration") or 0) < feed.min_duration:
                return "skip:too short"
            info = ydl.process_ie_result(info, download=True)
    except DownloadError as e:
        check_bot(e)
        return f"error:{e}"

    src = next(work.glob("src.*"))
    cover = work / "cover.jpg"
    try:
        urllib.request.urlretrieve(
            f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg", cover
        )
    except OSError:
        cover = None

    ts = info.get("timestamp") or info.get("release_timestamp")
    if published is None:
        published = datetime.fromtimestamp(ts, UTC) if ts else datetime.now(UTC)
        if manual:  # show up as newest in the app
            published = datetime.now(UTC)
    title = info.get("title") or video_id
    channel = info.get("channel") or info.get("uploader") or ""
    ext, codec_args = CODECS[feed.codec]
    name = safe_name(f"{published:%Y-%m-%d} {title} [{video_id}]", 150) + ext
    out = work / name

    desc = (info.get("description") or "").strip()
    comment = f"{url}\n\n{desc}"[:4000]
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src)]
    if cover and feed.codec == "aac":  # ffmpeg can't embed covers in .opus
        cmd += [
            "-i",
            str(cover),
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-c:v",
            "copy",
            "-disposition:v:0",
            "attached_pic",
        ]
    else:
        cmd += ["-map", "0:a:0"]
    cmd += ["-vn"] if feed.codec == "opus" else []
    cmd += [*codec_args, "-b:a", feed.bitrate, "-ac", "1"]
    for k, v in {
        "title": title,
        "artist": channel,
        "album_artist": channel,
        "album": feed.title,
        "language": info.get("language") or "",
        "date": published.strftime("%Y-%m-%d"),
        "comment": comment,
        "description": comment,
    }.items():
        cmd += ["-metadata", f"{k}={v}"]
    subprocess.run([*cmd, str(out)], check=True)
    os.utime(out, (published.timestamp(), published.timestamp()))
    meta = {
        "id": video_id,
        "file": name,
        "title": title,
        "channel": channel,
        "published": published.isoformat(),
        "duration": info.get("duration"),
        "language": info.get("language"),
        "size": out.stat().st_size,
        "cover": str(cover) if cover else None,
    }
    return out, meta


# --- main loop ----------------------------------------------------------------------


def sync_feed(
    feed: Feed,
    remote: str,
    state: dict,
    tmp: Path,
    cookies: str | None,
    manual_ids: list[str],
    redownload: set[str] | None = None,
    files: dict[str, int] | None = None,
) -> int:
    fstate = state["feeds"].setdefault(
        feed.id, {"episodes": [], "skipped": [], "failed": {}}
    )
    if files is not None:
        reconcile(feed, fstate, files)
    known = {e["id"] for e in fstate["episodes"]} | set(fstate["skipped"])
    candidates: list[tuple[str, bool]] = [(v, True) for v in manual_ids]
    dest = join(remote, feed.folder)
    for src in feed.sources:
        ids, avatar = list_source(src, feed.lookback, cookies)
        candidates += [(v, False) for v in ids]
        if avatar and not fstate.get("has_cover"):
            cover = tmp / f"{feed.id}-avatar.jpg"
            try:
                urllib.request.urlretrieve(avatar, cover)
                rclone("copyto", str(cover), join(dest, "folder.jpg"))
                fstate["has_cover"] = True
            except OSError:
                pass

    # Re-fetch existing episodes in place (e.g. after changing codec or language).
    for ep in fstate["episodes"]:
        if redownload is None or not ({"all", ep["id"]} & redownload):
            continue
        log(f"  ~ {ep['title']}")
        old = datetime.fromisoformat(ep["published"])
        result = fetch(ep["id"], feed, tmp, cookies, True, published=old)
        if isinstance(result, str):
            log(f"    {result[:300]}")
            continue
        path, meta = result
        meta.pop("cover")
        rclone("copyto", str(path), join(dest, meta["file"]))
        if meta["file"] != ep["file"]:
            rclone("deletefile", join(dest, ep["file"]), check=False)
        ep.update(meta)
        save_state(remote, tmp, state)
        shutil.rmtree(path.parent, ignore_errors=True)
        log(f"    ok ({meta.get('language')})")

    added = 0
    seen = set()
    for vid, manual in candidates:
        if vid in known or vid in seen:
            continue
        seen.add(vid)
        if not manual and fstate["failed"].get(vid, 0) >= MAX_ATTEMPTS:
            continue
        log(f"  + {vid}")
        result = fetch(vid, feed, tmp, cookies, manual)
        if isinstance(result, str):
            kind, _, why = result.partition(":")
            log(f"    {kind}: {why[:300]}")
            if kind == "skip":
                fstate["skipped"].append(vid)
            elif kind == "error":
                fstate["failed"][vid] = fstate["failed"].get(vid, 0) + 1
            continue
        path, meta = result
        rclone("copyto", str(path), join(dest, meta["file"]))
        cover = meta.pop("cover")
        if cover and not fstate.get("has_cover"):
            rclone("copyto", cover, join(dest, "folder.jpg"))
            fstate["has_cover"] = True
        fstate["episodes"].append(meta)
        fstate["failed"].pop(vid, None)
        save_state(remote, tmp, state)
        shutil.rmtree(path.parent, ignore_errors=True)
        log(f"    ok: {meta['title']}")
        added += 1

    # Retention: keep the newest episodes within max_episodes and max_size.
    episodes = sorted(fstate["episodes"], key=lambda e: e["published"], reverse=True)
    keep, total = [], 0
    for ep in episodes:
        total += ep.get("size", 0)
        over_count = feed.max_episodes is not None and len(keep) >= feed.max_episodes
        over_size = feed.max_bytes is not None and total > feed.max_bytes and keep
        if over_count or over_size:
            log(f"  - {ep['title']}")
            rclone("deletefile", join(dest, ep["file"]), check=False)
            fstate["skipped"].append(ep["id"])  # never re-download a retired episode
        else:
            keep.append(ep)
    fstate["episodes"] = keep
    log(f"  {len(keep)} episode(s), {sum(e.get('size', 0) for e in keep) / 1e6:.0f} MB")
    fstate["skipped"] = fstate["skipped"][-500:]
    return added


def video_id_from(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([\w-]{11})", url)
    if m:
        return m.group(1)
    if re.fullmatch(r"[\w-]{11}", url):
        return url
    sys.exit(f"Not a YouTube video URL: {url}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--config",
        type=Path,
        default=os.environ.get("YT2POD_CONFIG")
        or (
            "podcasts.local.yaml"
            if Path("podcasts.local.yaml").exists()
            else "podcasts.yaml"
        ),
        help="default: YT2POD_CONFIG, then podcasts.local.yaml, then podcasts.yaml",
    )
    p.add_argument(
        "--remote",
        default=os.environ.get("YT2POD_REMOTE"),
        help="rclone destination, e.g. pcloud:Podcasts (default: YT2POD_REMOTE, then `remote` in the config)",
    )
    p.add_argument(
        "--add", default="", help="YouTube video URL(s) to add, space separated"
    )
    p.add_argument("--feed", default="inbox", help="feed id for --add")
    p.add_argument(
        "--redownload",
        default="",
        help="re-fetch existing episodes in place: video ids/URLs, space separated, or 'all'",
    )
    p.add_argument("--cookies", default=os.environ.get("YT2POD_COOKIES"))
    args = p.parse_args()
    feeds, cfg_remote = load_config(args.config)
    remote = args.remote or cfg_remote
    if not remote:
        sys.exit(
            "No destination: set `remote` in the config, YT2POD_REMOTE or --remote"
        )
    for tool in ("rclone", "ffmpeg"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found, install it first (see README)")
    if not shutil.which("deno"):
        log("warning: deno not found; yt-dlp needs a JavaScript runtime for YouTube")

    manual = [video_id_from(u) for u in args.add.split()]
    redownload = {
        u if u == "all" else video_id_from(u) for u in args.redownload.split()
    } or None
    if manual and args.feed not in feeds:
        sys.exit(f"Unknown feed '{args.feed}'. Known: {', '.join(feeds)}")

    start = time.time()
    with tempfile.TemporaryDirectory(prefix="yt2pod-") as t:
        tmp = Path(t)
        load_state(remote, tmp)  # wait until the remote is readable before locking it
        if not acquire_lock(remote, tmp):
            return
        total = 0
        try:
            state, files = load_state(remote, tmp)
            try:
                for feed in feeds.values():
                    log(f"[{feed.id}] {feed.title}")
                    total += sync_feed(
                        feed,
                        remote,
                        state,
                        tmp,
                        args.cookies,
                        manual if feed.id == args.feed else [],
                        redownload,
                        files,
                    )
            finally:
                save_state(remote, tmp, state)
        except BotBlocked as e:
            sys.exit(f"ERROR: {e}")
        finally:
            release_lock(remote)
    log(f"done: {total} new episode(s) in {time.time() - start:.0f}s")


if __name__ == "__main__":
    main()
