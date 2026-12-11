import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from contextlib import redirect_stderr
from io import StringIO

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generate_video as video


class BriefTests(unittest.TestCase):
    def test_anchor_tail_changes_role_per_clip(self):
        body = (
            "integrated_multimodal_description: [Shot 1] The camera holds a static shot of the lake.\n"
            "overall_soundscape: Water laps against the shore.\nnon_diegetic_music: N/A"
        )
        pair = (
            "How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns "
            "with the 0.00-second mark of the target video; Picture 2 (from Shot 1) aligns with the "
            "8.00-second mark of the target video.\n\n" + body
        )
        args = SimpleNamespace(
            duration=16,
            first_frame=None,
            last_frame="lake",
            reference_image=[],
            prompt_file=None,
            prompt=json.dumps([body, pair]),
        )
        self.assertEqual(video.prepare_briefs(args, [], []), [body, pair])
        args.prompt = json.dumps([pair, body])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            video.prepare_briefs(args, [], [])

    def test_later_mention_does_not_start_a_new_shot(self):
        brief = (
            "integrated_multimodal_description: [Shot 1] A lake. [Shot 2] At 00:02.000, "
            "the camera cuts to a clock. The shadow from [Shot 2] grows longer.\n"
            "overall_soundscape: Ticking.\nnon_diegetic_music: N/A"
        )
        self.assertFalse(video.validate(brief, "T2VA", 4).errors)
        missing_time = brief.replace("At 00:02.000, ", "")
        self.assertIn(
            "T2", [f.rule for f in video.validate(missing_time, "T2VA", 4).errors]
        )

    def test_stock_extender_cannot_claim_mixed_support(self):
        session = Mock()
        response = session.get.return_value
        response.json.return_value = {
            "MiniMaxH3Extender": {"input": {"optional": {"ref_audio_1": ["AUDIO"]}}}
        }
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            video.check_native_media(session, "http://example.test")
        response.json.return_value["MiniMaxH3Extender"]["input"]["optional"][
            "native_media_refs"
        ] = ["BOOLEAN"]
        video.check_native_media(session, "http://example.test")
