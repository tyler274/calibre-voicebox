"""ElyOS integration contracts for calibre-voicebox (DAB-1033, DAB-1025).

Pure stdlib module aligning calibre-voicebox outputs with the
``elysian-book-web-reader`` API schema (``elysian.book_web_reader_api.v1``),
enforcing fail-closed ``OmniVoice`` (``CC-BY-NC-4.0``) vs commercial voice
licensing, and validating ``elysian-cuda-vk`` / CPU backend capability probes.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

WEB_READER_SCHEMA = 'elysian.book_web_reader_api.v1'
WEB_READER_ROUTE_BASE = '/elysian/book'

MAX_TIMELINE_MS = (1 << 31) - 1
_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')
_HTML_BREAKOUT_CHARS = frozenset('<>"\'`')

VALID_LICENSE_MODES = frozenset({'non_commercial', 'commercial'})
VALID_BACKENDS = frozenset({'vulkan', 'cuda_vk', 'lavapipe', 'cpu'})

FORBIDDEN_ASSET_SUFFIXES = frozenset({
    '.azw', '.azw3', '.bin', '.epub', '.flac', '.gguf', '.m4a', '.m4b',
    '.mobi', '.mp3', '.onnx', '.pdf', '.pt', '.pth', '.safetensors', '.wav',
})


class ElyosContractError(ValueError):
    """Raised when an ElyOS schema, route, or capability contract fails."""


class LicenseGateError(PermissionError):
    """Raised when a voice profile violates the active license mode."""


@dataclass(frozen=True)
class VoiceProfile:
    """Declared voice backend profile with explicit license classification."""

    profile_id: str
    engine: str
    license_spdx: str
    commercial_ok: bool
    supports_local_cpu: bool = True


VOICE_PROFILES: dict[str, VoiceProfile] = {
    'omnivoice': VoiceProfile(
        profile_id='omnivoice',
        engine='OmniVoice',
        license_spdx='CC-BY-NC-4.0',
        commercial_ok=False,
        supports_local_cpu=True,
    ),
    'aha': VoiceProfile(
        profile_id='aha',
        engine='Aha',
        license_spdx='Apache-2.0',
        commercial_ok=True,
        supports_local_cpu=True,
    ),
    'qwen3-tts-designed': VoiceProfile(
        profile_id='qwen3-tts-designed',
        engine='Qwen3-TTS',
        license_spdx='Apache-2.0',
        commercial_ok=True,
        supports_local_cpu=True,
    ),
    'kokoro': VoiceProfile(
        profile_id='kokoro',
        engine='Kokoro',
        license_spdx='Apache-2.0',
        commercial_ok=True,
        supports_local_cpu=True,
    ),
}


def escape_html_strict(text: str) -> str:
    """Escape text for HTML nodes and quoted attributes, mirroring web-reader.

    Replaces ``&``, ``<``, ``>``, ``"``, ``'``, and backticks, and strips
    ASCII control characters other than tab and newline.
    """
    if not isinstance(text, str):
        raise ElyosContractError('HTML text must be a string.')
    out: list[str] = []
    for ch in text:
        if ch == '&':
            out.append('&amp;')
        elif ch == '<':
            out.append('&lt;')
        elif ch == '>':
            out.append('&gt;')
        elif ch == '"':
            out.append('&quot;')
        elif ch == "'":
            out.append('&apos;')
        elif ch == '`':
            out.append('&#96;')
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            if ch in ('\n', '\t'):
                out.append(ch)
        else:
            out.append(ch)
    return ''.join(out)


def is_escaped_html_safe(text: str) -> bool:
    """Return True iff ``text`` has no raw HTML breakout characters."""
    return isinstance(text, str) and not any(ch in _HTML_BREAKOUT_CHARS for ch in text)


def is_safe_href(url: str) -> bool:
    """Validate a hyperlink target against the fail-closed web-reader allowlist.

    Allows only fragment anchors (``#...``), single-slash relative paths
    (``/...``, rejecting protocol-relative ``//...``), ``https://``, and
    ``http://``. Rejects ``javascript:``, ``data:``, ``vbscript:``, whitespace,
    quotes, angle brackets, backslashes, backticks, and ASCII controls.
    """
    if not isinstance(url, str) or not url:
        return False
    for ch in url:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch in ('"', "'", '<', '>', '\\', '`'):
            return False
    if url.startswith('#'):
        return True
    if url.startswith('/'):
        return not url.startswith('//')
    lower = url.lower()
    return lower.startswith('https://') or lower.startswith('http://')


def sanitize_href(url: str) -> str:
    """Return ``url`` if it passes :func:`is_safe_href`, else ``'#'``."""
    return url if is_safe_href(url) else '#'


def is_valid_route_base(route: str) -> bool:
    """Validate a reader route prefix (single leading slash, no traversal)."""
    if not isinstance(route, str) or not route or not route.startswith('/'):
        return False
    if route.startswith('//') or '..' in route:
        return False
    for ch in route:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch in ('"', "'", '<', '>', '\\', '`'):
            return False
    return True


def build_api_contract(
    bundle_sha256: str,
    route_base: str = WEB_READER_ROUTE_BASE,
) -> dict[str, str]:
    """Build a validated ``elysian.book_web_reader_api.v1`` contract dict."""
    if not is_valid_route_base(route_base):
        raise ElyosContractError(f'Invalid route_base: {route_base!r}')
    if not isinstance(bundle_sha256, str) or not _HEX64_RE.fullmatch(bundle_sha256):
        raise ElyosContractError('bundle_sha256 must be 64 lowercase hex characters.')
    trimmed = route_base.rstrip('/')
    return {
        'schema': WEB_READER_SCHEMA,
        'route_base': route_base,
        'chapters_endpoint': f'{trimmed}/api/chapters',
        'seek_endpoint': f'{trimmed}/api/seek',
        'tooltips_endpoint': f'{trimmed}/api/tooltips',
        'bundle_sha256': bundle_sha256,
    }


def render_api_contract_json(contract: dict[str, str]) -> str:
    """Render a validated API contract dict matching Rust field ordering."""
    required = (
        'schema',
        'route_base',
        'chapters_endpoint',
        'seek_endpoint',
        'tooltips_endpoint',
        'bundle_sha256',
    )
    if set(contract) != set(required) or contract.get('schema') != WEB_READER_SCHEMA:
        raise ElyosContractError('API contract missing required keys or wrong schema.')
    ordered = {key: contract[key] for key in required}
    return json.dumps(ordered, indent=2) + '\n'


def seek_timeline_api(timeline: Any, query_ms: int) -> dict[str, Any]:
    """Translate a ``readalong.Timeline`` lookup into a web-reader SeekResponse."""
    if type(query_ms) is not int or not (0 <= query_ms <= MAX_TIMELINE_MS):
        raise ElyosContractError('query_ms must be an int in 0..=2^31-1.')
    rows = timeline.rows
    starts = timeline.starts
    if not rows or not starts or len(rows) != len(starts):
        return {'query_ms': query_ms, 'anchor_id': None, 'start_ms': None, 'end_ms': None}
    idx = timeline.index(query_ms)
    row = rows[idx]
    start_ms = starts[idx]
    end_ms = starts[idx + 1] - 1 if idx + 1 < len(starts) else None
    return {
        'query_ms': query_ms,
        'anchor_id': row.keys[0],
        'start_ms': start_ms,
        'end_ms': end_ms,
    }


def render_tooltip_fragment(
    entry_id: str,
    key: str,
    text: str,
    crate_symbol: str,
    permalink: str = '#',
    badges: tuple[str, ...] = (),
) -> dict[str, str]:
    """Render an XSS-safe ``<aside role="tooltip">`` fragment matching web-reader."""
    esc_id = escape_html_strict(entry_id)
    esc_key = escape_html_strict(key)
    esc_text = escape_html_strict(text)
    esc_sym = escape_html_strict(crate_symbol)
    safe_href = sanitize_href(permalink)
    badges_html = ''.join(
        f'<span class="badge">{escape_html_strict(badge)}</span> '
        for badge in badges
    )
    html_fragment = (
        f'<aside id="{esc_id}" role="tooltip" tabindex="0" aria-label="Tooltip {esc_key}">'
        f'<p class="badges">{badges_html}</p>'
        f'<p>{esc_text}</p>'
        f'<p class="source">{esc_sym} <a href="{safe_href}">source</a></p>'
        f'</aside>'
    )
    return {
        'id': esc_id,
        'safe_href': safe_href,
        'html_fragment': html_fragment,
    }


def tooltip_from_fictionary(
    entry_id: str,
    headword: str,
    definition: str,
    permalink: str = '#',
) -> dict[str, str]:
    """Convert a Fictionary ``(headword, definition)`` pair to a safe tooltip."""
    return render_tooltip_fragment(
        entry_id=entry_id,
        key=headword,
        text=definition,
        crate_symbol='calibre-voicebox::fictionary',
        permalink=permalink,
        badges=('fictionary',),
    )


def tooltip_from_math_reading(
    entry_id: str,
    label: str,
    reading: Any,
    permalink: str = '#',
) -> dict[str, str]:
    """Convert a ``math_speech.Reading`` object to a safe proof/equation tooltip."""
    badges = ('math_speech', 'review-warning') if getattr(reading, 'warning', '') else ('math_speech',)
    text = getattr(reading, 'text', '')
    warning = getattr(reading, 'warning', '')
    combined = f'{text} [{warning}]' if warning else text
    return render_tooltip_fragment(
        entry_id=entry_id,
        key=label,
        text=combined,
        crate_symbol='calibre-voicebox::math_speech',
        permalink=permalink,
        badges=badges,
    )


def export_director_plan_summary(plan: Any) -> dict[str, Any]:
    """Summarize a ``director.NarrationPlan`` using escaped safe keys."""
    cast = getattr(plan, 'cast', {})
    cues = getattr(plan, 'cues', {})
    overrides = getattr(plan, 'overrides', {})
    pronunciations = getattr(plan, 'pronunciations', {})
    if not all(isinstance(d, dict) for d in (cast, cues, overrides, pronunciations)):
        raise ElyosContractError('NarrationPlan fields must be dicts.')
    return {
        'cast_count': len(cast),
        'cue_count': len(cues),
        'override_count': len(overrides),
        'pronunciation_count': len(pronunciations),
        'characters': sorted(escape_html_strict(str(name)) for name in cast),
    }


def resolve_voice_profile(
    requested_id: str,
    license_mode: str,
    *,
    allow_fallback: bool = False,
    fallback_id: str = 'aha',
) -> VoiceProfile:
    """Resolve a voice profile under a fail-closed license policy.

    In ``commercial`` mode, ``CC-BY-NC-4.0`` profiles (such as ``omnivoice``)
    are unconditionally blocked unless ``allow_fallback=True`` explicitly
    redirects to a commercial-safe fallback profile.
    """
    if license_mode not in VALID_LICENSE_MODES:
        raise LicenseGateError(f'Unknown license mode: {license_mode!r}')
    profile = VOICE_PROFILES.get(requested_id)
    if profile is None:
        raise LicenseGateError(f'Unknown voice profile: {requested_id!r}')
    if license_mode == 'commercial' and not profile.commercial_ok:
        if not allow_fallback:
            raise LicenseGateError(
                f'Voice profile {profile.profile_id!r} ({profile.license_spdx}) '
                f'is blocked under commercial mode.'
            )
        fallback = VOICE_PROFILES.get(fallback_id)
        if fallback is None or not fallback.commercial_ok:
            raise LicenseGateError(
                f'Fallback profile {fallback_id!r} is not commercial-safe.'
            )
        return fallback
    return profile


def probe_backend_capability(
    payload: dict[str, Any],
    *,
    require_vulkan: bool = False,
) -> dict[str, Any]:
    """Validate an ``elysian-cuda-vk`` / CPU backend capability descriptor.

    Fails closed on malformed payloads, bool-as-int misuse, unknown backends,
    or unavailable Vulkan backends when ``require_vulkan=True``.
    """
    if not isinstance(payload, dict):
        raise ElyosContractError('Capability payload must be a dict.')
    backend = payload.get('backend')
    available = payload.get('available')
    device_name = payload.get('device_name')
    zero_c = payload.get('zero_c_deps')

    if not isinstance(backend, str) or backend not in VALID_BACKENDS:
        raise ElyosContractError(f'Unknown backend: {backend!r}')
    if type(available) is not bool:
        raise ElyosContractError('available must be a bool.')
    if not isinstance(device_name, str) or not device_name.strip():
        raise ElyosContractError('device_name must be a non-empty string.')
    if type(zero_c) is not bool:
        raise ElyosContractError('zero_c_deps must be a bool.')

    is_hw_vulkan = backend in ('vulkan', 'cuda_vk')
    if require_vulkan and (not is_hw_vulkan or not available):
        raise ElyosContractError(
            f'Hardware Vulkan backend required, got backend={backend!r} available={available!r}.'
        )
    if not available:
        return {
            'selected_backend': 'cpu',
            'fallback_used': True,
            'device_name': 'cpu-fallback',
            'zero_c_deps': zero_c,
        }
    return {
        'selected_backend': backend,
        'fallback_used': backend in ('cpu', 'lavapipe'),
        'device_name': device_name.strip(),
        'zero_c_deps': zero_c,
    }


def find_forbidden_media_assets(repo_root: Path) -> list[str]:
    """Scan ``repo_root`` (excluding ``.git`` and ``vendor``) for committed media."""
    hits: list[str] = []
    for path in sorted(repo_root.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if any(part in ('.git', 'vendor', '__pycache__') for part in rel.parts):
            continue
        if path.suffix.lower() in FORBIDDEN_ASSET_SUFFIXES:
            hits.append(rel.as_posix())
    return hits
