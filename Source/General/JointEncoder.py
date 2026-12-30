"""Shared VapourSynth video worker. Exit 42 only before any encoder starts."""
import ast
import ctypes
import json
import math
import os
import re
import subprocess
import sys
import time
import threading
import uuid
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from fractions import Fraction
from pathlib import Path
from queue import SimpleQueue

import vapoursynth as vs


class Unsupported(Exception):
    pass


def queue_depth(jobs):
    # Older plans predate the setting and used a six-tick queue.
    depth = jobs[0].get('queueDepth', 6)
    if type(depth) is not int or not 1 <= depth <= 32 or any(
            j.get('queueDepth', 6) != depth for j in jobs):
        raise ValueError('Expected one joint queue depth of 1 to 32 frames')
    return depth


def queue_label(job):
    mode = 'auto' if job.get('queueAuto') else 'manual' if 'queueDepth' in job else 'legacy'
    return f"queue depth {job.get('queueDepth', 6)} frames ({mode})"


class DirectReader:
    """One sequential decode per pass, with bounded filter lookahead."""
    def __init__(self, spec, stage, depth=6):
        self.spec = spec
        # Keep earlier requests alive even if VS schedules the newest first.
        # Reserve eight slots for sequential decode prefetch and the current frame.
        self.window = max(32, depth + 8)
        self.frames = {}
        self.next = 0
        self.lock = threading.Lock()
        self.width, self.height = spec['width'], spec['height']
        self.prefetch = ThreadPoolExecutor(1)
        cmd = [spec['ffmpeg'], '-nostdin', '-v', 'error', '-xerror', '-noautorotate', '-i', spec['source'],
               '-map', '0:v:0', '-fps_mode', 'passthrough', '-pix_fmt', '+' + spec.get('pixel', 'yuv420p'),
               '-c:v', 'rawvideo', '-threads:v', '1', '-f', 'rawvideo', 'pipe:1']
        if not stage and spec.get('wave'):
            cmd += ['-map', '0:a:0', '-c:a', 'pcm_s16le', '-rf64', 'auto', spec['wave']]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)

    def source(self):
        s = self.spec
        fmt = getattr(vs, s.get('vsFormat', 'YUV420P8'))
        base = vs.core.std.BlankClip(width=self.width, height=self.height, format=fmt,
                                     length=s['frames'], fpsnum=s['num'], fpsden=s['den'])
        props = s.get('props') or dict(_ChromaLocation=0, _Matrix=2, _Primaries=2, _Transfer=2)
        base = base.std.SetFrameProps(_FieldBased=s['field'], _SARNum=s.get('sarX', 1),
                                      _SARDen=s.get('sarY', 1), **props)
        self.template = base.get_frame(0)
        print(f'Direct Source: FFmpeg -> {base.format.name} {self.width}x{self.height} {base.fps} fps')
        return base.std.ModifyFrame(clips=base, selector=self.read)

    def decode(self, index):
        # Read straight into VS-owned memory, avoiding a second full-frame copy.
        out = self.template.copy()
        for plane in range(3):
            view = memoryview(out[plane])
            if view.c_contiguous:
                size = self.proc.stdout.readinto(view.cast('B'))
            else:
                # VS may pad rows for SIMD. Rawvideo has no row padding.
                data = self.proc.stdout.read(view.nbytes)
                size = len(data)
                if size == view.nbytes:
                    ptr = out.get_write_ptr(plane).value
                    row = view.shape[1] * view.itemsize
                    for y in range(view.shape[0]):
                        ctypes.memmove(ptr + y * view.strides[0], data[y*row:(y+1)*row], row)
            if size != view.nbytes:
                raise RuntimeError(f'Direct Source ended at frame {index}, expected {self.spec["frames"]}')
        return out

    def read(self, n, f):
        with self.lock:
            if n > self.next + self.window - 8:
                raise RuntimeError('Direct Source cannot seek forward')
            while self.next < min(n + 7, self.spec['frames']):
                self.frames[self.next] = self.prefetch.submit(self.decode, self.next)
                self.frames.pop(self.next - self.window, None)
                self.next += 1
            if n not in self.frames:
                raise RuntimeError('Direct Source requires sequential filters')
            frame = self.frames[n]
        return frame.result().copy()

    def verify(self):
        self.prefetch.shutdown()
        for frame in self.frames.values():
            frame.result()
        if self.next != self.spec['frames'] or self.proc.stdout.read(1):
            raise RuntimeError('Direct Source frame count mismatch. Retry with FFMS2.')
        if self.proc.wait():
            raise RuntimeError('Direct Source FFmpeg decode failed')
        print(f'Direct Source verified {self.next} frames')

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.prefetch.shutdown(cancel_futures=True)
        self.proc.wait()
        self.proc.stdout.close()
        self.frames.clear()



