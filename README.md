# watch-video

A Claude Code plugin that analyzes a video's actual *visual* content, not just its transcript.

## Why

A transcript alone misses everything a video *shows*: code typed on screen, a diagram drawn mid-explanation, a UI being clicked through, a slide's actual layout. This skill closes that gap by extracting the frames where the video's content genuinely changes, then reading the transcript and viewing those frames together — the same way a person actually watches something, not just listens to it.

## What it does

- Works on YouTube videos, Zoom/Loom recordings, or any local video file.
- Pulls real captions first when they exist (instant, free); falls back to local Whisper transcription only when a video genuinely has none.
- Extracts key frames via **scene-change detection**, not a fixed timer — a static slide held for five minutes produces one frame, a fast-cut demo produces several. A 10-hour course doesn't get one frame every 6 minutes regardless of what's actually on screen. The frame budget scales with length (more headroom for longer videos), and a nearly-static talking-head clip still gets a sparse uniform sample so there's always something to look at.
- The transcript is **timestamped** (`[M:SS]` per line), so the analysis can cite exact moments and line frames up with what's being said.
- **Section mode** (`--start` / `--end`): analyze just one part of a long video — frames are sampled densely within the window and the transcript trimmed to it, so a targeted question doesn't cost a full-video pass.
- Reads the transcript and views the extracted frames together to produce a structured analysis, calling out visual findings (on-screen code, diagrams, UI state) that a transcript-only summary would have missed entirely.
- Can optionally save the analysis as a new note into an Obsidian vault, if you keep one — always asks first, checks the vault's own existing frontmatter/style conventions before writing, never writes automatically. If you don't use a vault, this simply never comes up.

## Installation

```bash
claude plugin marketplace add <this-repo>
claude plugin install watch-video@<marketplace-name>
```

Or for local testing without publishing:

```bash
cc --plugin-dir /path/to/watch-video-plugin
```

## Prerequisites

- `ffmpeg`/`ffprobe` on PATH (used for frame extraction and video probing).
- **Python 3.10+** (the script uses newer type-hint syntax that fails on 3.8/3.9).
- The skill's own dependencies, installed once into a **virtual environment** rather than your global Python — this keeps `yt-dlp`/`faster-whisper` (and their own dependency trees) from colliding with unrelated packages already on your system:
  ```bash
  python -m venv skills/watch-video/.venv

  # Windows
  skills/watch-video/.venv/Scripts/pip install -r skills/watch-video/scripts/requirements.txt

  # macOS/Linux
  skills/watch-video/.venv/bin/pip install -r skills/watch-video/scripts/requirements.txt
  ```
  Claude Code runs the script with plain `python` per `SKILL.md`, so either activate this venv before starting a session, or point your `PATH` at it — whichever fits how you normally manage Python environments. (`yt-dlp` handles download + captions, `faster-whisper` is the fallback-transcription path — both installed standalone so this skill stays runnable independent of any other project's Python environment.)

## Usage

Just share a video link or local file path and ask Claude to watch/analyze/summarize it — the skill triggers automatically on phrases like "watch this video", "analyze this course", "what's in this Zoom recording", or any video-review request. No slash command needed.

If you have something specific you want answered ("what does he say about pricing", "how did he structure the database"), say so — the analysis will answer it directly rather than burying it in a generic summary. If you know roughly where in a long video the relevant part is ("the demo around 40 minutes in"), mention that too — the skill can focus on just that window instead of processing the whole thing.

## Credits

Built collaboratively by Mike Simon (real-world use cases, testing, and fixes like the YouTube SABR/anti-bot retry logic) and Claude (implementation).
