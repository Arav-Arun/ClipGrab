"""Export presets: turn a downloaded MP4 clip into a GIF, an MP3, a small MP4 or a 9:16 MP4.

Each preset is one ffmpeg command. Presets that re-encode the video are limited to short
clips, so they finish inside Vercel's time limit.
"""

import re
import subprocess
import sys
from pathlib import Path

from .clipper import ClipError

MAX_SECONDS = 60  # longest clip a re-encoding preset accepts
SMALL_BYTES = 10 * 2**20  # "Small" targets Discord's and WhatsApp's 10 MB limits
AUDIO_KBPS = 96


def _gif(seconds: float) -> list[str]:
    # Two passes over the frames in one filter: build a 256-colour palette from the clip,
    # then map every frame onto it. That gives far cleaner colours than ffmpeg's default.
    return [
        "-an",
        "-vf",
        "fps=12,scale='min(480,iw)':-2:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse",
    ]


def _mp3(seconds: float) -> list[str]:
    return ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]


def _small(seconds: float) -> list[str]:
    # Pick the video bitrate that makes the whole file land just under the target size.
    total_kbps = SMALL_BYTES * 8 / 1000 / seconds * 0.95  # 5% headroom for the container
    video_kbps = int(total_kbps - AUDIO_KBPS)
    return [
        "-vf", "scale=-2:'trunc(min(720,ih)/2)*2'",
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart",
    ]  # fmt: skip


def _vertical(seconds: float) -> list[str]:
    # Keep the centre of the frame at 9:16, the shape Reels, Shorts and TikTok use.
    # x264 needs even sizes, hence trunc().
    return [
        "-vf", "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale=-2:'trunc(min(1280,ih)/2)*2'",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart",
    ]  # fmt: skip


# name: (file extension, MIME type, ffmpeg arguments for a clip of that many seconds)
PRESETS = {
    "mp4": ("mp4", "video/mp4", None),  # the download as it is, no re-encoding
    "gif": ("gif", "image/gif", _gif),
    "mp3": ("mp3", "audio/mpeg", _mp3),
    "small": ("mp4", "video/mp4", _small),
    "vertical": ("mp4", "video/mp4", _vertical),
}


def _ffmpeg(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-nostdin", *arguments], capture_output=True, text=True)


def _length(clip: Path) -> float:
    """The clip's length in seconds, from the details ffmpeg prints about a file."""
    details = _ffmpeg("-i", str(clip)).stderr
    hours, minutes, seconds = re.search(r"Duration: (\d+):(\d+):([\d.]+)", details).groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def export(clip: Path, preset: str) -> Path:
    """Convert the clip with a preset. Returns the new file, next to the original."""
    extension, _, arguments = PRESETS[preset]
    if arguments is None or (preset == "small" and clip.stat().st_size <= SMALL_BYTES):
        return clip  # plain MP4, or a clip that's already small enough
    seconds = _length(clip)
    if preset != "mp3" and seconds > MAX_SECONDS + 1:  # cuts can run a few frames over
        raise ClipError(f"GIF, Small and 9:16 work on clips up to {MAX_SECONDS} seconds.")
    output = clip.with_name(f"export.{extension}")
    options = [*arguments(seconds), "-y", str(output)]
    result = _ffmpeg("-loglevel", "error", "-i", str(clip), *options)
    if "Invalid color" in result.stderr:
        # Some X videos carry a colour tag that ffmpeg refuses. Clear it and try again.
        # (ffmpeg 7.0, on Vercel, says "Invalid color range" where 7.1 says "color space".)
        untagged = clip.with_name("untagged.mp4")
        _ffmpeg("-i", str(clip), "-c", "copy", "-bsf:v", "h264_metadata=matrix_coefficients=2",
                str(untagged))  # fmt: skip
        result = _ffmpeg("-loglevel", "error", "-i", str(untagged), *options)
    if result.returncode != 0:
        if "does not contain any stream" in result.stderr:  # an MP3 of a silent video
            raise ClipError("That video has no sound.")
        print(result.stderr, file=sys.stderr)
        raise ClipError("Converting the clip failed. Try a shorter clip or plain MP4.", 500)
    return output
