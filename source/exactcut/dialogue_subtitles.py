"""Dialogue subtitle parsing, segment-local rebasing, and PIL PNG overlay rendering.

All rendering uses application-bundled fonts via exactcut.fonts (zero host font fallback).
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import html
import re
import unicodedata
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw

from . import diagnostics as diag
from . import fonts
from .errors import ValidationError

SubtitleLanguage = Literal['en', 'ja', 'ko', 'de', 'es', 'fr', 'it', 'pt']
SUBTITLE_LANGUAGES: tuple[str, ...] = ('en', 'ja', 'ko', 'de', 'es', 'fr', 'it', 'pt')
SRT_LOCALES: dict[str, str] = {
    'en': 'en-US', 'ja': 'ja-JP', 'ko': 'ko-KR', 'de': 'de-DE',
    'es': 'es-ES', 'fr': 'fr-FR', 'it': 'it-IT', 'pt': 'pt-PT',
}
SUBTITLE_LOCALES: dict[str, str] = {k: v for k, v in SRT_LOCALES.items() if k != 'en'}
SUBTITLE_LABELS: dict[str, str] = {
    'en': '英语', 'ja': '日语', 'ko': '韩语', 'de': '德语',
    'es': '西语', 'fr': '法语', 'it': '意语', 'pt': '葡语',
}

# Bump this whenever dialogue wrapping, rendering style, overlap merging, or timing rules change
# so render-base cache keys automatically invalidate.
DIALOGUE_LAYER_VERSION = 2

MAX_SRT_BYTES = 10 * 1024 * 1024
MAX_SRT_CUES = 50_000
MAX_CUE_TEXT_CHARS = 2000

# Calibrated directly against 101570 EP10 embedded-English original (1080x1920):
# white text bbox y=1554..1610, height=56px, margin_bottom=309px (above bottom LOGO at 174px).
STYLE_SPEC: dict[str, int] = {
    'base_width': 1080,
    'base_height': 1920,
    'font_size': 56,
    'min_font_size': 40,
    'min_overflow_font_size': 28,
    'stroke_width': 4,
    'shadow_offset_y': 3,
    'shadow_alpha': 150,
    'margin_bottom': 309,
    'margin_x': 72,
    'max_lines': 2,
    'hard_max_lines': 4,
    'line_gap': 12,
}

_TIME_RE = re.compile(
    r'^\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})(?:\s+.*)?$'
)
_HTML_TAG_RE = re.compile(r'</?(?:i|b|u|s|font|span|ruby|rt|rp)\b[^>]*>', re.IGNORECASE)
_ASS_OVERRIDE_RE = re.compile(r'\{[^}]*\}')

# Japanese kinsoku (basic line-start and line-end forbidden characters).
_KINSOKU_NO_START = frozenset(
    '、。，．！？：；・ー々ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ'
    '」』）】》〉〕｝］…‥—?!.,:;)]}'
)
_KINSOKU_NO_END = frozenset('「『（【《〈〔｛［([{')


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


def normalize_language(value: Any) -> str:
    if value is None:
        return 'en'
    text = str(value).strip().lower()
    if not text:
        return 'en'
    if text not in SUBTITLE_LANGUAGES:
        raise ValueError(f'不支持的字幕语言：{value}（仅支持 {" / ".join(SUBTITLE_LANGUAGES)}）')
    return text


def uses_clean_source(language: Any) -> bool:
    return normalize_language(language) in SUBTITLE_LOCALES


def source_variant(language: Any) -> str:
    return 'clean' if uses_clean_source(language) else 'embedded'


def subtitle_locale(language: Any) -> str | None:
    return SUBTITLE_LOCALES.get(normalize_language(language))


def srt_locale_for_language(language: Any) -> str:
    return SRT_LOCALES[normalize_language(language)]


def dialogue_font_path(language: Any) -> str:
    lang = normalize_language(language)
    profile = fonts.dialogue_profile_for_language(lang)
    return fonts.font_path(profile)


def dialogue_style_identity(language: Any) -> dict[str, Any]:
    lang = normalize_language(language)
    font = dialogue_font_path(lang)
    return {
        'version': DIALOGUE_LAYER_VERSION,
        'language': lang,
        'font_sha256': fonts.font_sha256(font),
        'style': dict(STYLE_SPEC),
    }


def dialogue_safe_zone_ratio(height: int = 1920) -> dict[str, Any]:
    """Conservative bottom dialogue subtitle region in normalized 0..1 coordinates."""
    h = max(1, int(height))
    bottom_y = (h - STYLE_SPEC['margin_bottom'] * (h / STYLE_SPEC['base_height'])) / h
    top_y = max(0.0, bottom_y - 0.12)
    return {
        'x': 0.06,
        'y': round(top_y, 4),
        'width': 0.88,
        'height': round(min(1.0 - top_y, bottom_y - top_y + 0.02), 4),
        'kind': 'subtitle',
    }


def _ms(h: str, m: str, s: str, ms: str) -> int:
    hours, mins, secs = int(h), int(m), int(s)
    millis = int(ms.ljust(3, '0'))
    if mins > 59 or secs > 59:
        raise ValueError(f'非法时间戳：{h}:{m}:{s},{ms}')
    return ((hours * 60 + mins) * 60 + secs) * 1000 + millis


def _clean_cue_text(lines: list[str]) -> str:
    cleaned: list[str] = []
    for raw in lines:
        line = _ASS_OVERRIDE_RE.sub('', raw)
        line = _HTML_TAG_RE.sub('', line)
        line = html.unescape(line)
        line = re.sub(r'[ \t]+', ' ', line).strip()
        if line:
            cleaned.append(line)
    return '\n'.join(cleaned)


def parse_srt(text: str, *, episode: str = '') -> list[Cue]:
    """Parse UTF-8 SRT subtitle text strictly; empty SRT returns an empty list."""
    if not isinstance(text, str):
        raise ValueError('字幕内容必须为文本')
    prefix = f'{episode} ' if episode else ''
    if len(text.encode('utf-8')) > MAX_SRT_BYTES:
        raise ValueError(f'{prefix}字幕文件超过大小上限（{MAX_SRT_BYTES // (1024 * 1024)} MB）')
    normalized = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    if not normalized.strip():
        return []

    cues: list[Cue] = []
    lines = normalized.split('\n')
    i = 0
    total = len(lines)
    while i < total:
        while i < total and not lines[i].strip():
            i += 1
        if i >= total:
            break
        block_start = i + 1
        line = lines[i].strip()
        # Optional numeric cue index
        if line.isdigit() and i + 1 < total and '-->' in lines[i + 1]:
            i += 1
            line = lines[i].strip()
        match = _TIME_RE.match(line)
        if not match:
            raise ValueError(f'{prefix}字幕格式错误（第 {block_start} 行）：无法解析时间戳 {line!r}')
        try:
            start_ms = _ms(*match.groups()[:4])
            end_ms = _ms(*match.groups()[4:8])
        except ValueError as exc:
            raise ValueError(f'{prefix}字幕格式错误（第 {i + 1} 行）：{exc}') from exc
        if end_ms < start_ms:
            raise ValueError(f'{prefix}字幕时间戳无效（第 {i + 1} 行）：结束时间不能早于开始时间')
        i += 1
        body: list[str] = []
        while i < total and lines[i].strip():
            stripped = lines[i].strip()
            if _TIME_RE.match(stripped):
                break
            if stripped.isdigit() and i + 1 < total and _TIME_RE.match(lines[i + 1].strip()):
                break
            if '-->' in stripped:
                raise ValueError(f'{prefix}字幕格式错误（第 {i + 1} 行）：正文中出现非法时间轴 {stripped!r}')
            body.append(lines[i])
            i += 1
        if end_ms == start_ms:
            diag.event('subtitle.zero_duration_skipped', episode=episode, line=block_start)
            continue
        content = _clean_cue_text(body)
        if content:
            if len(content) > MAX_CUE_TEXT_CHARS:
                raise ValueError(f'{prefix}单条字幕长度超过上限（第 {block_start} 行）')
            cues.append(Cue(start_ms=start_ms, end_ms=end_ms, text=content))
            if len(cues) > MAX_SRT_CUES:
                raise ValueError(f'{prefix}字幕条数超过上限（{MAX_SRT_CUES}）')
    return cues


def parse_srt_bytes(raw: bytes, *, episode: str = '', name: str = '') -> list[Cue]:
    """Decode and strictly parse UTF-8 (optional BOM) SRT bytes."""
    prefix = f'{episode} ' if episode else ''
    if len(raw) > MAX_SRT_BYTES:
        raise ValueError(f'{prefix}字幕文件超过大小上限：{name or episode}')
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError(f'{prefix}字幕文件编码不是 UTF-8：{name or episode}') from exc
    return parse_srt(text, episode=episode)


def read_srt_file(path: Path, *, episode: str = '') -> list[Cue]:
    """Read and strictly validate a UTF-8 (optional BOM) SRT file."""
    prefix = f'{episode} ' if episode else ''
    try:
        size = path.stat().st_size
        if size > MAX_SRT_BYTES:
            raise ValueError(f'{prefix}字幕文件超过大小上限：{path.name}')
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f'{prefix}字幕文件无法读取：{path.name}') from exc
    return parse_srt_bytes(raw, episode=episode, name=path.name)


def _dialogue_text(text: str, lang: str, episode: str) -> str:
    if fonts.dialogue_profile_for_language(lang) != 'default':
        return text
    visible = ''.join(ch for ch in text if ch == '\n' or (
        unicodedata.category(ch) not in {'Cc', 'Cf'} and not 0xFE00 <= ord(ch) <= 0xFE0F))
    symbols = {ch for ch in visible if unicodedata.category(ch) in {'So', 'Me'} or '🏻' <= ch <= '🏿'}
    missing = set(fonts.missing_glyphs(fonts.font_path('default'), ''.join(symbols))) if symbols else set()
    cleaned = ''.join(ch for ch in visible if ch not in missing)
    if cleaned != text:
        diag.event('dialogue.glyph_normalized', level='warning', episode=episode, language=lang,
                   removed=len(text) - len(cleaned))
    return cleaned


def validate_cues_glyphs(cues: list[Cue], language: str, *, episode: str = '') -> None:
    """Fail fast if any cue contains glyphs missing from the bundled fonts."""
    lang = normalize_language(language)
    if not cues:
        return
    default_profile = fonts.dialogue_profile_for_language(lang)
    seen: set[str] = set()
    for cue in cues:
        if cue.text in seen:
            continue
        seen.add(cue.text)
        try:
            text = _dialogue_text(cue.text, lang, episode)
            fonts.font_for_text(text, language=lang, default_profile=default_profile, strict=True)
        except RuntimeError as exc:
            prefix = f'{episode} ' if episode else ''
            raise ValidationError(f'{prefix}字幕（{cue.start_ms}ms-{cue.end_ms}ms）{exc}') from exc


def clip_cues(
    cues: list[Cue],
    start_ms: int,
    end_ms: int,
    *,
    min_clipped_fragment_ms: int = 150,
    micro_overlap_ms: int = 120,
    micro_gap_ms: int = 50,
) -> list[Cue]:
    """Clip episode cues to [start_ms, end_ms), rebase to [0, duration), and resolve overlaps.

    - Fragments shorter than ``min_clipped_fragment_ms`` are dropped ONLY when truncated by
      the clip boundary; genuinely short unclipped cues are preserved.
    - Tiny overlaps (<= ``micro_overlap_ms``) between consecutive cues trim the earlier cue
      instead of flashing stacked dual-speaker text for 1-3 frames.
    - Genuine overlaps (> ``micro_overlap_ms``) are resolved via an O(N log N) sweep-line.
    - Tiny blank gaps (<= ``micro_gap_ms``) between adjacent cues are bridged to avoid
      single-frame blank flicker.
    """
    if end_ms <= start_ms or not cues:
        return []
    clipped: list[Cue] = []
    for cue in cues:
        c_start = max(cue.start_ms, start_ms)
        c_end = min(cue.end_ms, end_ms)
        if c_end <= c_start:
            continue
        was_clipped = cue.start_ms < start_ms or cue.end_ms > end_ms
        if was_clipped and (c_end - c_start) < min_clipped_fragment_ms:
            continue
        clipped.append(Cue(start_ms=c_start - start_ms, end_ms=c_end - start_ms, text=cue.text))
    if not clipped:
        return []

    clipped.sort(key=lambda c: (c.start_ms, c.end_ms))

    # Trim negligible micro-overlaps (e.g. 5ms vendor timing jitter) on adjacent cues
    # so they transition cleanly without a 1-frame stacked flicker.
    if micro_overlap_ms > 0 and len(clipped) > 1:
        cleaned: list[Cue] = []
        for idx, cue in enumerate(clipped):
            end = cue.end_ms
            if idx + 1 < len(clipped):
                nxt = clipped[idx + 1]
                overlap = end - nxt.start_ms
                if 0 < overlap <= micro_overlap_ms and nxt.start_ms > cue.start_ms:
                    end = nxt.start_ms
            if end > cue.start_ms:
                cleaned.append(Cue(start_ms=cue.start_ms, end_ms=end, text=cue.text))
        clipped = cleaned
        if not clipped:
            return []

    # True O(N log N) sweep-line merge for genuine overlaps, preserving cue arrival order.
    events: list[tuple[int, int, int]] = []
    for idx, cue in enumerate(clipped):
        events.append((cue.start_ms, 1, idx))  # +1 = start
        events.append((cue.end_ms, 0, idx))    #  0 = end (process ends before starts at same ms)
    events.sort()

    active: dict[int, str] = {}
    merged: list[Cue] = []
    pos = 0
    total_events = len(events)
    while pos < total_events:
        t = events[pos][0]
        while pos < total_events and events[pos][0] == t:
            _, kind, idx = events[pos]
            if kind == 0:
                active.pop(idx, None)
            else:
                active[idx] = clipped[idx].text
            pos += 1
        if pos >= total_events or not active:
            continue
        next_t = events[pos][0]
        if next_t <= t:
            continue
        unique_texts = list(dict.fromkeys(active[idx] for idx in sorted(active)))
        combined = '\n'.join(unique_texts)
        if merged and merged[-1].end_ms == t and merged[-1].text == combined:
            merged[-1] = Cue(start_ms=merged[-1].start_ms, end_ms=next_t, text=combined)
        else:
            merged.append(Cue(start_ms=t, end_ms=next_t, text=combined))

    # Bridge sub-frame / tiny blank gaps between consecutive cues to avoid 1-frame flash.
    if micro_gap_ms > 0 and len(merged) > 1:
        bridged: list[Cue] = [merged[0]]
        for cue in merged[1:]:
            prev = bridged[-1]
            gap = cue.start_ms - prev.end_ms
            if 0 < gap <= micro_gap_ms:
                if prev.text == cue.text:
                    bridged[-1] = Cue(start_ms=prev.start_ms, end_ms=cue.end_ms, text=prev.text)
                    continue
                bridged[-1] = Cue(start_ms=prev.start_ms, end_ms=cue.start_ms, text=prev.text)
            bridged.append(cue)
        merged = bridged

    return merged


def _wrap_by_chars(
    text: str,
    measure,
    max_width: float,
    *,
    kinsoku: bool = False,
) -> list[str]:
    if not text:
        return []
    lines: list[str] = []
    current = ''
    for ch in text:
        trial = current + ch
        if not current or measure(trial) <= max_width:
            current = trial
            continue
        # Basic kinsoku: avoid starting a new line with closing punctuation/small kana,
        # and avoid ending the previous line with an opening bracket.
        if kinsoku and ch in _KINSOKU_NO_START and len(current) >= 2:
            if measure(trial) <= max_width * 1.06:
                lines.append(trial)
                current = ''
                continue
            lines.append(current[:-1])
            current = current[-1] + ch
            continue
        if kinsoku and current[-1] in _KINSOKU_NO_END and len(current) >= 2:
            lines.append(current[:-1])
            current = current[-1] + ch
            continue
        lines.append(current)
        current = ch
    if current:
        lines.append(current)
    return lines


def wrap_dialogue_text(
    text: str,
    draw: ImageDraw.ImageDraw,
    font,
    max_width: float,
    language: str,
) -> list[str]:
    """Wrap subtitle text to fit within max_width pixels.

    Korean / Latin prefer whitespace word boundaries with character fallback for long tokens.
    Japanese / CJK (no spaces) wrap by measured glyph width with basic kinsoku handling.
    """
    measure = lambda s: draw.textlength(s, font=font)
    lang = normalize_language(language)
    lines: list[str] = []
    for paragraph in str(text or '').split('\n'):
        para = paragraph.strip()
        if not para:
            continue
        if measure(para) <= max_width:
            lines.append(para)
            continue
        use_space_wrap = (' ' in para) and (lang != 'ja' or len(para.split()) >= 3)
        if use_space_wrap:
            words = para.split()
            current = ''
            for word in words:
                trial = f'{current} {word}'.strip()
                if measure(trial) <= max_width:
                    current = trial
                    continue
                if current:
                    lines.append(current)
                    current = ''
                if measure(word) <= max_width:
                    current = word
                else:
                    parts = _wrap_by_chars(word, measure, max_width, kinsoku=(lang == 'ja'))
                    lines.extend(parts[:-1])
                    current = parts[-1] if parts else ''
            if current:
                lines.append(current)
        else:
            lines.extend(_wrap_by_chars(para, measure, max_width, kinsoku=(lang == 'ja' or fonts.has_kana(para))))
    return lines


def render_dialogue_overlay_png(
    text: str,
    language: str,
    width: int,
    height: int,
    output_path: Path,
    *,
    episode: str = '',
    cue_label: str = '',
) -> Path:
    """Render one transparent RGBA PNG with dialogue subtitle aligned to embedded-EN style.

    Strictly anchors the bottom edge at ``height - margin_bottom`` (above the bottom LOGO)
    and fails closed with ValidationError if text still overflows the safe dialogue band.
    """
    lang = normalize_language(language)
    text = _dialogue_text(text, lang, episode)
    scale_w = width / STYLE_SPEC['base_width']
    scale_h = height / STYLE_SPEC['base_height']
    scale = min(scale_w, scale_h)

    margin_x = max(16, round(STYLE_SPEC['margin_x'] * scale_w))
    margin_bottom = max(20, round(STYLE_SPEC['margin_bottom'] * scale_h))
    max_width = max(100, width - 2 * margin_x)
    base_size = max(18, round(STYLE_SPEC['font_size'] * scale))
    min_size = max(14, round(STYLE_SPEC['min_font_size'] * scale))
    min_overflow_size = max(12, round(STYLE_SPEC['min_overflow_font_size'] * scale))
    stroke = max(1, round(STYLE_SPEC['stroke_width'] * scale))
    shadow_y = max(1, round(STYLE_SPEC['shadow_offset_y'] * scale))
    line_gap = max(4, round(STYLE_SPEC['line_gap'] * scale))
    max_lines = STYLE_SPEC['max_lines']
    hard_max_lines = STYLE_SPEC['hard_max_lines']
    max_band_height = max(60, round(height * 0.24))

    font_file = fonts.font_for_text(
        text,
        language=lang,
        default_profile=fonts.dialogue_profile_for_language(lang),
        strict=True,
    )

    image = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def measure_layout(font_obj, lines_list):
        boxes = [draw.textbbox((0, 0), line, font=font_obj, stroke_width=stroke) for line in lines_list]
        heights = [max(1, box[3] - box[1]) for box in boxes]
        total_h = sum(heights) + line_gap * max(0, len(lines_list) - 1)
        return boxes, heights, total_h

    chosen_font = None
    chosen_lines: list[str] = []
    chosen_boxes: list[tuple[int, int, int, int]] = []
    chosen_heights: list[int] = []
    total_height = 0

    # Pass 1: try fitting within max_lines (2) from base_size down to min_size.
    size = base_size
    while True:
        candidate = fonts.load_font(font_file, size)
        wrapped = wrap_dialogue_text(text, draw, candidate, max_width, lang)
        boxes, heights, th = measure_layout(candidate, wrapped) if wrapped else ([], [], 0)
        chosen_font, chosen_lines, chosen_boxes, chosen_heights, total_height = candidate, wrapped, boxes, heights, th
        if (len(wrapped) <= max_lines and th <= max_band_height) or size <= min_size:
            break
        size = max(min_size, size - 2)

    # Pass 2: if still > max_lines or too tall (e.g. stacked 2-speaker cues / very long line),
    # shrink further down to min_overflow_size to stay strictly inside the safe dialogue band.
    while chosen_lines and (len(chosen_lines) > max_lines or total_height > max_band_height) and size > min_overflow_size:
        size = max(min_overflow_size, size - 2)
        candidate = fonts.load_font(font_file, size)
        wrapped = wrap_dialogue_text(text, draw, candidate, max_width, lang)
        boxes, heights, th = measure_layout(candidate, wrapped)
        chosen_font, chosen_lines, chosen_boxes, chosen_heights, total_height = candidate, wrapped, boxes, heights, th
        if len(wrapped) <= max_lines and th <= max_band_height:
            break

    if not chosen_lines:
        image.save(output_path, format='PNG')
        return output_path

    if len(chosen_lines) > hard_max_lines or total_height > max_band_height:
        where = ' '.join(part for part in (episode, cue_label) if part)
        prefix = f'{where} ' if where else ''
        raise ValidationError(
            f'{prefix}对白字幕超长（{len(chosen_lines)} 行，高度 {total_height}px 超出安全区 {max_band_height}px），请精简或拆分 SRT 字幕'
        )

    # Anchor bottom edge strictly at height - margin_bottom so text NEVER enters the bottom LOGO area.
    y = height - margin_bottom - total_height

    for line, box, lh in zip(chosen_lines, chosen_boxes, chosen_heights):
        lw = box[2] - box[0]
        x = round((width - lw) / 2 - box[0])
        draw_y = round(y - box[1])
        # Subtle drop shadow
        draw.text(
            (x, draw_y + shadow_y),
            line,
            font=chosen_font,
            fill=(0, 0, 0, STYLE_SPEC['shadow_alpha']),
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, STYLE_SPEC['shadow_alpha']),
        )
        # Main white fill + crisp black outline
        draw.text(
            (x, draw_y),
            line,
            font=chosen_font,
            fill=(255, 255, 255, 255),
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, 255),
        )
        y += lh + line_gap

    image.save(output_path, format='PNG')
    return output_path


def _ffconcat_quote(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", "'\\''")
    return f"'{escaped}'"


def quantize_cues_to_frames(
    cues: list[Cue],
    clip_duration_ms: int,
    fps: int | float | str | Fraction = 30,
) -> tuple[list[tuple[int, int, str]], int]:
    """Quantize clipped cues onto the exact output frame grid [0, total_frames)."""
    rate = Fraction(str(fps))
    total_frames = max(1, round(Fraction(clip_duration_ms, 1000) * rate))
    frame_cues: list[tuple[int, int, str]] = []
    cursor = 0
    for cue in cues:
        sf = max(cursor, min(total_frames, round(Fraction(cue.start_ms, 1000) * rate)))
        ef = max(sf, min(total_frames, round(Fraction(cue.end_ms, 1000) * rate)))
        if ef == sf and cue.end_ms > cue.start_ms and sf < total_frames:
            ef = min(total_frames, sf + 1)
        if ef <= sf:
            continue
        if frame_cues and frame_cues[-1][1] == sf and frame_cues[-1][2] == cue.text:
            frame_cues[-1] = (frame_cues[-1][0], ef, cue.text)
        else:
            frame_cues.append((sf, ef, cue.text))
        cursor = ef
    return frame_cues, total_frames


def build_unit_dialogue_concat(
    cues: list[Cue],
    clip_duration_ms: int,
    language: str,
    width: int,
    height: int,
    work_dir: Path,
    *,
    fps: int | float | str | Fraction = 30,
    episode: str = '',
) -> Path | None:
    """Build a frame-exact transparent RGBA ffconcat overlay script for one episode unit.

    FFmpeg's concat demuxer opens PNG inputs via png_pipe at a fixed 1/25s timebase (0.04s/tick).
    We quantize every cue onto exact output video frame counts ``n_frames`` and emit
    ``duration = n_frames * 0.04`` (an exact integer number of 1/25s ticks, zero rounding error).
    The renderer rescales the overlay timestamps with ``settb=1/90000,setpts=PTS*25/(fps)``
    so frame k of the overlay lands bit-exact on frame k of the output video at any fps.

    Returns None when there are no dialogue cues in this clip window.
    """
    if not cues or clip_duration_ms <= 0:
        return None
    lang = normalize_language(language)
    normalized = []
    for cue in cues:
        text = _dialogue_text(cue.text, lang, episode)
        if text.strip():
            normalized.append(Cue(cue.start_ms, cue.end_ms, text))
    if not normalized:
        return None
    frame_cues, total_frames = quantize_cues_to_frames(normalized, clip_duration_ms, fps=fps)
    if not frame_cues:
        return None
    work_dir.mkdir(parents=True, exist_ok=True)
    blank = work_dir / 'blank.png'
    if not blank.is_file():
        Image.new('RGBA', (width, height), (0, 0, 0, 0)).save(blank, format='PNG')

    png_by_text: dict[str, Path] = {}
    segments: list[tuple[Path, int]] = []
    cursor = 0
    for sf, ef, text in frame_cues:
        if sf > cursor:
            segments.append((blank, sf - cursor))
        png = png_by_text.get(text)
        if png is None:
            png = work_dir / f'cue_{len(png_by_text):04d}.png'
            render_dialogue_overlay_png(
                text,
                language,
                width,
                height,
                png,
                episode=episode,
                cue_label=f'frame {sf}-{ef}',
            )
            png_by_text[text] = png
        segments.append((png, ef - sf))
        cursor = ef
    if cursor < total_frames:
        segments.append((blank, total_frames - cursor))

    if not segments:
        return None

    lines = ['ffconcat version 1.0']
    for img, n_frames in segments:
        lines.append(f'file {_ffconcat_quote(img)}')
        lines.append(f'duration {n_frames * 0.04:.6f}')
    # FFmpeg concat demuxer requires repeating the final file without duration so its
    # duration directive is honored accurately.
    lines.append(f'file {_ffconcat_quote(segments[-1][0])}')
    concat_path = work_dir / 'dialogue.ffconcat'
    concat_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return concat_path
