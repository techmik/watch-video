---
name: watch-video
description: Analyzes a video's actual VISUAL content -- on-screen code, diagrams, slides, UI demos -- not just its transcript, for YouTube videos, Zoom/Loom recordings, or any local video file. Downloads captions when available (or transcribes with Whisper as a fallback), extracts key frames via scene-change detection (so a 10-hour video gets frames proportional to how much it visually changes, not on a fixed timer), then reads the transcript and views the frames together to produce a structured analysis. Optionally saves the analysis into the Obsidian vault as a new note (always asks first, never writes automatically). Use this whenever the user shares a video link or file and wants it analyzed, reviewed, or summarized with attention to what's actually shown on screen, not just what's said -- trigger for phrases like "watch this video", "analyze this course/tutorial", "what's in this Zoom recording", "check out this Loom", or any video-review request where visual content (code, diagrams, demos, slides) plausibly matters, even if the user doesn't explicitly ask about visuals.
---

# Watch Video

A transcript alone misses everything a video *shows*: code typed on screen, a diagram drawn mid-explanation, a UI being clicked through, a slide's actual layout. This skill closes that gap by extracting the frames where the video's content genuinely changes, then reading the transcript and viewing those frames together -- the same way a person actually watches something, not just listens to it.

## Why scene-change detection, not frames-on-a-timer

A fixed-interval approach (say, 100 frames spread evenly across the video) means a 10-hour course gets one frame every 6 minutes -- long enough to miss an entire code demo. Sampling on scene changes instead means frame density tracks how much the video actually *shows*: a static slide held for five minutes produces one frame, a fast-cut demo produces several. `scripts/prepare_video.py` handles this (and the caption/Whisper/download mechanics) so it doesn't need reinventing per run.

## Steps

1. **Confirm the source and any focus.** A URL (YouTube, or anything `yt-dlp` supports) or a local file path both work. If the user's asking about something specific ("what does he say about pricing", "how did he structure the database"), keep that in mind -- the final report should answer it directly, not bury it in a generic summary. If the question is about **one part of a long video** and the user knows roughly where ("the demo around 40 minutes in"), use `--start`/`--end` (step 2) instead of processing the whole thing.

2. **Run the prep script:**
   ```bash
   python "<skill_dir>/scripts/prepare_video.py" "<url-or-path>"
   ```
   First run needs its dependencies installed once: `pip install -r "<skill_dir>/scripts/requirements.txt"`. This also needs `ffmpeg`/`ffprobe` on PATH -- if that check fails, tell the user plainly rather than trying to work around it.

   Optional flags:
   - `--start T` / `--end T` (`SS`, `MM:SS`, or `HH:MM:SS`) -- analyze only that section. Frames are sampled densely within the window and the transcript is trimmed to it. For answering a targeted question about a long video without paying for all of it.
   - `--max-frames N` -- override the default cap (which scales with duration: 50 for <=20min, 80 for <=60min, 120 beyond).

   It prints one JSON object with `workdir`, `workdir_size_mb`, `title`, `duration_seconds`, `transcript_path`, `transcript_source` (`"youtube_captions"` or `"whisper"`), `frames` (filenames inside `<workdir>/frames/`), `section` (`null` or the window used), and `max_frames_used`. Real captions are tried first since they're instant and free; Whisper only runs when a video genuinely has none (common for Zoom/Loom recordings, or YouTube videos with captions disabled).

3. **Read the transcript in full.** Lines are prefixed with a `[M:SS]` (or `[H:MM:SS]`) timestamp -- cite these in the analysis and use them to line frames up with what's being said. For a short-to-medium video reading it all is straightforward. For something very long (a multi-hour course), say so plainly and confirm with the user whether to read the whole thing, focus on sections, or re-run with `--start`/`--end` -- don't silently skim a long transcript and call it read.

4. **View the extracted frames** (`Read` each file under `<workdir>/frames/`) alongside the transcript. This is the actual point of the skill -- specifically look for what the transcript *wouldn't* tell you: code shown but not read aloud, a diagram referenced with "as you can see here," on-screen text, UI state.

5. **Produce the analysis.** No single rigid template fits every video, but a good report generally covers:
   - **Overview** -- one or two sentences on what the video actually is/covers.
   - **Key concepts** -- the substantive content, from the transcript.
   - **Visual findings** -- called out separately and explicitly, since this is the part a transcript-only summary would have missed entirely. If there's nothing visually notable (a talking-head video with no on-screen content), say so rather than manufacturing filler.
   - Whatever the user's specific focus was, if they gave one, answered directly and up front.

6. **Ask before saving to a vault, if the user keeps one.** Don't write anything automatically. If the user wants it saved: check a couple of existing notes for whatever frontmatter/folder conventions their vault already uses -- every vault is organized differently, don't assume a specific schema -- and confirm the exact file path with the user before writing. If the user doesn't keep a vault at all, this step simply doesn't apply.

7. **Every single run, mention the workdir and its reported `workdir_size_mb` when done, and offer to delete it.** This isn't optional or skippable when the size seems small -- the user has explicitly asked for this to always happen, specifically because it's easy to forget. `prepare_video.py`'s own JSON output includes `workdir_size_mb` for exactly this reason: it's real data from the run itself, not something to remember to check separately. The downloaded video is the bulk of it and adds up fast across multiple videos if left to accumulate silently. Never delete anything without the user's explicit go-ahead for that specific run.

## Notes on the mechanics

- Frame cap scales with duration by default (50 / 80 / 120 for <=20min / <=60min / longer) -- override with `--max-frames`. If scene detection finds more than the cap, it keeps an evenly-spaced subset rather than the first N, so a high-motion video doesn't lose its second half. If it finds almost nothing (a static talking-head clip), a sparse uniform set is grabbed so there's always something to look at.
- `--start`/`--end` section mode: frames come from that window only, named/numbered by their real position in the full video; if scene detection is sparse in the window it's replaced with an evenly-spaced uniform sample (the viewer asked about that part specifically). The transcript is filtered to the same window.
- Video downloads are capped at 720p (`bestvideo[height<=720]`) -- plenty for reading on-screen text/code, no reason to pull a multi-gigabyte 4K file just to extract frames from it.
- Whisper fallback runs its own standalone `faster-whisper` install (CPU, `small.en` model) rather than assuming a Whisper setup already exists elsewhere on the machine -- keeps this skill self-contained and runnable independent of any other project's venv/install path, at the cost of its own copy of model weights on disk. Only matters when a video has no usable captions at all.
