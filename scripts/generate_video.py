#!/usr/bin/env python3
"""Generate MiniMax H3 videos through ComfyUI.

Requires: requests (pip install requests)
"""

import argparse
import json
import math
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

import h3_graph
import long_export
from remote_cleanup import new_attempt


SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "skills/h3-context-ir/scripts"))
from validate import validate

POLL_INTERVAL = 10
TIMEOUT = 1800
SUPPORTED_IMAGE_EXTS = {
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}
ASPECT_RATIOS = {
    "1:1": "1:1 (Square)",
    "2:3": "2:3 (Portrait Photo)",
    "3:2": "3:2 (Photo)",
    "3:4": "3:4 (Portrait Standard)",
    "4:3": "4:3 (Standard)",
    "9:16": "9:16 (Portrait Widescreen)",
    "16:9": "16:9 (Widescreen)",
    "21:9": "21:9 (Ultrawide)",
}


def fail(message):
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(1)


def get_base_url():
    value = os.environ.get("COMFYUI_API_URL", "").strip().rstrip("/")
    if not value and (SKILL_ROOT / ".env").is_file():
        for line in (SKILL_ROOT / ".env").read_text().splitlines():
            key, _, val = line.partition("=")
            if key.strip() == "COMFYUI_API_URL":
                value = val.strip().strip("\"'").rstrip("/")
                break
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        fail("COMFYUI_API_URL must be set to an absolute HTTP or HTTPS base URL")
    if parsed.query or parsed.fragment:
        fail("COMFYUI_API_URL must not contain a query or fragment")
    return value


def validate_args(args):
    if args.reference_image and (args.first_frame or args.last_frame):
        fail("reference images and anchor frames use separate image slots")
    for kind in ("video", "audio"):
        if len(getattr(args, f"reference_{kind}")) > 3:
            fail(f"--reference_{kind} supports at most 3 files")
    if args.reference_image and len(args.reference_image) > 9:
        fail("--reference_image supports at most 9 images")
    lengths = h3_graph.clip_lengths(args.duration)
    if args.seed not in (None, -1):
        # Extender silently clamps each segment seed to the JS-safe range.
        limit = (1 << 53) - len(lengths) if len(lengths) > 1 else (1 << 64) - 1
        if not 0 <= args.seed <= limit:
            fail(f"--seed must be -1 or between 0 and {limit} for this duration")
    if args.megapixels is not None and (
        not math.isfinite(args.megapixels) or args.megapixels < 0.1
    ):
        fail("--megapixels must be finite and at least 0.1")
    images = args.reference_image or [
        p for p in (args.first_frame, args.last_frame) if p
    ]
    if (
        len(lengths) > 1
        and len(images) + len(args.reference_video) + len(args.reference_audio) > 12
    ):
        fail("Extender supports at most 12 reference files per clip")
    image_paths = []
    for value in images:
        path = Path(value).expanduser().resolve()
        if not path.is_file():
            fail(f"image not found: {path}")
        if path.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
            fail(f"unsupported image format: {path.suffix}")
        image_paths.append(path)

    videos = []
    for value in args.reference_video:
        path = existing_file(value)
        try:
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            streams = {
                stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]
            }
        except FileNotFoundError:
            fail("ffprobe is required for --reference_video")
        except (subprocess.CalledProcessError, ValueError, KeyError) as exc:
            fail(f"cannot inspect reference video {path}: {exc}")
        if "video" not in streams:
            fail(f"no video stream in {path}")
        videos.append((path, "audio" in streams))
    audios = [existing_file(value) for value in args.reference_audio]
    return image_paths, videos, audios


