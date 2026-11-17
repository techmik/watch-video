# watch-video

A Claude Code plugin that analyzes a video's actual *visual* content, not just its transcript.

## Why

A transcript alone misses everything a video *shows*: code typed on screen, a diagram drawn mid-explanation, a UI being clicked through, a slide's actual layout. This skill closes that gap by looking at the video itself, not just listening to it.

## What it does

- Works on YouTube videos, Zoom/Loom recordings, or any local video file.
- **Two ways to watch:**
  - **Fast path (optional, public YouTube only):** if you set a Gemini API key, the video goes straight to Gemini's agentic video understanding, which moves through the timeline itself and zooms into the parts that matter. No download, no ffmpeg, no Whisper. Claude then checks Gemini's draft against the video's own title, channel, upload date and description before writing the analysis, because Gemini can mishear names and misread dates.
  - **Frame path (always available):** downloads the video at 720p, extracts key frames via **scene-change detection** (a static slide held for five minutes gives one frame, a fast-cut demo gives several), and Claude reads the transcript and views the frames itself. Used for local files, other sites, when there's no Gemini key, or when the on-screen detail matters enough that Claude should see the real pixels.
- Pulls real captions first when they exist; falls back to local Whisper transcription only when a video has none. Whisper uses an NVIDIA GPU when there is one and the CPU otherwise.
- The transcript is **timestamped** (`[M:SS]` per line), so the analysis can cite exact moments.
- **Section mode** (`--start` / `--end`): analyze just one part of a long video.
- Calls out visual findings (on-screen code, diagrams, UI state) separately from what was said.
- Can save the analysis as a note in your notes vault if you keep one. Always asks first, follows your vault's own conventions, never writes automatically.

## Installation

In Claude Code:

```
/plugin marketplace add techmik/watch-video
/plugin install watch-video@watch-video
```

Or for local testing without installing:

```bash
claude --plugin-dir /path/to/watch-video-plugin
```

## Prerequisites

- `ffmpeg`/`ffprobe` on PATH (frame path).
- **Python 3.10+**.
- The frame path's Python dependencies, installed once into a **virtual environment** rather than your global Python:
  ```bash
  python -m venv skills/watch-video/.venv

  # Windows
  skills/watch-video/.venv/Scripts/pip install -r skills/watch-video/scripts/requirements.txt

  # macOS/Linux
  skills/watch-video/.venv/bin/pip install -r skills/watch-video/scripts/requirements.txt
  ```
  Claude Code runs the scripts with plain `python`, so either activate this venv before starting a session or put it on your `PATH`. On Windows this also installs NVIDIA's CUDA runtime wheels so Whisper can use the GPU; they're harmless without one.

### Optional: the Gemini fast path

- Set `GEMINI_API_KEY` in your environment to a **paid (billing-enabled)** Gemini API key. Under Google's Gemini API terms, content sent on the unpaid tier may be used to improve Google's products and read by human reviewers, and the unpaid tier caps YouTube input at 8 hours a day. The paid tier has neither.
- Each video is billed per token on your key. Requests are sent with `store: false`, so the interaction isn't saved to your AI Studio logs (Google's own short-term abuse-monitoring logging still applies).
- No key set: the skill simply uses the frame path.
- Optional: set `WATCH_VIDEO_CALL_LOG` to a file path to log each call's token counts there.

## Usage

Share a video link or local file path and ask Claude to watch/analyze/summarize it. The skill triggers on phrases like "watch this video", "analyze this course", "what's in this Zoom recording". No slash command needed.

If you want something specific answered ("what does he say about pricing"), say so: the analysis answers it up front. If you know roughly where in a long video the relevant part is ("the demo around 40 minutes in"), mention that too.

## Credits

Built by techmik (real-world use, testing, and fixes like the YouTube SABR/anti-bot retry logic) and Claude (implementation).
