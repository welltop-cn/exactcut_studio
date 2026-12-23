"""Font files shipped with the application; host font discovery is never used."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import struct
import unicodedata

from PIL import ImageFont

ROOT = Path(__file__).with_name('fonts')


@lru_cache(maxsize=1)
def _manifest() -> dict:
    return json.loads((ROOT / 'manifest.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=32)
def _verified_digest(path_str: str, expected_sha256: str) -> str:
    path = Path(path_str)
    if not path.is_file() or path.is_symlink() or path.resolve().parent != ROOT.resolve():
        raise RuntimeError(f'应用字体缺失或路径无效: {path.name}')
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected_sha256 and actual != expected_sha256:
        raise RuntimeError(f'应用字体校验失败: {path.name}')
    return actual


def font_path(profile: str = 'default') -> str:
    manifest = _manifest()
    filename = manifest['profiles'][profile]
    entry = manifest['files'][filename]
    path = ROOT / entry['file']
    if not path.is_file() or path.resolve().parent != ROOT.resolve():
        raise RuntimeError(f'应用字体缺失或路径无效: {filename}')
    _verified_digest(str(path), entry.get('sha256', ''))
    return str(path)


def font_sha256(path: str) -> str:
    candidate = Path(path)
    if candidate.resolve().parent != ROOT.resolve():
        raise RuntimeError('只允许使用应用内置字体')
    manifest = _manifest()
    entry = manifest['files'].get(candidate.name)
    if not entry:
        raise RuntimeError(f'未登记的应用字体: {candidate.name}')
    return _verified_digest(str(candidate), entry.get('sha256', ''))


def load_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    candidate = Path(path)
    if candidate.resolve().parent != ROOT.resolve():
        raise RuntimeError('只允许使用应用内置字体，请重新生成字幕预览')
    manifest = _manifest()
    entry = manifest['files'].get(candidate.name)
    if entry:
        _verified_digest(str(candidate), entry.get('sha256', ''))
    try:
        return ImageFont.truetype(str(candidate), size=size)
    except OSError as exc:
        raise RuntimeError(f'应用字体无法加载: {candidate.name}') from exc


def _parse_cmap_table(data: bytes, offset: int, table_length: int | None = None, num_glyphs: int | None = None) -> frozenset[int]:
    """Parse OpenType/TrueType cmap subtables (formats 4 and 12) with strict subtable and Unicode bounds."""
    table_end = len(data) if table_length is None else min(len(data), offset + table_length)
    if offset < 0 or offset + 4 > table_end:
        return frozenset()
    _, num_tables = struct.unpack_from('>HH', data, offset)
    max_records = (table_end - (offset + 4)) // 8
    num_tables = min(num_tables, max_records)
    subtables: list[tuple[int, int, int]] = []
    for index in range(num_tables):
        rec_off = offset + 4 + index * 8
        platform_id, encoding_id, sub_off = struct.unpack_from('>HHI', data, rec_off)
        if platform_id == 0 or (platform_id == 3 and encoding_id in (1, 10)):
            sub_abs = offset + sub_off
            if offset <= sub_abs < table_end:
                subtables.append((platform_id, encoding_id, sub_abs))
    covered: set[int] = set()
    for _, _, sub in subtables:
        if sub + 4 > table_end:
            continue
        fmt = struct.unpack_from('>H', data, sub)[0]
        if fmt == 4 and sub + 14 <= table_end:
            sub_len = struct.unpack_from('>H', data, sub + 2)[0]
            sub_end = min(table_end, sub + sub_len)
            if sub_len < 14 or sub + sub_len > table_end:
                continue
            seg_count_x2 = struct.unpack_from('>H', data, sub + 6)[0]
            if seg_count_x2 == 0 or (seg_count_x2 & 1):
                continue
            seg_count = seg_count_x2 // 2
            end_off = sub + 14
            start_off = end_off + seg_count_x2 + 2
            delta_off = start_off + seg_count_x2
            range_off = delta_off + seg_count_x2
            if range_off + seg_count_x2 > sub_end:
                continue
            for seg in range(seg_count):
                end_cp = struct.unpack_from('>H', data, end_off + seg * 2)[0]
                start_cp = struct.unpack_from('>H', data, start_off + seg * 2)[0]
                if start_cp > end_cp or (start_cp == 0xFFFF and end_cp == 0xFFFF):
                    continue
                id_delta = struct.unpack_from('>h', data, delta_off + seg * 2)[0]
                id_range_offset = struct.unpack_from('>H', data, range_off + seg * 2)[0]
                if id_range_offset == 0:
                    for cp in range(start_cp, end_cp + 1):
                        gid = (cp + id_delta) & 0xFFFF
                        if gid != 0 and (num_glyphs is None or gid < num_glyphs):
                            covered.add(cp)
                else:
                    entry_base = range_off + seg * 2 + id_range_offset
                    for cp in range(start_cp, end_cp + 1):
                        glyph_pos = entry_base + (cp - start_cp) * 2
                        if glyph_pos + 2 <= sub_end:
                            raw_gid = struct.unpack_from('>H', data, glyph_pos)[0]
                            if raw_gid != 0:
                                gid = (raw_gid + id_delta) & 0xFFFF
                                if gid != 0 and (num_glyphs is None or gid < num_glyphs):
                                    covered.add(cp)
        elif fmt == 12 and sub + 16 <= table_end:
            sub_len = struct.unpack_from('>I', data, sub + 4)[0]
            if sub_len < 16 or sub + sub_len > table_end:
                continue
            sub_end = sub + sub_len
            num_groups = struct.unpack_from('>I', data, sub + 12)[0]
            if 16 + num_groups * 12 > sub_len:
                continue
            pos = sub + 16
            for _ in range(num_groups):
                if pos + 12 > sub_end:
                    break
                start_cp, end_cp, start_gid = struct.unpack_from('>III', data, pos)
                pos += 12
                if start_cp > end_cp or start_cp > 0x10FFFF:
                    continue
                clamped_end = min(end_cp, 0x10FFFF)
                if num_glyphs is not None:
                    if start_gid >= num_glyphs:
                        continue
                    clamped_end = min(clamped_end, start_cp + (num_glyphs - 1 - start_gid))
                if start_gid == 0:
                    start_cp += 1
                if start_cp <= clamped_end:
                    covered.update(range(start_cp, clamped_end + 1))
    return frozenset(covered)


@lru_cache(maxsize=16)
def _font_cmap(path_str: str) -> frozenset[int]:
    data = Path(path_str).read_bytes()
    if len(data) < 12:
        return frozenset()
    num_tables = struct.unpack_from('>H', data, 4)[0]
    cmap_info: tuple[int, int] | None = None
    num_glyphs: int | None = None
    for index in range(num_tables):
        off = 12 + index * 16
        if off + 16 > len(data):
            break
        tag = data[off:off + 4]
        table_offset, table_length = struct.unpack_from('>II', data, off + 8)
        if tag == b'cmap':
            cmap_info = (table_offset, table_length)
        elif tag == b'maxp' and table_offset + 6 <= len(data):
            num_glyphs = struct.unpack_from('>H', data, table_offset + 4)[0]
    if cmap_info is None:
        return frozenset()
    return _parse_cmap_table(data, cmap_info[0], cmap_info[1], num_glyphs=num_glyphs)


def _visible_chars(text: str) -> list[str]:
    result: list[str] = []
    for ch in text:
        cp = ord(ch)
        if ch.isspace() or unicodedata.category(ch) in {'Cc', 'Cf'}:
            continue
        # Unicode Variation Selectors (standard + IVS) do not require standalone glyph entries.
        if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
            continue
        result.append(ch)
    return result


def missing_glyphs(path: str, text: str) -> list[str]:
    cmap = _font_cmap(str(Path(path).resolve()))
    missing: list[str] = []
    seen: set[str] = set()
    for ch in _visible_chars(text):
        if ord(ch) not in cmap and ch not in seen:
            seen.add(ch)
            missing.append(ch)
    return missing


def has_kana(text: str) -> bool:
    return any('\u3040' <= ch <= '\u30ff' or '\u31f0' <= ch <= '\u31ff' or '\uff66' <= ch <= '\uff9f' for ch in text)


def has_hangul(text: str) -> bool:
    return any('\uac00' <= ch <= '\ud7a3' or '\u1100' <= ch <= '\u11ff' or '\u3130' <= ch <= '\u318f' for ch in text)


def has_han(text: str) -> bool:
    return any('\u4e00' <= ch <= '\u9fff' or '\u3400' <= ch <= '\u4dbf' for ch in text)


def has_cjk_or_kana(text: str) -> bool:
    return has_kana(text) or has_han(text)


def cjk_profile_for_language(language: str | None = None) -> str:
    lang = str(language or 'en').strip().lower()
    if lang == 'ja':
        return 'jp'
    if lang == 'ko':
        return 'kr'
    return 'title_card'


def dialogue_profile_for_language(language: str) -> str:
    return {'ja': 'jp', 'ko': 'kr'}.get(language.strip().lower(), 'default')


def text_profile(language: str, legacy: str = 'title_card') -> str:
    return 'default' if str(language or 'en').strip().lower() in {'de', 'es', 'fr', 'it', 'pt'} else legacy


def font_for_text(
    text: str,
    *,
    language: str | None = None,
    default_profile: str = 'default',
    strict: bool = False,
) -> str:
    """Choose a bundled font by language and script, verified against actual glyph coverage."""
    lang = str(language or 'en').strip().lower()
    sample = str(text or '')
    candidates: list[str] = []

    def add(profile: str) -> None:
        if profile not in candidates:
            candidates.append(profile)

    if lang == 'ja':
        if has_hangul(sample) and not has_kana(sample):
            add('kr')
        add('jp')
        add('title_card')
        add('kr')
        add(default_profile)
    elif lang == 'ko':
        if has_kana(sample) and not has_hangul(sample):
            add('jp')
        add('kr')
        add('jp')
        add('title_card')
        add(default_profile)
    else:
        if has_hangul(sample):
            add('kr')
            add('jp')
            add('title_card')
        elif has_kana(sample):
            add('jp')
            add('title_card')
            add('kr')
        elif has_han(sample):
            add('title_card')
            add('jp')
            add('kr')
        add(default_profile)
        add('title_card')
        add('jp')
        add('kr')
        add('default')

    if not _visible_chars(sample):
        return font_path(candidates[0])

    best_path = None
    best_missing: list[str] | None = None
    for profile in candidates:
        candidate_path = font_path(profile)
        missing = missing_glyphs(candidate_path, sample)
        if not missing:
            return candidate_path
        if best_missing is None or len(missing) < len(best_missing):
            best_path = candidate_path
            best_missing = missing

    if strict and best_missing:
        preview = ''.join(best_missing[:8])
        raise RuntimeError(f'内置字体缺少以下字符的字形，请调整文案：{preview}')
    return best_path or font_path(default_profile)
