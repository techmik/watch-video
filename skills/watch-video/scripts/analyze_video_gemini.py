#!/usr/bin/env python3
"""Fast path for the watch-video skill: hand a public YouTube URL straight to
Gemini's agentic video understanding (processing="agentic") and let the model
navigate the timeline itself -- no download, no ffmpeg, no Whisper.

Agentic mode is far more token-efficient than the default 1-FPS static pass and
is supported on gemini-4-hydrogen (on Google's agentic-video model list). Billed
per token on your own API key. Gemini does the watching; Claude still writes
the final report from what comes back.

Needs GEMINI_API_KEY. Use a paid (billing-enabled) key: on Google's unpaid tier
your prompts and responses may be used to improve Google's products and read by
human reviewers, and YouTube input is capped at 8 hours a day.

Optional: set WATCH_VIDEO_CALL_LOG to a file path to append one token-usage line
per call there. Off by default.

Falls back to prepare_video.py (the full download + scene-detection pipeline)
whenever this can't apply: a non-YouTube URL, a local file, an API failure or
quota block, or a video whose visual content is dense enough that Claude should
read the real frames. On any such case this exits non-zero with a one-line
reason on stderr so SKILL.md knows to switch paths.

Usage:
    python analyze_video_gemini.py <youtube-url> [--focus "question or time range"]

Prints one JSON object to stdout on success:
    {"source": "gemini_agentic", "model": "...", "url": "...",
     "analysis": "<markdown text: TITLE line, Overview, Key concepts,
                   Visual findings, Focus answer>",
     "usage": {"input_tokens": N, "output_tokens": N, "thought_tokens": N,
               "total_tokens": N},
     "metadata": {"title", "channel", "upload_date", "duration", "description"}
                 or {"error": "..."}}

`metadata` comes from yt-dlp (no download) and is the ground truth Claude
checks Gemini's draft against: names vs title/description, on-screen dates vs
upload_date (Gemini has misheard names, invented facts, and misread years on
date cards). Best-effort: a yt-dlp failure never fails the fast path.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.request

# Windows consoles default to cp1252; force UTF-8 so Gemini's arrows/em-dashes
# don't crash the print with UnicodeEncodeError.
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

MODEL = "gemini-4-hydrogen"  # beat gemini-3.8-flash in an A/B: faster, fewer tokens, fewer errors
URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
TIMEOUT_S = 600  # agentic processing of a long lecture can take minutes

# Opt-in usage log: one line per call, only when WATCH_VIDEO_CALL_LOG is set.
_log_env = os.environ.get("WATCH_VIDEO_CALL_LOG", "").strip()
CALL_LOG = pathlib.Path(_log_env).expanduser() if _log_env else None

_YOUTUBE_RE = re.compile(
    r"^https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?|live/|shorts/)|youtu\.be/)",
    re.IGNORECASE,
)

PROMPT = """You are the "watching" step of a video-analysis pipeline. Watch this \
video and report what a transcript alone would miss. Use the agentic tools to \
inspect the parts that matter -- on-screen code, diagrams, slides, UI state, \
demos -- not just the narration.

Return GitHub-flavored markdown with exactly these sections, in this order:

TITLE: <the video's title, on the first line, prefixed literally with "TITLE: ">

## Overview
One or two sentences on what the video actually is and covers.

## Key concepts
The substantive content, as bullets. Cite timestamps as [M:SS] or [H:MM:SS].

## Visual findings
What is shown on screen that is NOT said aloud -- code, diagrams, slide text, \
UI, chart values, demo results -- each with a timestamp. If the video is a \
talking head with nothing notable on screen, say exactly that and nothing more.

