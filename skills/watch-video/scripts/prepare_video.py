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
    python prepare_video.py <url-or-local-path> [--workdir DIR] [--max-frames N]
        [--scene-threshold F] [--start T] [--end T]

    --start / --end : analyze only a section (formats: SS, MM:SS, HH:MM:SS).
        Frames are sampled densely within the window and the transcript is
        trimmed to it -- for answering a specific question about one part of
        a long video without paying for the whole thing.

Prints one JSON object to stdout on success:
    {"workdir": "...", "title": "...", "duration_seconds": 123.4,
     "transcript_path": "...", "transcript_source": "youtube_captions" | "whisper",
     "frames": ["frame_00001.jpg", ...], "frame_count": N,
     "section": null | {"start_seconds": 60.0, "end_seconds": 180.0},
     "max_frames_used": 50}

Transcript lines are prefixed with a `[MM:SS]` (or `[H:MM:SS]` past an hour)
timestamp so the analysis can cite exact moments and correlate frames to what
is being said.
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
# In section mode the viewer is focused on one part, so catch more of what
# changes there -- a lower threshold plus uniform backfill below.
SECTION_SCENE_THRESHOLD = 0.15
SECTION_MIN_FRAMES = 8  # if scene detection finds fewer than this in the window, backfill uniformly
WHISPER_MODEL_SIZE = "small.en"  # good accuracy/speed balance for a one-off analysis, not a live conversation


def _fmt_ts(seconds: float) -> str:
    """Compact timestamp: M:SS or MM:SS under an hour, H:MM:SS past it."""
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _parse_ts(value: str) -> float:
    """Accepts SS, MM:SS, HH:MM:SS (optionally with a .mmm fraction)."""
    parts = value.strip().split(":")
    try:
        parts = [float(p) for p in parts]
    except ValueError as exc:
        raise RuntimeError(f"Could not parse timestamp: {value!r}") from exc
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise RuntimeError(f"Could not parse timestamp: {value!r}")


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


_VTT_CUE_TIME_RE = re.compile(
    r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})[.,](?P<ms>\d{1,3})\s*-->"
)


def _vtt_to_timestamped_text(vtt_path: Path) -> str:
    """Strips WebVTT timing/markup down to spoken text, keeping the start
    time of each cue as a `[M:SS]` prefix, and de-duplicating the
    overlapping-cue repetition YouTube's auto-captions commonly have (each
    cue repeats part of the previous one for a karaoke-style scroll effect).
    Only genuinely new text in a cue is emitted, prefixed with that cue's
    start time."""
    raw = vtt_path.read_text(encoding="utf-8", errors="replace").splitlines()
    # Collapse a repeat ONLY when it appears in the immediately preceding cue and
    # that cue started within OVERLAP_MAX_GAP seconds -- that is precisely the
    # shape of YouTube's karaoke-scroll overlap, where consecutive cues a second
    # or two apart restate part of the previous line.
    #
    # The original used one `seen` set spanning the whole file, so any line
    # repeated anywhere later was silently dropped: an instructor saying "let's
    # run the tests" at 0:01, 1:40 and 2:55 collapsed to a single entry and the
    # later timestamps vanished from a transcript whose entire value is citing
    # exact moments. A first fix using a fixed 3-line window was ALSO wrong --
    # the window is consumed by unique lines, not elapsed time, so with only two
    # distinct lines seen the first never aged out. Time-gated adjacency is what
    # actually distinguishes the two cases. Fixed 2026-09-03.
    OVERLAP_MAX_GAP = 10.0
    prev_lines: set[str] = set()
    prev_cue_start: float | None = None
    cur_lines: list[str] = []
    out: list[str] = []
    cue_start: float | None = None
    for line in raw:
        line = line.strip()
        if not line or line == "WEBVTT":
            continue
        m = _VTT_CUE_TIME_RE.match(line)
        if m:
            # Roll the current cue's lines into "previous" before starting the
            # next one, so adjacency is measured per cue rather than per line.
            if cur_lines or cue_start is not None:
                prev_lines = set(cur_lines)
                prev_cue_start = cue_start
                cur_lines = []
            cue_start = (
                int(m["h"]) * 3600 + int(m["m"]) * 60 + int(m["s"])
                + int(m["ms"].ljust(3, "0")) / 1000
            )
            continue
        if line.isdigit() or line.startswith("NOTE"):
            continue
        if re.match(r"^(Kind|Language|Style|Region):", line):  # VTT header metadata
            continue
        text = re.sub(r"<[^>]+>", "", line).strip()  # inline karaoke timing tags
        if not text:
            continue
        if text in cur_lines:
            continue  # same line twice inside one cue -- always noise
        adjacent_overlap = (
            text in prev_lines
            and cue_start is not None
            and prev_cue_start is not None
            and (cue_start - prev_cue_start) <= OVERLAP_MAX_GAP
        )
        if adjacent_overlap:
            continue
        cur_lines.append(text)
        ts = _fmt_ts(cue_start) if cue_start is not None else "0:00"
        out.append(f"[{ts}] {text}")
    return "\n".join(out)


