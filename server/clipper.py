"""The clipper: look up a video link, then download it, trimmed to a time range."""

import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import imageio_ffmpeg
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, sanitize_filename


def _ffmpeg_on_path():
    """Vercel has no ffmpeg installed, so use the copy bundled with the imageio-ffmpeg package.

    yt-dlp looks for a program named "ffmpeg" on PATH before it trims, so link it in under
    that name.
    """
    if shutil.which("ffmpeg"):
        return
    folder = Path(tempfile.gettempdir(), "clipgrab-bin")
    folder.mkdir(exist_ok=True)
    # Always relink, as an old link may point at a deleted virtualenv. Renaming a new link into
    # place is atomic, so servers that start at the same time don't trip over each other.
    link = folder / f"ffmpeg-{os.getpid()}"
    link.unlink(missing_ok=True)
    link.symlink_to(imageio_ffmpeg.get_ffmpeg_exe())
    link.replace(folder / "ffmpeg")
    os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"


_ffmpeg_on_path()

# The platforms ClipGrab supports, by domain. Others (YouTube, Instagram, Reddit, …)
# block or demand a login from cloud servers, so they're refused up front.
SITES = {"x.com": "X", "twitter.com": "X", "twitch.tv": "Twitch", "streamable.com": "Streamable"}

OPTIONS = {
    # Only X posts, Twitch clips and Streamable videos. Without this, yt-dlp would follow a
    # link inside a tweet to any address, and accept live streams, hours-long VODs and Spaces.
    "allowed_extractors": ["twitter", "twitch:clips", "streamable"],
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "noplaylist": True,  # a link to one video of a post (…/video/2): take that one
    "playlist_items": "1",  # a post with several videos: take the first
    "cachedir": False,  # Vercel's filesystem is read-only outside /tmp
    # Single-file MP4s over HTTPS (all three sites offer them). X's other formats are
    # separate HLS audio and video streams, which yt-dlp can't trim from a mid-point.
    # fetch() narrows this down to a chosen height.
    "format": "b[protocol=https]",
    "max_filesize": 450 * 2**20,  # Vercel functions get 512 MB of /tmp
}


class ClipError(Exception):
    """An error with a message for the user and the HTTP status to send it with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def platform(url: str) -> str:
    """The supported platform a link belongs to, e.g. "X". Raises ClipError otherwise."""
    host = (urlsplit(url).hostname or "").lower()
    for domain, name in SITES.items():
        if host == domain or host.endswith("." + domain):
            return name
    raise ClipError("ClipGrab works with links from X, Twitch and Streamable.")


def probe(url: str) -> dict:
    """What's at a link, without downloading it: title, length, a playable preview and
    the qualities on offer (heights in pixels, best first)."""
    info = _run(url, {}, download=False)
    # Twitch also lists portrait copies of its clips, which fetch() never picks.
    files = {
        f["height"]: f["url"]
        for f in info["formats"]
        if f["protocol"] == "https"
        and f.get("height")
        and not f["format_id"].startswith("portrait")
    }
    heights = sorted(files, reverse=True)
    preview = next((h for h in heights if h <= 720), None)  # the best one up to 720p
    return {
        "platform": platform(url),
        "title": info.get("title"),
        "uploader": info.get("uploader"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "preview": files.get(preview) or info["url"],
        "qualities": heights,
    }


def fetch(url: str, start=None, end=None, height: int | None = None) -> tuple[Path, dict]:
    """Download the video into a new temp folder as MP4, trimmed to start/end (in seconds)
    and at most `height` pixels tall. Returns the file and yt-dlp's info about the video.
    The caller deletes the folder.
    """
    folder = Path(tempfile.mkdtemp(prefix="clipgrab-"))
    options = {"outtmpl": str(folder / "video.%(ext)s")}
    if height:
        options["format"] = f"{OPTIONS['format']}[height<={height}]/{OPTIONS['format']}"
    if start or end:
        options["download_ranges"] = lambda info, _: [_section(info, start or 0, end)]
    try:
        info = _run(url, options, download=True)
        file = next(folder.glob("video.*"), None)
        if not file:
            raise ClipError("No file came out of that. It may be over 450 MB.", 502)
        return file, info
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def filename(info: dict, extension: str) -> str:
    """A safe filename from the video's title, like "Some title.gif"."""
    title = sanitize_filename(info.get("title") or "")[:80].strip(" .")
    return f"{title or 'clip'}.{extension}"


def _section(info: dict, start: float, end: float | None) -> dict:
    if start >= (info.get("duration") or float("inf")):
        raise ClipError("The start time is past the end of the video.")
    return {"start_time": start, "end_time": end or float("inf")}  # yt-dlp stops at the real end


def _run(url: str, options: dict, download: bool) -> dict:
    platform(url)
    try:
        with YoutubeDL({**OPTIONS, **options}) as ydl:
            info = ydl.extract_info(url, download=download)
    except DownloadError as error:
        raise _explain(str(error)) from None
    # A post with several videos comes back as a playlist; use its first entry.
    return next((entry for entry in info.get("entries") or [] if entry), info)


# (pattern in yt-dlp's error, message for the user, HTTP status), checked in order
ERRORS = [
    (r"no suitable extractor|requested format is not available",
     "There's no clip at that link. Use an X post, a Twitch clip or a Streamable video.", 400),
    (r"no video could be found|no video formats", "There's no video in that post.", 404),
    (r"\b404\b|not found|(?<!service )unavailable|does not exist|removed|suspended",
     "That video doesn't exist anymore, or the account is private.", 404),
    (r"log ?in|sign in|cookies|private|protected",
     "That video is only visible to logged-in users.", 403),
]  # fmt: skip


def _explain(raw: str) -> ClipError:
    """Turn a raw yt-dlp error into a short message (yt-dlp already logs the full one)."""
    for pattern, message, status in ERRORS:
        if re.search(pattern, raw, re.I):
            return ClipError(message, status)
    return ClipError("Couldn't download that video. Check the link and try again.", 502)