## Focus answer
{focus_block}
"""

FOCUS_DEFAULT = "No specific focus was given -- omit this section entirely."


def log_call(url, usage):
    """Best-effort accounting line -- never let logging break the analysis."""
    if CALL_LOG is None:
        return
    try:
        u = usage or {}
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = (
            f"[{ts}] video={url} "
            f"prompt_tok={u.get('input_tokens', '?')} "
            f"output_tok={u.get('output_tokens', '?')} "
            f"thought_tok={u.get('thought_tokens', '?')} "
            f"total_tok={u.get('total_tokens', '?')} model={MODEL}\n"
        )
        with CALL_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _extract_output(result):
    """The interactions API returns a `steps` list; the answer is the step with
    type == "model_output", whose `content` is a list of {type,text} parts."""
    for step in result.get("steps", []):
        if step.get("type") == "model_output":
            parts = step.get("content", []) or []
            text = "\n".join(
                p.get("text", "") for p in parts if p.get("type") == "text"
            ).strip()
            if text:
                return text
    return None


def _normalize_usage(raw):
    u = raw or {}
    return {
        "input_tokens": u.get("total_input_tokens"),
        "output_tokens": u.get("total_output_tokens"),
        "thought_tokens": u.get("total_thought_tokens"),
        "total_tokens": u.get("total_tokens"),
    }


DESCRIPTION_MAX = 4000  # long descriptions are mostly link dumps


def fetch_metadata(url):
    """yt-dlp metadata for verification (no download). Never raises."""
    try:
        proc = subprocess.run(
            ["yt-dlp", "--dump-single-json", "--skip-download", "--no-playlist",
             "--no-warnings", url],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": f"yt-dlp unavailable or timed out ({type(e).__name__})"}
    if proc.returncode != 0:
        return {"error": f"yt-dlp exited {proc.returncode}: {proc.stderr.strip()[:200]}"}
    try:
        info = json.loads(proc.stdout)
    except ValueError:
        return {"error": "yt-dlp returned non-JSON"}
    d = info.get("upload_date") or ""
    upload = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else (d or None)
    desc = info.get("description") or ""
    if len(desc) > DESCRIPTION_MAX:
        desc = desc[:DESCRIPTION_MAX] + " [...truncated]"
    return {
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "upload_date": upload,
        "duration": info.get("duration_string"),
        "description": desc,
    }


def fail(msg):
    """Exit non-zero with a reason -- SKILL.md reads this as 'use the fallback'."""
    print(f"FALLBACK: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Analyze a public YouTube video via Gemini agentic video understanding"
    )
    parser.add_argument("url", help="Public YouTube URL")
    parser.add_argument("--focus", default=None,
                        help="A specific question, or a rough time range to concentrate on")
    args = parser.parse_args()

    if not _YOUTUBE_RE.match(args.url.strip()):
        fail(f"not a recognized public YouTube URL: {args.url!r} -- run prepare_video.py instead")

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        fail("GEMINI_API_KEY is not set -- run prepare_video.py instead")

    focus_block = (
        f"Answer this directly and up front: {args.focus}"
        if args.focus else FOCUS_DEFAULT
    )
    prompt = PROMPT.format(focus_block=focus_block)

    body = {
        "model": MODEL,
        # Interactions API stores every call by default (visible in AI Studio ->
        # Logs and Datasets). We don't need server-side retention -- and some
        # analyses touch sensitive topics -- so opt out per call.
        "store": False,
        "input": [
            {"type": "text", "text": prompt},
            {"type": "video", "uri": args.url.strip(), "processing": "agentic"},
        ],
    }

    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        # 403/429 are usually quota/tier limits (e.g. free-tier 8h/day of YouTube);
        # all are recoverable by falling back to the download pipeline.
        fail(f"Gemini API returned {e.code}: {detail} -- run prepare_video.py instead")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        fail(f"could not reach the Gemini API ({type(e).__name__}: {e}) -- run prepare_video.py instead")

    try:
        result = json.loads(raw)
    except ValueError:
        fail(f"Gemini returned non-JSON: {raw[:300]} -- run prepare_video.py instead")

    if result.get("status") and result["status"] != "completed":
        fail(f"interaction did not complete (status={result['status']!r}) -- run prepare_video.py instead")

    analysis = _extract_output(result)
    if not analysis:
        fail(f"no model output in response: {json.dumps(result)[:300]} -- run prepare_video.py instead")

    usage = _normalize_usage(result.get("usage"))
    log_call(args.url.strip(), usage)

    print(json.dumps({
        "source": "gemini_agentic",
        "model": MODEL,
        "url": args.url.strip(),
        "analysis": analysis,
        "usage": usage,
        "metadata": fetch_metadata(args.url.strip()),
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
