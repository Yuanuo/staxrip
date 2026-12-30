"""Run with portable VapourSynth Python alongside test_joint_pipeline.py."""
import io
import sys
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

import vapoursynth as vs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Source" / "General"))
import JointEncoder as worker


class Pipe:
    def __init__(self):
        self.stdin = io.BytesIO()
        self.killed = threading.Event()

    def poll(self):
        return -1 if self.killed.is_set() else None

    def kill(self):
        self.killed.set()


class Frames:
    def __init__(self, fps):
        self.fps = fps
        self.requested = []

    def __len__(self):
        return self.fps

    def get_frame_async(self, n):
        self.requested.append(n)
        task = Future()
        task.set_result(n)
        return task


class Queues(unittest.TestCase):
    def setUp(self):
        self.jobs = [dict(clip=Frames(rate), sent=0, frame_wait=0, write_wall=0, write_cpu=0,
                          output=f'{rate}.h264', log=f'{rate}.log')
                     for rate in (50, 25)]
        self.pipes = [Pipe(), Pipe()]

    def execute(self, send):
        with patch.object(worker, 'send', send):
            worker.feed(self.jobs, self.pipes, int)

    def test_depth_validation_and_legacy_plan(self):
        self.assertEqual(worker.queue_depth(self.jobs), 6)
        for value in (0, 33, -1, True, '4', 1.5, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.queue_depth([dict(queueDepth=value)])
        with self.assertRaises(ValueError):
            worker.queue_depth([dict(queueDepth=1), dict(queueDepth=32)])

    def test_mixed_rate_window_and_order_at_configured_depth(self):
        for depth in (1, 4, 8, 16, 32):
            jobs = [dict(j, clip=Frames(rate), queueDepth=depth)
                    for j, rate in zip(self.jobs, (50, 25))]
            pipes = [Pipe(), Pipe()]
            windows = []
            def send(pipe, n):
                pipe.write(bytes([n]))
                return 0, 0, 0

            def schedule(n):
                outstanding = len(jobs[0]['clip'].requested) - jobs[0]['sent']
                windows.append(outstanding + 1)
                return Frames.get_frame_async(jobs[0]['clip'], n)

            jobs[0]['clip'].get_frame_async = schedule
            with patch.object(worker, 'send', send):
                worker.feed(jobs, pipes, int)
            self.assertLessEqual(max(windows), depth)
            for j, proc in zip(jobs, pipes):
                self.assertEqual(proc.stdin.getvalue(), bytes(range(len(j['clip']))))

    def test_order_independent_writers_and_bounded_lead(self):
        second = threading.Event()

        def send(pipe, n):
            if pipe is self.pipes[0].stdin and n == 0:
                self.assertTrue(second.wait(3), 'fast branch could not advance')
                self.assertLessEqual(len(self.jobs[0]['clip'].requested), 6)
            if pipe is self.pipes[1].stdin and n == 2:
                second.set()
            pipe.write(bytes([n]))
            return 0, 0, 0

        self.execute(send)
        for job, proc in zip(self.jobs, self.pipes):
            self.assertEqual(proc.stdin.getvalue(), bytes(range(len(job['clip']))))
            self.assertEqual(job['sent'], len(job['clip']))
            self.assertIsNone(proc.poll())

    def test_broken_pipe_releases_another_blocked_writer(self):
        for job in self.jobs:
            job['queueDepth'] = 32
        blocked = threading.Event()

        def send(pipe, n):
            if pipe is self.pipes[0].stdin:
                blocked.set()
                self.assertTrue(self.pipes[0].killed.wait(3), 'writer not released')
                return 0, 0, 0
            self.assertTrue(blocked.wait(3))
            raise BrokenPipeError('encoder exited')

        with self.assertRaisesRegex(RuntimeError, r'25\.h264.*25\.log.*encoder exited'):
            self.execute(send)
        self.assertTrue(all(proc.killed.is_set() for proc in self.pipes))

    def test_frame_error_interrupts_unresolved_sibling(self):
        for job in self.jobs:
            job['queueDepth'] = 1
        unresolved = Future()
        self.addCleanup(unresolved.cancel)
        timeout = threading.Timer(3, unresolved.cancel)
        timeout.start()
        self.addCleanup(timeout.cancel)
        self.jobs[0]['clip'].get_frame_async = lambda n: unresolved
        failure = Future()
        failure.set_exception(RuntimeError('filter failed'))
        self.jobs[1]['clip'].get_frame_async = lambda n: failure
        with self.assertRaisesRegex(RuntimeError, 'filter failed'):
            self.execute(worker.send)
        self.assertFalse(unresolved.done())
        self.assertTrue(all(proc.killed.is_set() for proc in self.pipes))

    def test_cancel_during_prefetch(self):
        for job in self.jobs:
            job['queueDepth'] = 32
        def cancel(n):
            raise KeyboardInterrupt
        self.jobs[1]['clip'].get_frame_async = cancel
        with self.assertRaises(KeyboardInterrupt):
            self.execute(lambda pipe, frame: (0, 0, 0))
        self.assertTrue(all(proc.killed.is_set() for proc in self.pipes))


class Sharing(unittest.TestCase):
    def test_only_identical_nodes_and_parameters_are_shared(self):
        graph = worker.Graph()
        graph.clip = vs.core.std.BlankClip(width=128, height=64, format=vs.YUV422P10)
        self.addCleanup(vs.clear_outputs)

        def branch(fmt, sar=1):
            script = f"""import vapoursynth as vs
core = vs.core
clip = core.ffms2.Source('fixture')
clip = clip.std.SetFrameProps(_SARNum={sar}, _SARDen=1)
clip = clip.resize.Bicubic(format=vs.{fmt})
clip.set_output()"""
            job = dict(script=script, path='test.vpy', width=128, height=64,
                       num=24, den=1, frames=len(graph.clip))
            graph.branch(job)
            return job['clip']

        def source(*args):
            graph.calls += 1
            return graph.clip

        graph.source = source
        eight = branch('YUV420P8')
        self.assertIs(eight, branch('YUV420P8'))
        self.assertEqual(branch('YUV420P10').format.id, vs.YUV420P10)
        self.assertIsNot(eight, branch('YUV420P8', 2))
        graph.clip = graph.clip.std.Trim(first=0, last=len(graph.clip)-1)
        self.assertIsNot(eight, branch('YUV420P8'))


if __name__ == '__main__':
    unittest.main()