def fetch_youtube_captions(url: str, workdir: Path) -> str | None:
    """Returns timestamped transcript text if yt-dlp found real captions
    (manual or auto-generated), else None -- caller falls back to Whisper."""
    _run([
        "yt-dlp", "--write-auto-sub", "--write-sub", "--sub-lang", "en",
        "--skip-download", "--sub-format", "vtt",
        "-o", str(workdir / "%(id)s"), url,
    ])
    vtt_files = list(workdir.glob("*.vtt"))
    if not vtt_files:
        return None
    return _vtt_to_timestamped_text(vtt_files[0])


def _filter_transcript_to_window(transcript: str, start: float, end: float) -> str:
    """Keeps only `[ts] ...` lines whose timestamp falls in [start, end].
    Lines with an unparseable prefix are kept (better to over-include than
    silently drop content)."""
    kept: list[str] = []
    prefix_re = re.compile(r"^\[(?P<ts>[\d:]+)\]\s")
    for line in transcript.splitlines():
        m = prefix_re.match(line)
        if not m:
            kept.append(line)
            continue
        try:
            t = _parse_ts(m["ts"])
        except RuntimeError:
            kept.append(line)
            continue
        if start <= t <= end:
            kept.append(line)
    return "\n".join(kept)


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


def _add_nvidia_dll_dirs() -> None:
    """The pip nvidia-cublas/cudnn/cuda-runtime wheels put their DLLs under
    site-packages/nvidia/<pkg>/bin, which Windows doesn't search. CTranslate2
    falls back to the PATH env var, so prepend them there."""
    if sys.platform != "win32":
        return
    import importlib.util
    import os
    dirs = []
    for pkg in ("cublas", "cudnn", "cuda_runtime"):
        try:
            spec = importlib.util.find_spec(f"nvidia.{pkg}")
        except ModuleNotFoundError:
            return
        if spec and spec.submodule_search_locations:
            bin_dir = os.path.join(spec.submodule_search_locations[0], "bin")
            if os.path.isdir(bin_dir):
                dirs.append(bin_dir)
    if dirs:
        os.environ["PATH"] = os.pathsep.join(dirs) + os.pathsep + os.environ["PATH"]


def _load_whisper(WhisperModel):
    """GPU first (float16), CPU int8 if CUDA can't actually run. A CUDA model
    constructs fine without its DLLs and only fails at first inference, so a
    short silent clip proves the device before the real transcript."""
    _add_nvidia_dll_dirs()
    try:
        import numpy as np
        model = WhisperModel(WHISPER_MODEL_SIZE, device="cuda", compute_type="float16")
        segments, _ = model.transcribe(np.zeros(1600, dtype=np.float32))
        list(segments)
        print("Whisper: running on the GPU (CUDA).", file=sys.stderr)
        return model
    except Exception as exc:
        print(f"Whisper: GPU unavailable ({type(exc).__name__}: {exc}); using the CPU.",
              file=sys.stderr)
        return WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")


def transcribe_with_whisper(audio_path: Path) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "faster-whisper isn't installed. Run: pip install -r "
            f"{Path(__file__).resolve().parent / 'requirements.txt'}"
        ) from exc
    model = _load_whisper(WhisperModel)
    segments, _ = model.transcribe(str(audio_path))
    lines = []
    for seg in segments:
        text = seg.text.strip()
        if text:
            lines.append(f"[{_fmt_ts(seg.start)}] {text}")
    return "\n".join(lines)


def _duration_scaled_cap(duration: float) -> int:
    """Content-driven scene detection still decides *which* frames; this only
    raises the ceiling before the evenly-spaced subset kicks in, so a
    multi-hour video isn't squeezed into the same 50 frames as a 10-minute
    one. Applied only when --max-frames isn't given explicitly."""
    if duration <= 20 * 60:
        return 50
    if duration <= 60 * 60:
        return 80
    return 120


