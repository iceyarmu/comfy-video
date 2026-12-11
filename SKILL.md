---
name: comfy-video
description: Generate MiniMax H3 videos with audio through ComfyUI, from a creative brief and optional images, frame anchors, video and audio references. Includes automatic H3 prompt enhancement and continuous clips up to 60 seconds.
---

# Generate a MiniMax H3 video

1. Read [H3-Context-IR](skills/h3-context-ir/SKILL.md). Inspect the supplied images, representative video frames and available audio evidence. Preserve requested dialogue, timing and media roles. Use the user's descriptions for details that cannot be observed.
2. For up to 15 seconds write one structured brief. For 16–60 whole seconds also read [H3-Context-IR Long](skills/h3-context-ir-long/SKILL.md). Split into the fewest clips of at most 15 seconds, divide the seconds evenly and give the earlier clips any remainder. Write a JSON array with one brief per clip. Use local times and continue the action and sound from the previous clip.
3. Save the brief or JSON array in a temporary UTF-8 file. Run the script with its absolute path, retaining the user's working directory for media and output paths. The script validates the briefs before upload. Correct any reported clip or tag errors and rerun.

```bash
python3 /path/to/comfy-video/scripts/generate_video.py --prompt-file brief.txt \
  --duration 15 --ratio 16:9 --filename video.mp4
```

Use Python 3.10+ with requests, ffprobe for video references, and ffmpeg/ffprobe for long exports. Read COMFYUI_API_URL from the environment or the skill's .env. A submitted job prints its prompt ID. The CLI downloads the temporary preview before deleting this attempt’s asset records and prompt history. Check the prompt ID after a timeout before resubmitting. Interrupted or failed cleanup is retried on the next run against the same server. ComfyUI manages the underlying temporary files and Extender cache separately.

## Inputs

- Use --first_frame, --last_frame or both for frame anchors. Each can accompany --reference_video and --reference_audio. For standalone image references use --reference_image (up to nine) instead of the anchor slots. Up to three videos and three standalone audio files can be supplied.
- Label pictures and videos in input order starting at 1. Use ffprobe to count the videos that have a soundtrack. Those tracks occupy the first Audio numbers, followed by standalone audio. Include each visual and standalone audio reference in the brief. For mixed anchors, describe the video motion and audio using the corresponding tags within the anchored three-section brief.
- In anchored long videos, segment 1 uses the supplied first frame if present. Each later segment starts with the previous clip's last frame as Picture 1. Only the final segment gets the requested last frame. Select the alignment format separately for each segment. A tail-only plan starts with T2VA or Ref2VA, depending on its remaining media.
- Defaults are 15 seconds, 16:9, approximately 2.1 MP and 48 fps. Use --seed for repeatable inputs. Use --megapixels for a specific output area and --ref_image_size match|max for reference sizing. The CLI also accepts --prompt directly for a short prompt or a long JSON array.

For long clips the CLI checks the Extender's `native_media_refs` capability before uploading combinations that need it. These are frame anchors with video or audio, audio-only references, and standalone audio that exceeds the three logical slots after numbering paired soundtracks. For other combinations the CLI uses stock Extender sockets. Install [IceYarmu’s Extender v3.2.1](https://github.com/iceyarmu/ComfyUI_MiniMax_H3_Extender/tree/v3.2.1) on the ComfyUI server and restart ComfyUI to enable native references.
