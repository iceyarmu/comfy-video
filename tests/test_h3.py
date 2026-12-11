import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from h3_graph import build, clip_lengths


def graph(
    duration=15,
    videos=(("silent", False), ("sound", True)),
    audios=("audio",),
    legacy_media=False,
    **options,
):
    args = SimpleNamespace(
        duration=duration,
        reference_image=[],
        first_frame=None,
        last_frame=None,
        seed=100,
        ratio="21:9",
        megapixels=None,
        ref_image_size="match",
    )
    for key, value in options.items():
        setattr(args, key, value)
    images = [s for s in (args.first_frame, args.last_frame) if s]
    briefs = [f"clip {i}" for i in range(len(clip_lengths(duration)))]
    return build(
        args,
        "21:9 (Ultrawide)",
        briefs,
        images,
        videos,
        audios,
        "/temp",
        legacy_media=legacy_media,
    )


class H3Graphs(unittest.TestCase):
    def test_durations(self):
        for seconds, expected in [
            (2.5, [2.5]),
            (15, [15]),
            (16, [8, 8]),
            (31, [11, 10, 10]),
            (60, [15] * 4),
        ]:
            self.assertEqual(clip_lengths(seconds), expected)
        for value in (0, 15.5, 60.1):
            with self.assertRaises(ValueError):
                clip_lengths(value)

    def test_short_mixed_tail(self):
        g = graph(last_frame="tail")
        self.assertEqual(g["10"]["inputs"]["video_latent"], ["35", 0])
        self.assertEqual(g["24"]["inputs"]["steps"], 8)
        self.assertEqual(g["102"]["inputs"]["steps"], 3)
        self.assertEqual(g["102"]["inputs"]["denoise"], 0.3)
        for node in ("186_0", "187_0"):
            self.assertEqual(g[node]["inputs"]["frame_idx"], -1)
        inputs = g["11"]["inputs"]
        self.assertEqual(inputs["ref_video_audios.ref_video_audio_1"], ["video_1", 2])
        self.assertEqual(inputs["ref_audios.ref_audio_0"], ["audio_0", 0])
        self.assertNotIn("ref_images.ref_image_1", inputs)

    def test_output(self):
        for duration in (15, 16):
            self.assertEqual(graph(duration)["39"]["inputs"]["resize_type.scale"], 1.41)
            self.assertNotIn("39", graph(duration, megapixels=0.7))
            high = graph(duration, megapixels=2.1)
            self.assertEqual(high["20"]["inputs"]["megapixels"], 1)
            self.assertEqual(high["39"]["inputs"]["resize_type"], "target dimensions")

    def test_long_native_audio_numbering(self):
        # A paired soundtrack is Audio 1; stock Extender must select the
        # two standalone inputs by their actual tags Audio 2 and Audio 3.
        g = graph(16, audios=["a", "b"], legacy_media=True)
        inputs = g[g["decode"]["inputs"]["cache"][0]]["inputs"]
        self.assertNotIn("native_media_refs", inputs)
        self.assertEqual(inputs["ref_audio_2"], ["audio_0", 0])
        self.assertEqual(inputs["ref_audio_3"], ["audio_1", 0])
        for videos, audios in (([("v", True)], ["a", "b", "c"]), ([], ["a"])):
            g = graph(16, videos=videos, audios=audios)
            inputs = g[g["decode"]["inputs"]["cache"][0]]["inputs"]
            self.assertNotIn("native_media_refs", inputs)
            self.assertEqual(inputs["ref_audio_1"], ["audio_0", 0])

    def test_legacy_mixed_still_uses_v321_schema(self):
        g = graph(16, first_frame="start", legacy_media=True)
        inputs = g[g["decode"]["inputs"]["cache"][0]]["inputs"]
        self.assertTrue(inputs["native_media_refs"])

    def test_long_mixed(self):
        for start in ("start", None):
            g = graph(31, first_frame=start, last_frame="end")
            inputs = g[g["decode"]["inputs"]["cache"][0]]["inputs"]
            self.assertNotIn("native_media_refs", inputs)
            clips = json.loads(inputs["clips_json"])["clips"]
            self.assertEqual([c["seed"] for c in clips], [100, 101, 102])
            self.assertEqual(
                [c["first_source"] for c in clips],
                ["manual", "previous_clip", "previous_clip"],
            )
            self.assertEqual("first_frame" in clips[0], bool(start))
            self.assertEqual(clips[-1]["last_frame"], {"id": "end"})
            self.assertEqual(inputs["ref_video_audio_2"], ["video_1", 2])
            self.assertEqual(inputs["ref_audio_1"], ["audio_0", 0])


if __name__ == "__main__":
    unittest.main()