def extract_frames(
    video_path: Path,
    workdir: Path,
    max_frames: int,
    scene_threshold: float,
    start: float | None = None,
    end: float | None = None,
) -> list:
    """Scene-change detection, not fixed-interval sampling -- a static
    slide held for 5 minutes produces one frame, a fast-cut demo produces
    several, so frame density tracks how much the video actually *shows*
    rather than how long it runs.

    In section mode (start/end set) the window is sampled with a lower scene
    threshold and, if scene detection comes back sparse, backfilled with
    evenly-spaced frames -- the viewer asked about that part specifically."""
    frames_dir = workdir / "frames"
    frames_dir.mkdir(exist_ok=True)
    section = start is not None or end is not None

    seek_args = []
    if start is not None:
        seek_args += ["-ss", f"{start}"]
    if end is not None:
        seek_args += ["-to", f"{end}"]
    # -copyts keeps the presentation timestamps absolute so -frame_pts names
    # frames by their real position in the video, not their offset in the clip.
    copyts = ["-copyts"] if section else []
    thr = SECTION_SCENE_THRESHOLD if section else scene_threshold

    def _num(p: Path) -> int:
        m = re.search(r"(\d+)", p.stem)
        return int(m.group(1)) if m else 0

    _run_checked([
        "ffmpeg", "-y", *seek_args, "-i", str(video_path), *copyts,
        "-vf", f"select='gt(scene,{thr})',format=yuvj420p", "-fps_mode", "vfr",
        "-frame_pts", "true", "-q:v", "3",
        str(frames_dir / "s_%08d.jpg"),
    ], "ffmpeg scene-change frame extraction failed")
    frames = sorted(frames_dir.glob("s_*.jpg"), key=_num)

    if not section and len(frames) < 3:
        # A talking-head clip with no real cuts can yield 0 scene frames,
        # leaving nothing to even confirm "nothing visual here". Grab a
        # sparse uniform set (one every 20s) so there's always something.
        _run_checked([
            "ffmpeg", "-y", "-i", str(video_path),
            "-vf", "fps=1/20,format=yuvj420p", "-frame_pts", "true", "-q:v", "3",
            str(frames_dir / "s_%08d.jpg"),
        ], "ffmpeg uniform-sample fallback frame extraction failed")
        frames = sorted(frames_dir.glob("s_*.jpg"), key=_num)

    if section and len(frames) < SECTION_MIN_FRAMES and end is not None:
        # Scene detection came back sparse for a section the viewer asked
        # about specifically -- replace it with an evenly-spaced pass so a
        # visually static stretch still yields something to look at. One pass,
        # one naming scheme, so the final order stays chronological.
        for f in frames:
            f.unlink()
        span = max(1.0, end - (start or 0.0))
        fps = max(SECTION_MIN_FRAMES, min(30, span // 3)) / span
        _run_checked([
            "ffmpeg", "-y", *seek_args, "-i", str(video_path), *copyts,
            "-vf", f"fps={fps:.5f},format=yuvj420p",
            "-frame_pts", "true", "-q:v", "3",
            str(frames_dir / "s_%08d.jpg"),
        ], "ffmpeg section uniform-sample frame extraction failed")
        frames = sorted(frames_dir.glob("s_*.jpg"), key=_num)

    if len(frames) > max_frames:
        # Keep evenly spaced frames from the detected set rather than the
        # first N -- a high-motion video shouldn't just lose its second half.
        step = len(frames) / max_frames
        keep_indices = {int(i * step) for i in range(max_frames)}
        for i, frame in enumerate(frames):
            if i not in keep_indices:
                frame.unlink()
        frames = sorted(frames_dir.glob("s_*.jpg"), key=_num)

    # Renumber to clean, chronological frame_NNNNN.jpg
    final = []
    for i, f in enumerate(frames, 1):
        target = frames_dir / f"frame_{i:05d}.jpg"
        f.rename(target)
        final.append(target.name)
    return final


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", help="Video URL or local file path")
    parser.add_argument("--workdir", default=None, help="Directory to write outputs to (default: a new temp dir)")
    parser.add_argument("--max-frames", type=int, default=None,
                        help="Frame cap (default: scales with duration -- 50 / 80 / 120)")
    parser.add_argument("--scene-threshold", type=float, default=DEFAULT_SCENE_THRESHOLD)
    parser.add_argument("--start", default=None, help="Section start (SS, MM:SS, or HH:MM:SS)")
    parser.add_argument("--end", default=None, help="Section end (SS, MM:SS, or HH:MM:SS)")
    args = parser.parse_args()

    _check_tool("ffmpeg")
    _check_tool("ffprobe")

    win_start = _parse_ts(args.start) if args.start is not None else None
    win_end = _parse_ts(args.end) if args.end is not None else None
    if win_start is not None and win_end is not None and win_end <= win_start:
        raise RuntimeError(f"--end ({win_end}s) must be after --start ({win_start}s)")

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
    if win_end is None and (win_start is not None) and duration:
        win_end = duration

    if transcript_text is None:
        audio_path = extract_audio(video_path, workdir)
        transcript_text = transcribe_with_whisper(audio_path)
        transcript_source = "whisper"

    if win_start is not None:
        transcript_text = _filter_transcript_to_window(
            transcript_text, win_start, win_end if win_end is not None else duration or 1e12
        )

    transcript_path = workdir / "transcript.txt"
    transcript_path.write_text(transcript_text, encoding="utf-8")

    max_frames = args.max_frames if args.max_frames is not None else _duration_scaled_cap(duration)
    frames = extract_frames(
        video_path, workdir, max_frames, args.scene_threshold,
        start=win_start, end=win_end,
    )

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
        "section": (
            {"start_seconds": round(win_start, 1),
             "end_seconds": round(win_end, 1) if win_end is not None else None}
            if win_start is not None else None
        ),
        "max_frames_used": max_frames,
    }, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)