# Only standard ASS v4+ and the default SubText blend are eligible. A colour
# override can change chroma rounding even when its position never changes.
_STYLE_FIELDS = ('name fontname fontsize primarycolour secondarycolour outlinecolour '
                 'backcolour bold italic underline strikeout scalex scaley spacing angle '
                 'borderstyle outline shadow alignment marginl marginr marginv encoding').split()
_EVENT_FIELDS = 'layer start end style name marginl marginr marginv effect text'.split()
_STATIC_TAGS = re.compile(r'\{(?:\\(?:an[1-9]|[bius][01]|pos\(\d+,\d+\)|fs\d+|bord\d+|shad\d+))+\}')


def _ass_time(value):
    match = re.fullmatch(r'(\d+):([0-5]\d):([0-5]\d)\.(\d\d)', value.strip())
    if not match:
        raise ValueError('ambiguous ASS time')
    h, m, s, cs = map(int, match.groups())
    return Fraction(((h * 60 + m) * 60 + s) * 100 + cs, 100)


def _gray(value):
    return (bool(re.fullmatch(r'&H[0-9a-fA-F]{8}', value))
            and value[-6:-4] == value[-4:-2] == value[-2:])


def subtitle_spans(text, fps, length):
    """Half-open CFR intervals. Any unsafe active event vetoes caching."""
    if '\0' in text or fps <= 0:
        raise ValueError('unsupported subtitle input')
    styles = {}
    sections = set()
    section = ''
    fields = None
    changes = defaultdict(list)
    edges = {0, length}
    guards = set()
    for line in text.split('\n'):
        line = line.strip()
        if not line or line.startswith(';'):
            continue
        if line.startswith('['):
            section = line.lower()
            if section in sections or '[events]' in sections:
                raise ValueError('ambiguous ASS sections')
            sections.add(section)
            fields = None
            continue
        key, sep, body = line.partition(':')
        key = key.lower()
        if section == '[script info]':
            if key == 'timer' and not re.fullmatch(r'100(?:\.0+)?', body.strip()):
                raise ValueError('nonstandard ASS timer')
            if key == 'scripttype' and body.strip().lower() != 'v4.00+':
                raise ValueError('unsupported ASS version')
        if section not in ('[v4+ styles]', '[events]'):
            continue
        if not sep:
            raise ValueError('invalid ASS record')
        if key == 'format':
            expected = _STYLE_FIELDS if section == '[v4+ styles]' else _EVENT_FIELDS
            layout = [f.strip().lower() for f in body.split(',')]
            if section == '[v4+ styles]' and layout == _STYLE_FIELDS + ['blur']:
                expected = layout
            if fields or layout != expected:
                raise ValueError(f'unknown ASS layout in {section}')
            fields = expected
            continue
        if key == 'comment':
            continue
        if not fields:
            raise ValueError('missing ASS format')
        values = [s.strip() for s in body.split(',', len(fields) - 1)]
        # Some editors append a static Blur column but omit its value on
        # individual styles. SubText still reads the unmodified ASS file.
        if fields[-1] == 'blur':
            if len(values) == len(fields) - 1:
                values.append('')
            elif values[-1] and not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', values[-1]):
                raise ValueError('invalid ASS style Blur')
        if len(values) != len(fields):
            raise ValueError('incomplete ASS record')
        row = dict(zip(fields, values))
        if section == '[v4+ styles]':
            name = row['name']
            if key != 'style' or not name or name in styles:
                raise ValueError('ambiguous ASS style')
            # SecondaryColour only appears in karaoke, which always goes native.
            styles[name] = all(_gray(row[c]) for c in ('primarycolour', 'outlinecolour', 'backcolour'))
            continue
        if key != 'dialogue':
            raise ValueError('unknown ASS event')
        start, end = (_ass_time(row[k]) * fps for k in ('start', 'end'))
        if start >= end:
            raise ValueError('invalid ASS duration')
        plain = _STATIC_TAGS.sub('', row['text'])
        unsafe = (not styles.get(row['style']) or bool(row['effect'])
                  or bool(re.search(r'[{}]|\\(?![Nnh])', plain)))
        for t, delta in ((start, 1), (end, -1)):
            k = math.ceil(t)
            if k > length:
                continue
            changes[k].append((delta, unsafe))
            edges.add(k)
            # Avoid making assumptions about the renderer's timestamp rounding.
            if t.denominator != 1 or fps.denominator != 1:
                for frame in (k - 1, k):
                    if 0 <= frame < length:
                        guards.add(frame)
                        edges.update((frame, frame + 1))
    if section != '[events]' or not fields or not styles:
        raise ValueError('incomplete ASS file')
    active = unsafe_count = 0
    spans = []
    boundaries = sorted(edges)
    for first, end in zip(boundaries, boundaries[1:]):
        for delta, unsafe in changes[first]:
            active += delta
            unsafe_count += delta * unsafe
        mode = 'native' if unsafe_count or first in guards else 'static' if active else 'empty'
        spans.append((first, end, mode))
    return spans


