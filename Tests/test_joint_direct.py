"""Exercise the sequential reader with deterministic raw frames and a fake FFmpeg."""
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import vapoursynth as vs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Source" / "General"))
import JointEncoder as worker


class DirectTests(unittest.TestCase):
    def reader(self, actual=40, expected=40, stage=0, depth=6):
        spec = dict(ffmpeg="ffmpeg.exe", source="sample.mpg", wave="sample.wav",
                    width=128, height=64, frames=expected, num=25, den=1, field=2)
        with patch.object(worker.subprocess, "Popen") as start:
            proc = start.return_value
            proc.stdout = io.BytesIO(b"".join(bytes([i]) * (128 * 64 * 3 // 2)
                                            for i in range(actual)))
            proc.wait.return_value = 0
            reader = worker.DirectReader(spec, stage, depth)
            self.addCleanup(reader.close)
            self.assertEqual("sample.wav" in start.call_args.args[0], stage == 0)
        return reader

    def test_deep_queue_keeps_oldest_pending_frame(self):
        reader = self.reader(actual=64, expected=64, depth=32)
        clip = reader.source()
        for n in (31, 0, 63, 32):
            self.assertEqual(set(bytes(clip.get_frame(n)[0])), {n})
        reader.verify()
        self.assertLessEqual(len(reader.frames), 40)

    def test_order_and_bounded_cache(self):
        for stage in range(2):
            reader = self.reader(stage=stage)
            clip = reader.source()
            for n in [2, 0, 1, *range(3, 40)]:
                frame = clip.get_frame(n)
                self.assertEqual(frame.props["_FieldBased"], 2)
                for plane in range(3):
                    self.assertEqual(set(bytes(frame[plane])), {n})
            reader.verify()
            self.assertLessEqual(len(reader.frames), 32)

    def test_short_decode_is_not_padded(self):
        reader = self.reader(actual=1, expected=2)
        with self.assertRaisesRegex(vs.Error, "ended at frame 1"):
            reader.source().get_frame(1)

    def test_prores_planes_and_properties(self):
        # Non-aligned width also exercises the row padding path.
        spec = dict(ffmpeg="ffmpeg.exe", source="source.mov", width=130, height=64,
                    frames=1, num=25, den=1, field=2, pixel="yuv422p10le",
                    vsFormat="YUV422P10", sarX=4, sarY=3, props={"_Matrix": 1})
        planes = [value.to_bytes(2, "little") * (w * 64)
                  for value, w in [(1023, 130), (511, 65), (768, 65)]]
        with patch.object(worker.subprocess, "Popen") as start:
            start.return_value.stdout = io.BytesIO(b"".join(planes))
            start.return_value.wait.return_value = 0
            reader = worker.DirectReader(spec, 0)
            self.addCleanup(reader.close)
            self.assertIn("+yuv422p10le", start.call_args.args[0])
            frame = reader.source().get_frame(0)
            self.assertEqual(frame.format.id, vs.YUV422P10)
            self.assertEqual((frame.props["_SARNum"], frame.props["_SARDen"]), (4, 3))
            self.assertEqual(frame.props["_Matrix"], 1)
            self.assertEqual([bytes(frame[i]) for i in range(3)], planes)
            reader.verify()

    def test_extra_frame_is_not_truncated(self):
        reader = self.reader(actual=3, expected=2)
        reader.source().get_frame(1)
        with self.assertRaisesRegex(RuntimeError, "count mismatch"):
            reader.verify()

    def test_preflight_rejects_custom_ffms_arguments(self):
        graph = worker.Graph(self.reader())
        with self.assertRaises(worker.Unsupported):
            graph.source("core.ffms2.Source", "sample.mpg", fpsnum=50)


if __name__ == "__main__":
    unittest.main()
