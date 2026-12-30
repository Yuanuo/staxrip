"""ASS routing and cache safety tests. Run with portable VapourSynth Python."""
import os
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import vapoursynth as vs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Source" / "General"))
import JointEncoder as worker


HEADER = """[Script Info]
ScriptType: v4.00+
[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,20,1
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""


def event(text, start='00.00', end='01.00', style='Default', effect=''):
    return f'Dialogue: 0,0:00:{start},0:00:{end},{style},,0,0,0,{effect},{text}\n'


def spans(events, header=HEADER):
    return worker.subtitle_spans(header + events, Fraction(25), 50)


class SubtitleTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv('STAXRIP_SUBTEXT_DLL'), 'set STAXRIP_SUBTEXT_DLL for pixel tests')
    def test_blurred_edges_match_native(self):
        if not hasattr(vs.core, 'sub'):
            vs.core.std.LoadPlugin(os.environ['STAXRIP_SUBTEXT_DLL'], altsearchpath=True)
        header = HEADER.replace('Encoding', 'Encoding, Blur').replace(',20,1\n', ',20,1,10\n')
        header = header.replace('[Script Info]', '[Script Info]\nPlayResX: 1920\nPlayResY: 1080')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'edges.ass'
            path.write_text(header + event('Blur test 043'), encoding='utf-8-sig')
            for width, height in ((640, 360), (854, 480), (962, 542), (540, 960),
                                  (720, 576), (1280, 960), (1920, 1440),
                                  (1280, 720), (1920, 1080), (3840, 2160)):
                for fmt in (vs.YUV420P8, vs.YUV420P10):
                    with self.subTest(size=(width, height), fmt=fmt):
                        self.check_blend(path, width, height, fmt)

    def check_blend(self, path, width, height, fmt):
        clip = vs.core.std.BlankClip(width=width, height=height, format=fmt, length=50,
                                    fpsnum=25, fpsden=1, color=[77, 124, 136])
        if width == 720:
            clip = clip.std.SetFrameProps(_SARNum=16, _SARDen=15, _Matrix=5)
        ref = vs.core.sub.TextFile(clip, str(path))
        with patch.object(worker, '_cached_subtitles', wraps=worker._cached_subtitles) as cache:
            result = worker.text_file('', clip, str(path))
            cache.assert_called_once()
        self.assertNotEqual(bytes(ref.get_frame(0)[0]), bytes(clip.get_frame(0)[0]))
        for n in (0, 12, 24, 25):
            a, b = ref.get_frame(n), result.get_frame(n)
            for plane in range(3):
                self.assertTrue(bytes(a[plane]) == bytes(b[plane]), (fmt, n, plane))

    def test_optional_trailing_style_blur(self):
        header = HEADER.replace('Encoding', 'Encoding, Blur')
        for suffix in ('', ',', ',10', ',2.5'):
            style = header.replace(',20,1\n', ',20,1' + suffix + '\n')
            self.assertEqual(spans(event('x'), style), spans(event('x')))
            self.assertEqual(spans(event(r'{\move(1,2,3,4)}x'), style)[0][2], 'native')
            self.assertEqual(spans(event('x'), style.replace('&H00FFFFFF', '&H000000FF'))[0][2], 'native')
        for invalid in (header.replace('Blur', 'Unknown'), header.replace(',20,1\n', ',20,1,3,4\n'),
                        header.replace(',20,1\n', ',20\n')):
            with self.assertRaises(ValueError):
                spans(event('x'), invalid)

    def test_static_boundaries_and_blank(self):
        self.assertEqual(spans(event(r'{\an8}静态\N字幕') + event('second', '01.00', '01.04')),
                         [(0, 25, 'static'), (25, 26, 'static'), (26, 50, 'empty')])

    def test_overlay_interrupts_static_interval(self):
        for tag in [r'\move(1,2,3,4)', r'\fad(100,200)', r'\t(\fs90)', r'\k12',
                    r'\1c&HFF00FF&', r'\rOther', r'\unknown', r'\blur2']:
            with self.subTest(tag=tag):
                self.assertEqual(spans(event('base') + event('{'+tag+'}top', '00.20', '00.80')),
                                 [(0, 5, 'static'), (5, 20, 'native'),
                                  (20, 25, 'static'), (25, 50, 'empty')])

    def test_unsafe_styles_effects_and_times(self):
        for colour in ('&H00FFFFFF', '&H00000000', '&H80000000'):
            self.assertEqual(spans(event('x'), HEADER.replace(colour, '&H00FFAA33'))[0][2], 'native')
        self.assertEqual(spans(event('x', effect='Banner'))[0][2], 'native')
        self.assertEqual(spans(event('x', style='undefined'))[0][2], 'native')
        self.assertEqual(spans(event('x', end='00.13')),
                         [(0, 3, 'static'), (3, 4, 'native'), (4, 5, 'native'), (5, 50, 'empty')])
        routes = worker.subtitle_spans(HEADER + event('x'), Fraction(30000, 1001), 60)
        self.assertEqual(sum(j-i for i, j, _ in routes), 60)
        self.assertIn((29, 30, 'native'), routes)

    def test_malformed_file_is_not_optimized(self):
        for text in ('bad data', HEADER + event('x', end='00.00'),
                     HEADER + event('x', start='99.00'), HEADER + 'unexpected',
                     HEADER.replace('ScriptType:', 'Timer: 70\nScriptType:') + event('x'),
                     HEADER.replace('Start,End', 'End,Start') + event('x')):
            with self.subTest(text=text[-30:]), self.assertRaises(ValueError):
                worker.subtitle_spans(text, Fraction(25), 50)

    def test_preserve_native_calls_and_errors(self):
        clip = vs.core.std.BlankClip(width=1280, height=720, format=vs.YUV420P8,
                                    fpsnum=25, fpsden=1, length=50)
        unsupported = clip.std.BlankClip(format=vs.YUV444P8)
        native = Mock(return_value=clip)
        core = SimpleNamespace(sub=SimpleNamespace(TextFile=native))
        with tempfile.TemporaryDirectory() as folder, patch.object(worker.vs, 'core', core):
            path = Path(folder) / 'test.ass'
            path.write_text(HEADER + event('x'), encoding='utf-8-sig')
            with patch.object(worker, '_cached_subtitles', side_effect=vs.Error('filter failed')) as cache:
                worker.text_file('', clip, str(path), blend=False)
                native.assert_called_once_with(clip, str(path), blend=False)
                worker.text_file('', unsupported, str(path))
                native.assert_called_with(unsupported, str(path))
                cache.assert_not_called()
                self.assertIs(worker.text_file('', clip, str(path)), clip)
                cache.assert_called_once()
                path.write_bytes(b'\xff\xfe')
                self.assertIs(worker.text_file('', clip, str(path)), clip)
                path.unlink()
                native.side_effect = vs.Error('missing file')
                with self.assertRaisesRegex(vs.Error, 'missing file'):
                    worker.text_file('', clip, str(path))
                cache.assert_called_once()


if __name__ == '__main__':
    unittest.main()