def _cached_subtitles(clip, path, spans):
    # Each branch owns its layers. Freeze only the overlay, never the video.
    rgb = vs.core.sub.TextFile(clip, path, blend=False)
    rgb.std.SetVideoCache(mode=1, fixedsize=1, maxsize=4)
    mask = rgb.std.PropToClip(prop='_Alpha')
    # Match SubText R5's blendSubtitles order, including intermediate rounding.
    overlay = rgb.std.PreMultiply(alpha=mask).resize.Bicubic(format=clip.format.id, matrix_s='709')
    if clip.format.id == vs.YUV420P10:
        mask = mask.resize.Bicubic(format=vs.GRAY10)
    starts, lasts = map(list, zip(*[(i, j - 1) for i, j, m in spans if m == 'static']))

    def freeze(layer):
        layer.std.SetVideoCache(mode=1, fixedsize=1, maxsize=4)
        return layer.std.FreezeFrames(first=starts, last=lasts, replacement=starts)

    cached = vs.core.std.MaskedMerge(clip, freeze(overlay), freeze(mask), premultiplied=True)
    if len(starts) == len(spans):
        return cached
    routes = {'static': cached, 'empty': clip, 'native': vs.core.sub.TextFile(clip, path)}
    boundaries = [i for i, _, _ in spans]
    return clip.std.FrameEval(lambda n: routes[spans[bisect_right(boundaries, n) - 1][2]])


def text_file(_name, *args, **kwargs):
    # Preserve all native behaviour for custom parameters and other formats.
    native = vs.core.sub.TextFile
    if len(args) <= 2 and len(args) + len(kwargs) == 2 and kwargs.keys() <= {'clip', 'file'}:
        clip = args[0] if args else kwargs.get('clip')
        path = args[1] if len(args) == 2 else kwargs.get('file')
        # Only use the separately converted layers at tested sizes.
        if (isinstance(path, str) and path.lower().endswith('.ass')
                and isinstance(clip, vs.VideoNode) and clip.format is not None
                and (clip.width, clip.height) in ((1280, 720), (1920, 1080), (3840, 2160))
                and clip.format.id in (vs.YUV420P8, vs.YUV420P10) and clip.fps > 0):
            try:
                spans = subtitle_spans(Path(path).read_text(encoding='utf-8-sig'), clip.fps, len(clip))
                counts = Counter()
                for first, end, mode in spans:
                    counts[mode] += end - first
                if counts['static']:
                    result = _cached_subtitles(clip, path, spans)
                    print(f"ASS {clip.width}x{clip.height} {clip.format.bits_per_sample}bit: "
                          f"{counts['static']} cached, {counts['native']} native, {counts['empty']} empty")
                    return result
            except (OSError, ValueError, OverflowError, TypeError, AttributeError, vs.Error) as exc:
                print('ASS cache unavailable, using native SubText:', ascii(str(exc)))
    return native(*args, **kwargs)


