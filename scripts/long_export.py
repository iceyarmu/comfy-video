"""Fit the Extender's frame grid to the requested timeline before publishing."""

import json
import os
import subprocess
from fractions import Fraction


def probe(path):
    output = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,r_frame_rate,nb_frames,duration",
            "-of",
            "json",
            str(path),
        ]
    )
    streams = {s["codec_type"]: s for s in json.loads(output)["streams"]}
    if "video" not in streams or "audio" not in streams:
        raise ValueError(
            "Extender returned a video without both audio and video streams"
        )
    vid = streams["video"]
    if Fraction(vid["r_frame_rate"]) != 48:
        raise ValueError("Extender output must be 48 fps")
    return (
        int(vid["nb_frames"]),
        float(vid["duration"]),
        float(streams["audio"]["duration"]),
    )


def align(path, seconds, clips):
    target = int(seconds * 48)

    def matches(stats):
        frames, video, audio = stats
        return (
            frames == target
            and abs(video - seconds) < 0.001
            and abs(audio - seconds) <= 1 / 48
        )

    stats = probe(path)
    if matches(stats):
        return
    frames, video, audio = stats
    if (
        frames < 2
        or audio <= 0
        or abs(frames - target) > clips * 48
        or abs(audio - video) > 1
    ):
        raise ValueError("Extender output exceeds expected segment rounding tolerance")
    out = path.with_suffix(".aligned.mp4")
    timing = (
        f"settb=AVTB,setpts=N*{target - 1}/({frames - 1}*48*TB),"
        f"tpad=stop_mode=clone:stop_duration=0.1,fps=48:round=near,trim=end_frame={target}"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            timing,
            "-af",
            f"atempo={audio / seconds},apad,atrim=duration={seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "17",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(out),
        ],
        check=True,
    )
    if not matches(probe(out)):
        raise ValueError("Extender output failed duration verification")
    os.replace(out, path)
