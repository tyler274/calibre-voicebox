"""Offline unit tests for ElyOS integration contracts (DAB-1033, DAB-1025).

Runs under both ``python3 -W error -B -m unittest`` and ``calibre-debug``.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest

_root = Path(__file__).resolve().parents[1]
_pkg = ModuleType('_elyos_bridge_test')
_pkg.__path__ = [str(_root)]
sys.modules[_pkg.__name__] = _pkg

from _elyos_bridge_test import director, elyos_bridge as eb, fictionary
try:
    from _elyos_bridge_test import readalong
except ImportError:  # Bare stdlib Python without lxml (calibre-debug always provides lxml).
    readalong = None


class TestElyosBridgeContracts(unittest.TestCase):
    def test_api_contract_and_route_validation(self) -> None:
        digest = 'a' * 64
        contract = eb.build_api_contract(digest)
        raw = eb.render_api_contract_json(contract)
        parsed = json.loads(raw)
        self.assertEqual(
            list(parsed.keys()),
            [
                'schema',
                'route_base',
                'chapters_endpoint',
                'seek_endpoint',
                'tooltips_endpoint',
                'bundle_sha256',
            ],
        )
        self.assertEqual(parsed['schema'], 'elysian.book_web_reader_api.v1')
        self.assertEqual(parsed['seek_endpoint'], '/elysian/book/api/seek')
        self.assertEqual(parsed['bundle_sha256'], digest)

        for bad_route in ('', 'elysian/book', '//evil.example', '/a/../b', '/a b', '/a<script>'):
            with self.assertRaises(eb.ElyosContractError):
                eb.build_api_contract(digest, route_base=bad_route)
        for bad_digest in ('', 'A' * 64, 'a' * 63, 'g' * 64):
            with self.assertRaises(eb.ElyosContractError):
                eb.build_api_contract(bad_digest)

    def test_escape_and_href_sanitization_match_web_reader(self) -> None:
        dirty = '<script>alert("x")</script>`\'&\x00\x07\t\n'
        clean = eb.escape_html_strict(dirty)
        self.assertTrue(eb.is_escaped_html_safe(clean))
        self.assertNotIn('\x00', clean)
        self.assertNotIn('\x07', clean)
        self.assertIn('&#96;', clean)
        self.assertIn('\t\n', clean)

        for ok_url in ('#cue-1', '/elysian/book/ch1', 'https://example.org/p', 'HTTP://example.org'):
            self.assertTrue(eb.is_safe_href(ok_url), ok_url)
            self.assertEqual(eb.sanitize_href(ok_url), ok_url)
        for bad_url in (
            '',
            'javascript:alert(1)',
            'data:text/html,<script>',
            'vbscript:msgbox(1)',
            '//evil.example/x',
            'https://example.org/a b',
            'https://example.org/"x',
            'https://example.org/`x',
            'https://example.org/a\\b',
        ):
            self.assertFalse(eb.is_safe_href(bad_url), bad_url)
            self.assertEqual(eb.sanitize_href(bad_url), '#')

    def test_readalong_timeline_seek_parity(self) -> None:
        if readalong is not None:
            passages = [
                readalong.Passage(0, ('k1',), 'Ch 1', 'Opening line.', 'Source'),
                readalong.Passage(1200, ('k1',), 'Ch 1', 'Study note.', 'Commentary'),
                readalong.Passage(2500, ('k2',), 'Ch 1', 'Equation warning.', 'Warning'),
            ]
            timeline = readalong.Timeline('/tmp/demo.m4b', 'd' * 64, passages)
        else:
            from bisect import bisect_right

            passages = [
                SimpleNamespace(start=0, keys=('k1',), chapter='Ch 1', text='Opening line.', kind='Source'),
                SimpleNamespace(start=1200, keys=('k1',), chapter='Ch 1', text='Study note.', kind='Commentary'),
                SimpleNamespace(start=2500, keys=('k2',), chapter='Ch 1', text='Equation warning.', kind='Warning'),
            ]
            starts = [p.start for p in passages]
            timeline = SimpleNamespace(
                rows=passages,
                starts=starts,
                index=lambda ms: max(0, bisect_right(starts, ms) - 1),
            )

        self.assertEqual(
            eb.seek_timeline_api(timeline, 0),
            {'query_ms': 0, 'anchor_id': 'k1', 'start_ms': 0, 'end_ms': 1199},
        )
        self.assertEqual(
            eb.seek_timeline_api(timeline, 1500),
            {'query_ms': 1500, 'anchor_id': 'k1', 'start_ms': 1200, 'end_ms': 2499},
        )
        self.assertEqual(
            eb.seek_timeline_api(timeline, 3000),
            {'query_ms': 3000, 'anchor_id': 'k2', 'start_ms': 2500, 'end_ms': None},
        )
        for bad_ms in (-1, True, 1 << 31):
            with self.assertRaises(eb.ElyosContractError):
                eb.seek_timeline_api(timeline, bad_ms)

    def test_director_fictionary_math_tooltip_parity(self) -> None:
        plan = director.NarrationPlan(
            cast={'Narrator': 'aha', '<Evil>': 'omnivoice'},
            cues={'1.1.0': {'mood': 'neutral'}},
            overrides={},
            pronunciations={'Euler': 'oiler'},
        )
        summary = eb.export_director_plan_summary(plan)
        self.assertEqual(summary['cast_count'], 2)
        self.assertEqual(summary['cue_count'], 1)
        self.assertIn('&lt;Evil&gt;', summary['characters'])

        plain_def = fictionary._plain('<script>bad()</script><p>Keeper of the <i>gate</i></p>')
        fic_tt = eb.tooltip_from_fictionary('fic-1', 'Gatekeeper', plain_def, 'javascript:alert(1)')
        self.assertEqual(fic_tt['safe_href'], '#')
        self.assertIn('role="tooltip"', fic_tt['html_fragment'])
        self.assertIn('calibre-voicebox::fictionary', fic_tt['html_fragment'])
        self.assertNotIn('<script>', fic_tt['html_fragment'])

        reading = SimpleNamespace(text='x squared plus 1', warning='check <bounds>')
        try:
            from _elyos_bridge_test import math_speech
            reading = math_speech.Reading(text=reading.text, warning=reading.warning)
        except ImportError:
            pass
        math_tt = eb.tooltip_from_math_reading('eq-1', 'Eq 1', reading, 'https://example.org/eq1')
        self.assertEqual(math_tt['safe_href'], 'https://example.org/eq1')
        self.assertIn('review-warning', math_tt['html_fragment'])
        self.assertIn('&lt;bounds&gt;', math_tt['html_fragment'])

    def test_omnivoice_commercial_license_gate_fail_closed(self) -> None:
        nc = eb.resolve_voice_profile('omnivoice', 'non_commercial')
        self.assertEqual(nc.license_spdx, 'CC-BY-NC-4.0')
        self.assertFalse(nc.commercial_ok)

        with self.assertRaises(eb.LicenseGateError):
            eb.resolve_voice_profile('omnivoice', 'commercial')

        fb = eb.resolve_voice_profile('omnivoice', 'commercial', allow_fallback=True)
        self.assertEqual(fb.profile_id, 'aha')
        self.assertTrue(fb.commercial_ok)

        with self.assertRaises(eb.LicenseGateError):
            eb.resolve_voice_profile(
                'omnivoice', 'commercial', allow_fallback=True, fallback_id='omnivoice',
            )
        with self.assertRaises(eb.LicenseGateError):
            eb.resolve_voice_profile('aha', 'unrestricted')

    def test_backend_capability_probe_and_fallback(self) -> None:
        hw = eb.probe_backend_capability(
            {
                'backend': 'cuda_vk',
                'available': True,
                'device_name': 'Vulkan Device',
                'zero_c_deps': True,
            },
            require_vulkan=True,
        )
        self.assertEqual(hw['selected_backend'], 'cuda_vk')
        self.assertFalse(hw['fallback_used'])

        fb = eb.probe_backend_capability(
            {
                'backend': 'vulkan',
                'available': False,
                'device_name': 'Missing GPU',
                'zero_c_deps': True,
            },
            require_vulkan=False,
        )
        self.assertEqual(fb['selected_backend'], 'cpu')
        self.assertTrue(fb['fallback_used'])

        with self.assertRaises(eb.ElyosContractError):
            eb.probe_backend_capability(
                {
                    'backend': 'lavapipe',
                    'available': True,
                    'device_name': 'Lavapipe',
                    'zero_c_deps': True,
                },
                require_vulkan=True,
            )
        for bad in (
            'not-a-dict',
            {'backend': 'rocm', 'available': True, 'device_name': 'x', 'zero_c_deps': True},
            {'backend': 'cpu', 'available': 1, 'device_name': 'cpu', 'zero_c_deps': True},
            {'backend': 'cpu', 'available': True, 'device_name': '   ', 'zero_c_deps': True},
            {'backend': 'cpu', 'available': True, 'device_name': 'cpu', 'zero_c_deps': 'yes'},
        ):
            with self.assertRaises(eb.ElyosContractError):
                eb.probe_backend_capability(bad)  # type: ignore[arg-type]

    def test_no_copyrighted_assets_committed(self) -> None:
        candidate = Path(__file__).resolve().parents[3]
        scan_root = candidate if (candidate / '.git').exists() else Path(__file__).resolve().parents[1]
        self.assertEqual(eb.find_forbidden_media_assets(scan_root), [])


if __name__ == '__main__':
    unittest.main()