def prepare_briefs(args, videos, audios):
    lengths = h3_graph.clip_lengths(args.duration)
    raw = (
        args.prompt
        if args.prompt_file is None
        else existing_file(args.prompt_file).read_text(encoding="utf-8")
    )
    briefs = json.loads(raw) if len(lengths) > 1 else [raw]
    if not isinstance(briefs, list) or len(briefs) != len(lengths):
        fail(f"expected {len(lengths)} segment briefs in a JSON array")
    paired = sum(has_audio for _, has_audio in videos)
    anchored = args.first_frame or args.last_frame
    for i, (brief, length) in enumerate(zip(briefs, lengths)):
        if not isinstance(brief, str) or not brief.strip():
            fail(f"empty brief for clip {i + 1}")
        first = bool(args.first_frame or (anchored and i > 0))
        last = bool(args.last_frame and i == len(lengths) - 1)
        pictures = len(args.reference_image or []) + first + last
        mode = "Ref2VA" if pictures or videos or audios else "T2VA"
        if first and last:
            mode = "FL2VA"
        elif first:
            mode = "I2VA"
        elif last:
            mode = "L2VA"
        available = {
            "Picture": pictures,
            "Video": len(videos),
            "Audio": paired + len(audios),
        }
        for kind, number in re.findall(r"<(Picture|Video|Audio) (\d+)>", brief):
            if not 1 <= int(number) <= available[kind]:
                fail(f"clip {i + 1}: unavailable <{kind} {number}>")
        for kind, count in available.items():
            for number in range(1, count + 1):
                if kind == "Audio" and number <= paired:
                    continue
                if (
                    kind == "Picture"
                    and mode == "FL2VA"
                    and f"Picture {number} (from Shot " in brief
                ):
                    continue
                if f"<{kind} {number}>" not in brief:
                    fail(f"clip {i + 1}: missing <{kind} {number}>")
        if args.prompt_file or len(lengths) > 1:
            report = validate(
                brief,
                mode,
                length,
                pictures=pictures,
                videos=len(videos),
                audios=len(audios),
                allow_transitions=True,
            )
            if report.errors:
                fail(f"clip {i + 1}: " + ", ".join(f.message for f in report.errors))
    return briefs


def existing_file(value):
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        fail(f"reference file not found: {path}")
    return path


def request_json(response, action):
    try:
        response.raise_for_status()
    except requests.HTTPError:
        fail(f"{action} returned HTTP {response.status_code}: {response.text}")
    try:
        return response.json()
    except requests.JSONDecodeError:
        fail(f"{action} returned invalid JSON")


def upload_media(session, base_url, path, index, cleanup, extender_image=False):
    """Return a ComfyUI temporary file reference for any uploaded media."""
    remote_name = uuid.uuid4().hex + path.suffix.lower()
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    print(f"Uploading file {index + 1}: {path}", file=sys.stderr)
    try:
        with path.open("rb") as handle:
            response = session.post(
                base_url
                + ("/h3_extender/ref/upload" if extender_image else "/upload/image"),
                data={} if extender_image else {"type": "temp", "overwrite": "false"},
                files={
                    "ref_file" if extender_image else "image": (
                        remote_name,
                        handle,
                        mime_type,
                    )
                },
                timeout=120,
            )
    except requests.RequestException as exc:
        fail(f"file upload failed: {exc}")
    result = request_json(response, "file upload")
    cleanup.remember_asset((result.get("asset") or {}).get("id"))
    if extender_image:
        if result.get("ok") and result.get("ref", {}).get("id"):
            return result["ref"]["id"]
        fail("Extender did not confirm reference upload")
    name = result.get("name")
    if not name:
        fail(f"unexpected upload response: {result}")
    subfolder = result.get("subfolder") or ""
    reference = f"{subfolder}/{name}" if subfolder else name
    if result.get("type") != "temp":
        fail("server did not acknowledge a temporary file upload")
    return f"{reference} [temp]"


def automatic_media_references(session, base_url):
    response = session.get(base_url + "/h3_extender/capabilities", timeout=30)
    if response.status_code == 404:
        return False
    return request_json(response, "Extender capabilities").get("automatic_media_references") is True


