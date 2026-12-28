"""Run with the portable VapourSynth python.exe -B Tests/test_joint_sar.py."""
import sys
import unittest
from pathlib import Path

import vapoursynth as vs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Source" / "General"))
from JointEncoder import Graph


class Fixture(Graph):
    def __init__(self):
        super().__init__()
        self.clip = vs.core.std.BlankClip(width=720, height=576, length=1,
                                          format=vs.YUV420P8, fpsnum=25, fpsden=1)
        self.clip = self.clip.std.SetFrameProps(_SARNum=16, _SARDen=15)

    def source(self, *args, **kwargs):
        self.calls += 1
        return self.clip


class JointSAR(unittest.TestCase):
    def setUp(self):
        self.graph = Fixture()
        self.addCleanup(vs.clear_outputs)

    def header(self, filters="", width=720):
        script = "\n".join(["import vapoursynth as vs", "core = vs.core",
                            "clip = core.ffms2.Source('fixture')", filters, "clip.set_output()"])
        job = dict(path="test.vpy", script=script, width=width, height=576, frames=1, num=25, den=1)
        self.graph.branch(job)
        return job["header"].split()

    def test_final_branch_sar(self):
        self.assertIn(b"A16:15", self.header())
        self.assertIn(b"A1:1", self.header("clip = clip.resize.Bicubic(width=768)", 768))
        self.assertIn(b"A16:15", self.header())

    def test_reduce_ratio(self):
        self.assertIn(b"A8:9", self.header("clip = clip.std.SetFrameProps(_SARNum=16, _SARDen=18)"))

    def test_unknown_ratio(self):
        self.assertIn(b"A0:0", self.header("clip = clip.std.RemoveFrameProps(props=['_SARNum','_SARDen'])"))
        self.assertIn(b"A0:0", self.header("clip = clip.std.SetFrameProps(_SARDen=0)"))


if __name__ == "__main__":
    unittest.main()
