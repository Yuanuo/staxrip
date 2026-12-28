"""Shared VapourSynth video worker. Exit 42 only before any encoder starts."""
import ast
import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from fractions import Fraction
from pathlib import Path

import vapoursynth as vs


class Unsupported(Exception):
    pass


class Graph(ast.NodeTransformer):
    """Intercept only source and plugin calls. Keep each template's own globals."""
    hooks = {'core.nnedi3.nnedi3': '_joint_filter',
             'core.yadifmod.Yadifmod': '_joint_filter',
             'core.ffms2.Source': '_joint_source',
             'core.lsmas.LibavSMASHSource': '_joint_source',
             'core.std.LoadPlugin': '_joint_plugin'}

    def __init__(self):
        self.plugins = set()
        self.filters = []
        self.source_key = None
        self.calls = 0

    def visit_Call(self, node):
        self.generic_visit(node)
        name = ast.unparse(node.func)
        if name in self.hooks:
            node.args.insert(0, ast.Constant(name))
            node.func = ast.Name(self.hooks[name], ast.Load())
        return node

    def plugin(self, name, path, **kwargs):
        key = os.path.normcase(os.path.abspath(path))
        if key not in self.plugins:
            vs.core.std.LoadPlugin(path, **kwargs)
            self.plugins.add(key)

    def shared_filter(self, name, *args, **kwargs):
        # Reuse identical deinterlacers only when input nodes are identical.
        def matches(a, b):
            return a is b if isinstance(a, vs.VideoNode) else a == b
        for op, inputs, options, result in self.filters:
            if (op == name and len(args) == len(inputs) and options.keys() == kwargs.keys()
                    and all(matches(a, b) for a, b in zip(inputs, args))
                    and all(matches(options[k], kwargs[k]) for k in options)):
                return result
        func = getattr(getattr(vs.core, name.split('.')[1]), name.split('.')[2])
        result = func(*args, **kwargs)
        self.filters.append((name, args, kwargs, result))
        return result

    def source(self, name, *args, **kwargs):
        self.calls += 1
        key = name, args, kwargs
        if self.source_key is None:
            self.source_key = key
            read = getattr(getattr(vs.core, name.split('.')[1]), name.split('.')[2])
            self.clip = read(*args, **kwargs)
            self.clip.std.SetVideoCache(mode=1, fixedsize=1, maxsize=32)
        if key != self.source_key:
            raise Unsupported("Source filters or parameters differ")
        return self.clip

    def branch(self, job):
        self.calls = 0
        vs.clear_outputs()
        env = dict(__file__=job['path'], __name__='__vapoursynth__',
                   _joint_source=self.source, _joint_plugin=self.plugin, _joint_filter=self.shared_filter)
        tree = self.visit(ast.parse(job['script'], job['path']))
        exec(compile(ast.fix_missing_locations(tree), job['path'], 'exec'), env)
        v = vs.get_output(0)
        if hasattr(v, 'clip'):
            if v.alpha is not None:
                raise Unsupported('Alpha output')
            v = v.clip
        if self.calls != 1 or not isinstance(v, vs.VideoNode):
            raise Unsupported('Expected one shared video input')
        if (len(v), v.width, v.height, v.fps) != (
                job['frames'], job['width'], job['height'], Fraction(job['num'], job['den'])):
            raise Unsupported('Script output differs from prepared project')
        types = {vs.YUV420P8: '420mpeg2', vs.YUV420P10: '420p10'}
        props = v.get_frame(0).props
        if v.format.id not in types or props.get('_FieldBased', 0):
            raise Unsupported('Expected progressive 4:2:0 output')
        # Read the final branch, since resizing can change the sample aspect ratio.
        num, den = props.get('_SARNum', 0), props.get('_SARDen', 0)
        if num > 0 and den > 0:
            sar = Fraction(num, den)
            num, den = sar.numerator, sar.denominator
        else:
            num = den = 0
        job['clip'] = v
        job['header'] = (f'YUV4MPEG2 W{v.width} H{v.height} F{v.fps.numerator}:{v.fps.denominator} '
                         f'Ip A{num}:{den} C{types[v.format.id]}\n').encode()


def send(pipe, frame):
    pipe.write(b'FRAME\n')
    for i in range(3):
        plane = memoryview(frame[i])
        pipe.write(plane if plane.c_contiguous else plane.tobytes())


def feed(jobs, pipes, progress):
    # Schedule in presentation order, including 25/50 and 30000/1001 vs 60000/1001.
    clips = [job['clip'] for job in jobs]
    fps = max(v.fps for v in clips)
    steps = [int(fps / v.fps) for v in clips]
    ticks = max(len(v) * step for v, step in zip(clips, steps))
    pending = {}
    last = 0
    with ThreadPoolExecutor(len(jobs)) as pool:
        for n in range(ticks):
            for t in range(n, min(n + 6, ticks)):
                if t not in pending:
                    pending[t] = [(i, v.get_frame_async(t // step))
                                  for i, (v, step) in enumerate(zip(clips, steps))
                                  if t % step == 0 and t // step < len(v)]
            writes = [pool.submit(send, pipes[i].stdin, task.result()) for i, task in pending.pop(n)]
            for write in writes:
                write.result()
            if time.monotonic() - last >= 1:
                print(progress(n / ticks))
                last = time.monotonic()


def encode(jobs, stage, progress):
    pipes = []
    with ExitStack() as stack:
        try:
            for job in jobs:
                cmd = job['commands'][stage].replace(job['output'], job['staged'])
                log = stack.enter_context(open(job['output'] + f'.pass{stage+1}.log', 'wb'))
                log.write((cmd + '\n').encode())
                log.flush()
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
                pipes.append(proc)
                proc.stdin.write(job['header'])
            feed(jobs, pipes, progress)
            for proc in pipes:
                proc.stdin.close()
            for proc, job in zip(pipes, jobs):
                if proc.wait():
                    raise RuntimeError('Encoder failed: ' + job['output'])
        finally:
            for proc in pipes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()


def main(path):
    jobs = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    graph = Graph()
    try:
        for job in jobs:
            graph.branch(job)
        fps = max(j['clip'].fps for j in jobs)
        durations = []
        for job in jobs:
            v = job['clip']
            if fps / v.fps not in (1, 2):
                raise Unsupported('Unsupported frame rate combination')
            durations.append(len(v) / v.fps)
        if max(durations) - min(durations) > 2 / fps:
            raise Unsupported('Unequal durations')
    except Exception as error:
        print('Serial fallback:', repr(error))
        return 42
    stages = max(len(j['commands']) for j in jobs)
    # Keep incomplete files out of StaxRip's "skip existing video" path.
    for job in jobs:
        if job['commands'][-1].count(job['output']) != 1:
            print("Serial fallback: non-standard output path")
            return 42
        output = Path(job['output'])
        job['staged'] = str(output.with_name('joint-' + uuid.uuid4().hex + output.suffix))
    try:
        for stage in range(stages):
            current = [j for j in jobs if len(j['commands']) > stage]
            print(f'Pass {stage+1}/{stages}, {len(current)} outputs')
            # The host can mux completed branches once the next pass begins.
            print(f'JOINT_PASS={stage+1}', flush=True)
            encode(current, stage, lambda fraction: int(100 * (stage + fraction) / stages))
            finished = [j for j in current if len(j['commands']) == stage + 1]
            if not all(Path(j['staged']).stat().st_size for j in finished):
                raise RuntimeError('Empty encoder output')
            for job in finished:
                os.replace(job['staged'], job['output'])
    finally:
        for job in jobs:
            Path(job['staged']).unlink(missing_ok=True)
    print(100)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