def check_native_media(session, base_url):
    info = request_json(
        session.get(base_url + "/object_info/MiniMaxH3Extender", timeout=30),
        "Extender capabilities",
    )
    optional = info.get("MiniMaxH3Extender", {}).get("input", {}).get("optional", {})
    if "native_media_refs" not in optional:
        fail(
            "This reference combination requires an Extender with native_media_refs support "
            "(install iceyarmu/ComfyUI_MiniMax_H3_Extender v3.2.2 or newer on the server and restart ComfyUI)."
        )


def submit_workflow(session, base_url, workflow, cleanup):
    submission_id = str(uuid.uuid4())
    for node in workflow.values():
        if node["class_type"] == "PreviewVideoTemporary":
            # Give each attempt its own preview asset, including identical seeded requests.
            node["inputs"]["filename"] = "comfy-video-" + submission_id
    cleanup.submitting(submission_id)
    print("Submitting generation task...", file=sys.stderr)
    try:
        response = session.post(
            f"{base_url}/prompt",
            json={
                "prompt_id": submission_id,
                "prompt": workflow,
                "client_id": f"comfy-video-{uuid.uuid4().hex}",
            },
            timeout=120,
        )
    except requests.RequestException as exc:
        fail(f"submission failed: {exc}")
    if response.status_code == 400:
        cleanup.state["prompt"] = None
        cleanup.save()
    result = request_json(response, "workflow submission")
    if result.get("node_errors"):
        fail(f"workflow validation failed: {result['node_errors']}")
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        fail(f"ComfyUI did not return prompt_id: {result}")
    if prompt_id != submission_id:
        cleanup.submitting(prompt_id)
    print(f"Task submitted: {prompt_id}", file=sys.stderr)
    return prompt_id


def poll_history(session, base_url, prompt_id, timeout, cleanup):
    start = time.time()
    consecutive_errors = 0
    while True:
        elapsed = int(time.time() - start)
        if elapsed > timeout:
            fail(
                f"timeout after {timeout}s; remote task {prompt_id} may still be running"
            )
        try:
            response = session.get(f"{base_url}/history/{quote(prompt_id)}", timeout=30)
            result = request_json(response, "history request")
            consecutive_errors = 0
        except requests.RequestException as exc:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                fail(f"three consecutive history failures for {prompt_id}: {exc}")
            print(
                f"[{elapsed}s] History error ({consecutive_errors}/3): {exc}",
                file=sys.stderr,
            )
            time.sleep(POLL_INTERVAL)
            continue

        entry = result.get(prompt_id)
        if entry:
            cleanup.completed(entry)
            status = entry.get("status") or {}
            if status.get("status_str") == "error":
                error = next(
                    (
                        data
                        for event, data in status.get("messages", [])
                        if event == "execution_error"
                    ),
                    {},
                )
                fail(
                    f"task {prompt_id} failed at {error.get('node_type')}: {error.get('exception_message')}"
                )
            if status.get("completed"):
                if status.get("status_str") != "success":
                    fail(f"task {prompt_id} failed: {status}")
                return entry
        print(f"[{elapsed}s] Status: running", file=sys.stderr)
        time.sleep(POLL_INTERVAL)


def download_video(session, base_url, entry, node_id, filename, lengths):
    # ComfyUI's video preview UI puts its file descriptor under "images".
    items = (entry.get("outputs") or {}).get(node_id, {}).get("images") or []
    if len(items) != 1 or not isinstance(items[0], dict):
        fail(f"expected one preview video from node {node_id}")
    item = items[0]
    if item.get("type") != "temp" or not (item.get("filename") or "").lower().endswith(
        ".mp4"
    ):
        fail(f"node {node_id} did not return a temporary MP4")
    params = {
        "filename": item["filename"],
        "subfolder": item.get("subfolder") or "",
        "type": "temp",
    }
    path = Path(filename).expanduser().resolve()
    print("Downloading preview video...", file=sys.stderr)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            part = Path(directory) / "video.part"
            with session.get(
                f"{base_url}/view", params=params, stream=True, timeout=300
            ) as response:
                response.raise_for_status()
                with part.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        handle.write(chunk)
            if not part.stat().st_size:
                fail("server returned an empty preview video")
            if len(lengths) > 1:
                long_export.align(part, sum(lengths), len(lengths))
            os.replace(part, path)
    except (OSError, requests.RequestException) as exc:
        fail(f"video download failed: {exc}")
    return str(path)


