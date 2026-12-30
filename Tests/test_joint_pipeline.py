"""Run with the portable VapourSynth python.exe -B Tests/test_joint_pipeline.py."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Source" / "General"))
import JointEncoder as worker


class Clip:
    fps = Fraction(25)

    def __len__(self):
        return 25


class Pipeline(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.single = self.root / "single.h265"
        self.double = self.root / "double.h264"
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps([
            dict(output=str(self.single), commands=[str(self.single)]),
            dict(output=str(self.double), commands=["stats", str(self.double)]),
        ]), encoding="utf-8")
        self.log = io.StringIO()

    def execute(self, encode):
        with patch.object(worker.Graph, "branch", lambda _, job: job.update(clip=Clip())), \
                patch.object(worker, "encode", encode), redirect_stdout(self.log):
            return worker.main(self.plan)

    def test_publish_before_second_pass(self):
        def encode(jobs, stage, progress, started):
            self.assertIn(f"JOINT_PASS={stage+1}", self.log.getvalue())
            self.assertFalse(self.double.exists())
            if stage == 0:
                self.assertFalse(self.single.exists())
                Path(jobs[0]["staged"]).write_bytes(b"single")
            else:
                self.assertEqual(self.single.read_bytes(), b"single")
                self.single.unlink()  # the host may already have muxed and cleaned it
                self.assertEqual(len(jobs), 1)
                Path(jobs[0]["staged"]).write_bytes(b"double")

        self.assertEqual(self.execute(encode), 0)
        self.assertEqual(self.double.read_bytes(), b"double")

    def test_empty_first_pass_output_does_not_signal_mux(self):
        def encode(jobs, stage, progress, started):
            Path(jobs[0]["staged"]).touch()

        with self.assertRaises(RuntimeError):
            self.execute(encode)
        self.assertNotIn("JOINT_PASS=2", self.log.getvalue())
        self.assertFalse(self.single.exists())
        self.assertFalse(list(self.root.glob("joint-*")))

    def test_second_pass_failure_preserves_finished_branch(self):
        def encode(jobs, stage, progress, started):
            Path(jobs[0]["staged"]).write_bytes(b"video")
            if stage == 1:
                raise RuntimeError("second pass failed")

        with self.assertRaisesRegex(RuntimeError, "second pass failed"):
            self.execute(encode)
        self.assertTrue(self.single.exists())
        self.assertFalse(self.double.exists())
        self.assertFalse(list(self.root.glob("joint-*")))

    def test_fallback_does_not_start_audio(self):
        self.plan.write_text('[{"commands":["custom"],"output":"unused"}]', encoding="utf-8")
        self.assertEqual(self.execute(self.fail), 42)
        self.assertNotIn("JOINT_PASS=", self.log.getvalue())


if __name__ == "__main__":
    unittest.main()
