"""Bind H3 inputs to the short two-pass and long Extender API graphs."""

import json
import math
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def clip_lengths(duration):
    if not math.isfinite(duration) or not 0 < duration <= 60:
        raise ValueError("duration must be positive and at most 60 seconds")
    if duration <= 15:
        return [duration]
    if duration != int(duration):
        raise ValueError("long video requires 16–60 whole seconds")
    count = math.ceil(duration / 15)
    base, extra = divmod(int(duration), count)
    return [base + (i < extra) for i in range(count)]


def temp_directory(system):
    path = PureWindowsPath if system["os"] in ("nt", "win32") else PurePosixPath
    argv = system["argv"]
    for option in ("--temp-directory", "--base-directory"):
        for i, arg in enumerate(argv):
            if arg == option:
                return str(path(argv[i + 1]) / "temp" / "comfy-video")
            if arg.startswith(option + "="):
                return str(path(arg.split("=", 1)[1]) / "temp" / "comfy-video")
    return str(path(argv[0]).parent / "temp" / "comfy-video")


def needs_native_media(args, videos, audios):
    """Cases where stock Extender loses references or cannot represent their labels."""
    if args.first_frame or args.last_frame:
        return bool(videos or audios)
    paired = sum(has_audio for _, has_audio in videos)
    return bool(
        audios and (not (args.reference_image or videos) or paired + len(audios) > 3)
    )


def build(args, ratio_label, briefs, images, videos, audios, directory=None):
    lengths = clip_lengths(args.duration)
    long = len(lengths) > 1
    frames = bool(args.first_frame or args.last_frame)
    template = "extender" if long else "first-last-frame" if frames else "text"
    graph = json.loads((WORKFLOWS / (template + ".json")).read_text())
    target = args.megapixels
    mp = min(target or 1, 1)
    graph["20"]["inputs"].update(megapixels=mp, aspect_ratio=ratio_label)
    upscale = graph["39"]["inputs"]
    if target is None:
        upscale["resize_type.scale"] = 1.41
    elif target <= 1:
        graph["155"]["inputs"]["images"] = upscale["images"]
        del graph["39"]
    else:
        w, h = map(int, args.ratio.split(":"))
        width = round(math.sqrt(target * 1e6 * w / h) / 8) * 8
        height = round(math.sqrt(target * 1e6 * h / w) / 8) * 8
        if max(width, height) > 8192:
            raise ValueError("RTX target exceeds 8192 pixels")
        del upscale["resize_type.scale"]
        upscale.update(
            resize_type="target dimensions",
            **{"resize_type.width": width, "resize_type.height": height},
        )

    audio_offset = 0
    if long:
        # Extender keys its on-disk clip cache by node ID.
        owner = "extend_" + uuid.uuid4().hex
        graph[owner] = graph.pop("extend")
        graph["decode"]["inputs"].update(cache=[owner, 0], output_directory=directory)
        inputs = graph[owner]["inputs"]
        clips = []
        for i, (duration, prompt) in enumerate(zip(lengths, briefs, strict=True)):
            clip = dict(
                id=f"clip_{i + 1}",
                duration=duration,
                prompt=prompt,
                seed_mode="fixed",
                seed=args.seed + i,
                first_source="previous_clip" if frames and i else "manual",
            )
            if not i and args.first_frame:
                clip["first_frame"] = {"id": images[0]}
            if i == len(lengths) - 1 and args.last_frame:
                clip["last_frame"] = {"id": images[-1]}
            clips.append(clip)
        refs = [] if frames else [{"id": image} for image in images]
        inputs.update(
            megapixels=mp,
            generation_mode="fl2va" if frames else "ref2va",
            motion_context=not frames,
            clips_json=json.dumps({"version": 2, "clips": clips}),
            refs_json=json.dumps({"version": 2, "refs": refs}),
        )
        if needs_native_media(args, videos, audios):
            inputs["native_media_refs"] = True
        else:
            # Stock Ref2VA remaps logical audio slots to native ordinals. Use
            # matching slot numbers so soundtrack tags retain their meaning.
            audio_offset = sum(has_audio for _, has_audio in videos)
        if frames:
            inputs["fl2va_model"] = inputs["model"]
    else:
        graph["2"]["inputs"]["value"] = briefs[0]
        graph["17"]["inputs"]["value"] = lengths[0]
        graph["31"]["inputs"]["noise_seed"] = args.seed
        inputs = graph["11"]["inputs"]
        for i, image in enumerate(images):
            graph[f"image_{i}"] = {
                "class_type": "LoadImage",
                "inputs": {"image": image},
            }
            if not frames:
                inputs[f"ref_images.ref_image_{i}"] = [f"image_{i}", 0]
        if frames and len(images) == 1:
            for key in ("image_1", "crop_1", "186_1", "187_1"):
                del graph[key]
            del inputs["ref_images.ref_image_1"]
            for guider, guide in (("29", "186_0"), ("32", "187_0")):
                graph[guider]["inputs"]["conditioning"] = [guide, 0]
                graph[guide]["inputs"]["frame_idx"] = -1 if args.last_frame else 0

    inputs["ref_image_size"] = args.ref_image_size

    def ref_socket(kind, i):
        return f"ref_{kind}_{i + 1}" if long else f"ref_{kind}s.ref_{kind}_{i}"

    for i, (video, has_audio) in enumerate(videos):
        key = f"video_{i}"
        graph[key] = {
            "class_type": "VHS_LoadVideo",
            "inputs": dict(
                video=video,
                force_rate=24,
                custom_width=0,
                custom_height=0,
                frame_load_cap=0,
                skip_first_frames=0,
                select_every_nth=1,
            ),
        }
        inputs[ref_socket("video", i)] = [key, 0]
        if has_audio:
            inputs[ref_socket("video_audio", i)] = [key, 2]
    for i, audio in enumerate(audios):
        key = f"audio_{i}"
        graph[key] = {"class_type": "LoadAudio", "inputs": {"audio": audio}}
        inputs[ref_socket("audio", i + audio_offset)] = [key, 0]
    return graph