def main():
    parser = argparse.ArgumentParser(
        description="Generate MiniMax H3 videos through ComfyUI"
    )
    prompts = parser.add_mutually_exclusive_group(required=True)
    prompts.add_argument("--prompt", "-p", help="H3 video prompt")
    prompts.add_argument(
        "--prompt-file", help="Validated H3 brief or JSON array of segment briefs"
    )
    parser.add_argument(
        "--reference_image",
        nargs="+",
        action="extend",
        help="Reference image paths, up to 9 total; can be repeated",
    )
    for kind in ("video", "audio"):
        parser.add_argument(
            f"--reference_{kind}",
            nargs="+",
            action="extend",
            default=[],
            help=f"Reference {kind} paths, up to 3 total; can be repeated",
        )
    parser.add_argument("--first_frame", help="First-frame image path")
    parser.add_argument("--last_frame", help="Last-frame image path")
    parser.add_argument("--ratio", choices=ASPECT_RATIOS, default="16:9")
    parser.add_argument("--duration", type=float, default=15.0)
    parser.add_argument(
        "--megapixels",
        type=float,
        help="Target megapixels (v9 generates up to 1 MP and uses RTX above 1 MP; default output ~2.1 MP, native 1 MP)",
    )
    parser.add_argument("--seed", type=int)
    parser.add_argument("--ref_image_size", choices=["match", "max"], default="match")
    parser.add_argument("--filename", "-f", required=True, help="Output video path")
    args = parser.parse_args()

    image_paths, videos, audios = validate_args(args)
    briefs = prepare_briefs(args, videos, audios)
    if args.seed in (None, -1):
        args.seed = secrets.randbits(50)
    long = len(briefs) > 1
    base_url = get_base_url()
    with requests.Session() as session, new_attempt(session, base_url) as cleanup:
        directory = None
        decode_defaults = {}
        legacy_media = False
        if long:
            if videos or audios:
                legacy_media = not automatic_media_references(session, base_url)
            if legacy_media and h3_graph.needs_native_media(args, videos, audios):
                check_native_media(session, base_url)
            stats = request_json(
                session.get(base_url + "/system_stats", timeout=30), "system stats"
            )
            directory = h3_graph.temp_directory(stats["system"])
            decoder = "MiniMaxH3MotionContextDiskFinalDecode"
            info = request_json(
                session.get(f"{base_url}/object_info/{decoder}", timeout=30),
                "Extender decoder capabilities",
            )
            required = info[decoder]["input"]["required"]
            for key in ("face_refine_enabled", "face_refine_settings"):
                if key in required:
                    decode_defaults[key] = required[key][1]["default"]
        remote_images = [
            upload_media(session, base_url, path, i, cleanup, long)
            for i, path in enumerate(image_paths)
        ]
        remote_videos = [
            (upload_media(session, base_url, path, i, cleanup), has_audio)
            for i, (path, has_audio) in enumerate(videos)
        ]
        remote_audios = [
            upload_media(session, base_url, path, i, cleanup)
            for i, path in enumerate(audios)
        ]
        workflow = h3_graph.build(
            args,
            ASPECT_RATIOS[args.ratio],
            briefs,
            remote_images,
            remote_videos,
            remote_audios,
            directory,
            legacy_media=legacy_media,
        )
        if long:
            workflow["decode"]["inputs"].update(decode_defaults)
        preview_id = "output" if long else "40"
        prompt_id = submit_workflow(session, base_url, workflow, cleanup)
        entry = poll_history(
            session, base_url, prompt_id, TIMEOUT * len(briefs), cleanup
        )
        saved_path = download_video(
            session,
            base_url,
            entry,
            preview_id,
            args.filename,
            h3_graph.clip_lengths(args.duration),
        )
    print(saved_path)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        fail(str(exc))