class Graph(ast.NodeTransformer):
    """Intercept only source and plugin calls. Keep each template's own globals."""
    hooks = {'core.nnedi3.nnedi3': '_joint_filter',
             'core.sub.TextFile': '_joint_text',
             'core.yadifmod.Yadifmod': '_joint_filter',
             'core.resize.Bicubic': '_joint_filter',
             'core.std.SetFrameProps': '_joint_filter',
             'core.ffms2.Source': '_joint_source',
             'core.lsmas.LibavSMASHSource': '_joint_source',
             'core.std.LoadPlugin': '_joint_plugin'}

    def __init__(self, direct=None):
        self.direct = direct
        self.plugins = set()
        self.filters = []
        self.source_key = None
        self.calls = 0

    def visit_Call(self, node):
        self.generic_visit(node)
        name = ast.unparse(node.func)
        if name in ('clip.resize.Bicubic', 'clip.std.SetFrameProps'):
            node.args.insert(0, ast.Name('clip', ast.Load()))
            name = 'core' + name[4:]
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
        # Never merge different source nodes or e.g. integer and float frame props.
        def matches(a, b):
            if a is b:
                return True
            return type(a) is type(b) and isinstance(a, (int, float, str, bytes)) and a == b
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
            if self.direct:
                if (name != 'core.ffms2.Source' or args != (self.direct.spec['source'],)
                        or set(kwargs) - {'cachefile'}):
                    raise Unsupported('Custom source parameters')
                self.clip = self.direct.source()
            else:
                read = getattr(getattr(vs.core, name.split('.')[1]), name.split('.')[2])
                self.clip = read(*args, **kwargs)
            self.clip.std.SetVideoCache(mode=1, fixedsize=1, maxsize=self.direct.window if self.direct else 32)
        if key != self.source_key:
            raise Unsupported("Source filters or parameters differ")
        return self.clip

    def branch(self, job):
        self.calls = 0
        vs.clear_outputs()
        env = dict(__file__=job['path'], __name__='__vapoursynth__',
                   _joint_source=self.source, _joint_plugin=self.plugin, _joint_filter=self.shared_filter,
                   _joint_text=text_file)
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
    wall = cpu = 0.0
    pipe.write(b'FRAME\n')
    for i in range(3):
        plane = memoryview(frame[i])
        data = plane if plane.c_contiguous else plane.tobytes()
        start = time.monotonic()
        before = time.thread_time()
        pipe.write(data)
        cpu += time.thread_time() - before
        wall += time.monotonic() - start
    return wall, cpu, time.monotonic()


def feed_summary(job, stage):
    # Off-CPU time inside write is an estimate: it includes OS scheduling delays.
    blocked = max(0, job['write_wall'] - job['write_cpu'])
    duration = job['last_sent'] - job['feed_start']
    speed = job['sent'] / duration if duration > 0 else 0
    return (f'Feed pass {stage+1}: {job["sent"]} frames, {speed:.2f} fps avg'
            f' | frame wait {job["frame_wait"]:.3f}s | pipe write {job["write_wall"]:.3f}s'
            f' | blocked est. {blocked:.3f}s | {queue_label(job)}')


