"""Mechanical prep step for the watch-video skill: given a video URL (YouTube,
or anything yt-dlp supports) or a local video file, produces a transcript and
a set of key frames for Claude to then read/view directly.

Why this is a script, not ad-hoc bash: downloading, caption extraction,
Whisper fallback, and scene-change frame extraction are the same mechanical
steps every single time -- bundling them means every invocation of this
skill gets the same reliable behavior instead of Claude re-deriving the
right yt-dlp/ffmpeg flags from scratch (and possibly getting them subtly
wrong) on each run.

Usage:
    python prepare_video.py <url-or-local-path> [--workdir DIR] [--max-frames N] [--scene-threshold F]

Prints one JSON object to stdout on success:
    {"workdir": "...", "title": "...", "duration_seconds": 123.4,
     "transcript_path": "...", "transcript_source": "youtube_captions" | "whisper",
     "frames": ["frame_0001.jpg", ...], "frame_count": N}
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_MAX_FRAMES = 50
DEFAULT_SCENE_THRESHOLD = 0.4
WHISPER_MODEL_SIZE = "small.en"  # good accuracy/speed balance for a one-off analysis, not a live conversation


def _is_url(value: str) -> bool:
    return value.startswith("http://") or value.startswith("https://")


def _run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def _run_checked(cmd, error_prefix: str, **kwargs):
    """Like _run, but raises with the tool's own stderr on a non-zero exit
    instead of letting the caller silently treat a failed run as empty
    output -- e.g. extract_frames() used to report 0 frames on an ffmpeg
    flag error with no indication anything had gone wrong."""
    result = _run(cmd, **kwargs)
    if result.returncode != 0:
        stderr_tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"{error_prefix} (exit {result.returncode}):\n{stderr_tail}")
    return result


def _check_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise RuntimeError(
            f"'{name}' not found on PATH. Install it and make sure it's reachable "
            f"from a plain terminal before retrying."
        )


def _vtt_to_text(vtt_path: Path) -> str:
    """Strips WebVTT timing/markup down to plain spoken text, de-duplicating
    the overlapping-cue repetition YouTube's auto-captions commonly have
    (each cue often repeats part of the previous one for a karaoke-style
    scroll effect)."""
    lines = vtt_path.read_text(encoding="utf-8", errors="replace").splitlines()
    seen = set()
    out = []
    for line in lines:
        line = line.strip()
        if not line or line == "WEBVTT" or "-->" in line or line.isdigit():
            continue
        line = re.sub(r"<[^>]+>", "", line)  # inline timing tags some auto-captions embed
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return " ".join(out)


def fetch_youtube_captions(url: str, workdir: Path) -> str | None:
    """Returns transcript text if yt-dlp found real captions (manual or
    auto-generated), else None -- caller should fall back to Whisper."""
    _run([
        "yt-dlp", "--write-auto-sub", "--write-sub", "--sub-lang", "en",
        "--skip-download", "--sub-format", "vtt",
        "-o", str(workdir / "%(id)s"), url,
    ])
    vtt_files = list(workdir.glob("*.vtt"))
    if not vtt_files:
        return None
    return _vtt_to_text(vtt_files[0])


def download_video(url: str, workdir: Path) -> Path:
    """Downloads at a capped resolution -- this is only used for frame
    extraction, not for playback quality, so there's no reason to pull a
    multi-GB 4K file for a 10-hour course video."""
    dest_template = str(workdir / "source.%(ext)s")
    result = _run([
        "yt-dlp", "-f", "bestvideo[height<=720]+bestaudio/best[height<=720]",
        "--merge-output-format", "mp4",
        "-o", dest_template, url,
    ])
    if result.returncode != 0:
        # YouTube's default web client increasingly blocks the actual byte
        # download behind SABR/PO-token enforcement (format resolution
        # succeeds, then the download itself 403s) -- confirmed live
        # 2026-08-15. The android client still serves pre-SABR formats as a
        # fallback, just at a lower capped quality (observed: format 18,
        # ~360p progressive) -- still legible for the on-screen text/code
        # this skill actually needs, even if not full quality.
        result = _run_checked([
            "yt-dlp", "--extractor-args", "youtube:player_client=android",
            "-f", "best[height<=720]",
            "--merge-output-format", "mp4",
            "-o", dest_template, url,
        ], "yt-dlp video download failed (default and android-client fallback)")
    candidates = list(workdir.glob("source.*"))
    if not candidates:
        raise RuntimeError("yt-dlp exited cleanly but produced no video file")
    return candidates[0]


def get_video_title(url_or_path: str) -> str:
    if _is_url(url_or_path):
        result = _run(["yt-dlp", "--print", "%(title)s", "--skip-download", url_or_path])
        title = result.stdout.strip()
        return title or url_or_path
    return Path(url_or_path).stem


def get_duration_seconds(video_path: Path) -> float:
    result = _run_checked([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
    ], "ffprobe duration check failed")
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def extract_audio(video_path: Path, workdir: Path) -> Path:
    audio_path = workdir / "audio.wav"
    _run_checked([
        "ffmpeg", "-y", "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        str(audio_path),
    ], "ffmpeg audio extraction failed")
    return audio_path


def transcribe_with_whisper(audio_path: Path) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "faster-whisper isn't installed. Run: pip install -r "
            f"{Path(__file__).resolve().parent / 'requirements.txt'}"
        ) from exc
    model = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(audio_path))
    return " ".join(segment.text.strip() for segment in segments)


def extract_frames(video_path: Path, workdir: Path, max_frames: int, scene_threshold: float) -> list:
    """Scene-change detection, not fixed-interval sampling -- a static
    slide held for 5 minutes produces one frame, a fast-cut demo produces
    several, so frame density tracks how much the video actually *shows*
    rather than how long it runs."""
    frames_dir = workdir / "frames"
    frames_dir.mkdir(exist_ok=True)
    _run_checked([
        "ffmpeg", "-y", "-i", str(video_path),
        "-vf", f"select='gt(scene,{scene_threshold})',format=yuvj420p", "-fps_mode", "vfr",
        "-frame_pts", "true", "-q:v", "3",
        str(frames_dir / "frame_%05d.jpg"),
    ], "ffmpeg scene-change frame extraction failed")
    frames = sorted(frames_dir.glob("frame_*.jpg"))

    if len(frames) > max_frames:
        # Keep evenly spaced frames from the detected set rather than the
        # first N -- a high-motion video shouldn't just lose its second half.
        step = len(frames) / max_frames
        keep_indices = {int(i * step) for i in range(max_frames)}
        for i, frame in enumerate(frames):
            if i not in keep_indices:
                frame.unlink()
        frames = sorted(frames_dir.glob("frame_*.jpg"))

    return [f.name for f in frames]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", help="Video URL or local file path")
    parser.add_argument("--workdir", default=None, help="Directory to write outputs to (default: a new temp dir)")
    parser.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES)
    parser.add_argument("--scene-threshold", type=float, default=DEFAULT_SCENE_THRESHOLD)
    args = parser.parse_args()

    _check_tool("ffmpeg")
    _check_tool("ffprobe")

    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="watch-video-"))
    workdir.mkdir(parents=True, exist_ok=True)

    title = get_video_title(args.source)
    transcript_source = None
    transcript_text = None

    if _is_url(args.source):
        _check_tool("yt-dlp")
        transcript_text = fetch_youtube_captions(args.source, workdir)
        if transcript_text:
            transcript_source = "youtube_captions"
        video_path = download_video(args.source, workdir)
    else:
        video_path = Path(args.source).resolve()
        if not video_path.is_file():
            raise RuntimeError(f"Local file not found: {video_path}")

    duration = get_duration_seconds(video_path)

    if transcript_text is None:
        audio_path = extract_audio(video_path, workdir)
        transcript_text = transcribe_with_whisper(audio_path)
        transcript_source = "whisper"

    transcript_path = workdir / "transcript.txt"
    transcript_path.write_text(transcript_text, encoding="utf-8")

    frames = extract_frames(video_path, workdir, args.max_frames, args.scene_threshold)

    # Reported in every run's output (not just mentioned in SKILL.md prose)
    # so cleanup is never a step that depends on remembering to bring it up --
    # the downloaded video is the bulk of this and can add up across runs.
    workdir_size_mb = round(sum(f.stat().st_size for f in workdir.rglob("*") if f.is_file()) / (1024 * 1024), 1)

    print(json.dumps({
        "workdir": str(workdir),
        "workdir_size_mb": workdir_size_mb,
        "title": title,
        "duration_seconds": round(duration, 1),
        "transcript_path": str(transcript_path),
        "transcript_source": transcript_source,
        "frames": frames,
        "frame_count": len(frames),
    }, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)