def clock_text(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f'{minutes // 60:02}:{minutes % 60:02}:{seconds:02}'


def cpu_time(proc):
    # Use the existing Windows process handle, without polling the process list.
    handle = -1 if proc is None else getattr(proc, '_handle', None)
    if handle is None or os.name != 'nt':
        return None
    times = (ctypes.c_ulonglong * 4)()
    if ctypes.windll.kernel32.GetProcessTimes(ctypes.c_void_p(int(handle)),
            *(ctypes.byref(times, i * 8) for i in range(4))):
        return (times[2] + times[3]) / 1e7


def encoder_stats(path):
    # NVEncC and x264 use carriage returns. Never scan the entire growing log.
    try:
        with open(path, 'rb') as log:
            log.seek(max(0, log.seek(0, 2) - 4096))
            lines = log.read().decode('ascii', 'ignore').splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        match = re.search(r'(\d+)(?:/\d+)? frames?(?:[:,]| @)\s*(\d+(?:\.\d+)?) fps', line)
        if match:
            rate = re.search(r'[\d.]+ kb/s|[\d.]+ kbps', line)
            gpu = re.search(r'GPU [\d.]+%(?:, VE [\d.]+%)?', line)
            return int(match[1]), float(match[2]), rate[0] if rate else '', gpu[0] if gpu else ''


def monitor(jobs, pipes, stage, started, stop):
    processes = [None] + pipes
    previous = [None] * len(processes)
    last = begin = time.monotonic()
    updates = [(None, begin)] * len(processes)
    counts = [0] * len(processes)
    while True:
        now = time.monotonic()
        elapsed = now - begin
        loads = []
        for i, proc in enumerate(processes):
            sample = cpu_time(proc)
            load = '--'
            if previous[i] is not None and sample is not None and now > last:
                percent = (sample - previous[i]) * 100 / (now - last) / (os.cpu_count() or 1)
                load = f'{percent:.1f}%'
            loads.append(load)
            previous[i] = sample
        rows = [f'Elapsed {clock_text(now-started)}   Pass {stage+1} elapsed {clock_text(elapsed)}'
                f'   Shared worker CPU {loads[0]}']
        for i, job in enumerate(jobs, 1):
            total = job['frames']
            stats = encoder_stats(job['log'])
            if stats:
                count, fps, rate, gpu = stats
                source = 'encoded'
            else:
                count = job['sent']
                fps = count / elapsed if elapsed >= 1 else 0
                rate = gpu = ''
                source = 'sent'
            if updates[i][0] != (source, count):
                updates[i] = ((source, count), now)
            age = now - updates[i][1]
            eta = '--:--:--'
            if age >= 5:
                eta = f'no new frames for {int(age)}s'
            elif count >= total:
                eta = 'finishing'
            elif fps > 0 and elapsed >= 2:
                eta = clock_text(math.ceil((total-count)/fps))
            name = Path(job['output']).name
            label = job.get('encoder', 'Encoder')
            rows.append(f'#{job["number"]} {label}   {name}')
            rows.append(f'  {count}/{total} {source} ({100*count/total:.1f}%)   {fps:.2f} fps'
                        f'   CPU {loads[i]}   Pass left: {eta}   {rate}'.rstrip())
            sent = job['sent']
            speed = (sent - counts[i]) / (now - last) if now > last else 0
            counts[i] = sent
            blocked = max(0, job['write_wall'] - job['write_cpu'])
            rows.append(f'  Feed {speed:.1f} fps | Frame wait {job["frame_wait"]:.2f}s'
                        f' | Pipe blocked ~{blocked:.2f}s' + (f' | Device (shared): {gpu}' if gpu else ''))
        last = now
        sys.stdout.write('JOINT_STATS=' + json.dumps('\n'.join(rows)) + '\n')
        sys.stdout.flush()
        if stop.wait(1):
            return


def write_next(job, pipe, task, stop):
    start = time.monotonic()
    while not stop.is_set():
        try:
            frame = task.result(timeout=0.25)
            break
        except TimeoutError:
            if task.done():
                frame = task.result()
                break
    else:
        return
    job['frame_wait'] += time.monotonic() - start
    try:
        wall, cpu, job['last_sent'] = send(pipe, frame)
    except OSError as exc:
        raise RuntimeError(f'Encoder pipe failed for {job["output"]}, see {job["log"]}: {exc}') from exc
    job['write_wall'] += wall
    job['write_cpu'] += cpu
    job['sent'] += 1


def feed(jobs, pipes, progress):
    depth = queue_depth(jobs)
    # Schedule in presentation order, including 25/50 and 30000/1001 vs 60000/1001.
    clips = [job['clip'] for job in jobs]
    fps = max(v.fps for v in clips)
    steps = [int(fps / v.fps) for v in clips]
    ticks = max(len(v) * step for v, step in zip(clips, steps))
    pending = deque()
    completed = SimpleQueue()
    stop = threading.Event()
    last = 0
    with ExitStack() as stack:
        # One FIFO writer per pipe. Bound the lead over the slowest branch to
        # the configured number of ticks on the fastest output's timeline.
        writers = [stack.enter_context(ThreadPoolExecutor(1)) for _ in jobs]
        try:
            for n in range(ticks):
                batch = set()
                for i, (clip, step) in enumerate(zip(clips, steps)):
                    if n % step == 0 and n // step < len(clip):
                        task = clip.get_frame_async(n // step)
                        write = writers[i].submit(write_next, jobs[i], pipes[i].stdin, task, stop)
                        batch.add(write)
                        write.add_done_callback(completed.put)
                pending.append(batch)
                while len(pending) >= depth or (pending and n == ticks - 1):
                    # Surface failures from ANY lane, even if the first pipe is blocked.
                    while pending[0]:
                        done = completed.get()
                        done.result()
                        for group in pending:
                            group.discard(done)
                    pending.popleft()
                if time.monotonic() - last >= 1:
                    sys.stdout.write(str(progress(max(0, n - len(pending)) / ticks)) + '\n')
                    last = time.monotonic()
        except BaseException:
            # Release blocked writes before the executor context waits for its threads.
            stop.set()
            for proc in pipes:
                if proc.poll() is None:
                    proc.kill()
            raise


def encode(jobs, stage, progress, started):
    pipes = []
    with ExitStack() as stack:
        try:
            for job in jobs:
                cmd = job['commands'][stage].replace(job['output'], job['staged'])
                job.update(sent=0, frame_wait=0.0, write_wall=0.0, write_cpu=0.0)
                job['log'] = job['output'] + f'.pass{stage+1}.log'
                log = stack.enter_context(open(job['log'], 'wb'))
                log.write((cmd + '\n').encode())
                log.flush()
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
                pipes.append(proc)
                proc.stdin.write(job['header'])
            begin = time.monotonic()
            for job in jobs:
                job['feed_start'] = job['last_sent'] = begin
            stop = threading.Event()
            reporter = threading.Thread(target=monitor, args=(jobs, pipes, stage, started, stop), daemon=True)
            reporter.start()
            stack.callback(reporter.join)
            stack.callback(stop.set)
            feed(jobs, pipes, progress)
            for proc in pipes:
                proc.stdin.close()
            for proc, job in zip(pipes, jobs):
                if proc.wait():
                    raise RuntimeError('Encoder failed: ' + job['output'])
                with open(job['log'], 'ab') as log:
                    log.write(('\n' + feed_summary(job, stage) + '\n').encode())
        finally:
            for proc in pipes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                # A failed buffered write can otherwise flush again during GC.
                with suppress(OSError):
                    proc.stdin.close()


def main(path):
    jobs = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    with ExitStack() as stack:
        return run(jobs, stack)


def run(jobs, stack):
    depth = queue_depth(jobs)
    print('Joint encoding ' + queue_label(jobs[0]), flush=True)
    spec = jobs[0].get('direct')
    def reader(stage):
        if spec:
            result = DirectReader(spec, stage, depth)
            stack.callback(result.close)
            return result
    try:
        graph = Graph(reader(0))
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
    for number, job in enumerate(jobs, 1):
        job['number'] = number
        if job['commands'][-1].count(job['output']) != 1:
            print("Serial fallback: non-standard output path")
            return 42
        output = Path(job['output'])
        token = uuid.UUID(job['stageId']) if 'stageId' in job else uuid.uuid4()
        job['staged'] = str(output.with_name('joint-' + token.hex + output.suffix))
    started = time.monotonic()
    try:
        for stage in range(stages):
            current = [j for j in jobs if len(j['commands']) > stage]
            if stage and spec:
                # Fresh nodes prevent cached frames leaking across sequential passes.
                previous = graph.plugins
                graph = Graph(reader(stage))
                graph.plugins = previous
                for job in current:
                    graph.branch(job)
            print(f'Pass {stage+1}/{stages}, {len(current)} outputs')
            # The host can mux completed branches once the next pass begins.
            print(f'JOINT_PASS={stage+1}', flush=True)
            encode(current, stage, lambda fraction: int(100 * (stage + fraction) / stages), started)
            if spec:
                graph.direct.verify()
                graph.direct.frames.clear()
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
