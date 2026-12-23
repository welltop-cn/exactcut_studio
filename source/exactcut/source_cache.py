"""Episode and subtitle files keyed by drama, variant, and episode, outside any batch directory."""
from __future__ import annotations

import contextvars
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import threading
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from .dialogue_subtitles import SRT_LOCALES, normalize_language, read_srt_file, subtitle_locale, uses_clean_source
from .runtime import data_root, environment, source_root
from .storage import GIB, require_space, policy
from .util import file_sha256, now_iso, write_json_atomic
from . import diagnostics as diag

EVICT_BELOW = 20 * GIB
EPISODE_BUDGET = 2 * GIB
SUBTITLE_BUDGET = 4 * 1024 * 1024
FETCH_TOTAL_TIMEOUT = 7200
FETCH_IDLE_TIMEOUT = 300
EPISODE_TEXT = re.compile(r'EP([1-9]\d{0,2})(?!\d)')
_REUSED = contextvars.ContextVar('exactcut_source_reused', default=())
_EXCLUSIVE = contextvars.ContextVar('exactcut_exclusive_episodes', default=frozenset())
_HELD: dict[tuple[str, str, str], object] = {}


def check_drama(drama_id: str) -> None:
    if not isinstance(drama_id, str) or not drama_id.isascii() or not drama_id.isdigit() or not 101050 <= int(drama_id) <= 999999:
        raise RuntimeError(f'无效剧号：{drama_id}')


def check_episode(episode: str) -> None:
    match = re.fullmatch(r'EP([1-9]\d{0,2})', episode or '')
    if not match or not 1 <= int(match.group(1)) <= 500:
        raise RuntimeError(f'无效集号：{episode}')


def check_variant(variant: str) -> str:
    if variant in {'embedded', 'clean'}:
        return variant
    if (variant or '').startswith('subtitles/') and variant.removeprefix('subtitles/') in SRT_LOCALES.values():
        return variant
    raise RuntimeError(f'无效物料类型：{variant}')


def _variant_dir(drama_id: str, variant: str) -> Path:
    base = source_root() / drama_id
    if variant == 'embedded':
        return base
    if variant == 'clean':
        return base / 'clean'
    locale = variant.split('/', 1)[1]
    return base / 'subtitles' / locale


def _resource_path(drama_id: str, variant: str, episode: str) -> Path:
    suffix = '.srt' if variant.startswith('subtitles/') else '.mp4'
    return _variant_dir(drama_id, variant) / f'{episode}{suffix}'


def _lock_path(drama_id: str, variant: str, episode: str) -> Path:
    return _variant_dir(drama_id, variant) / f'{episode}.lock'


def reused_episodes() -> list[str]:
    return list(_REUSED.get())


@contextmanager
def episode_lock(drama_id: str, episode: str, *, blocking=True, variant: str = 'embedded'):
    check_drama(drama_id)
    check_episode(episode)
    variant = check_variant(variant)
    path = _lock_path(drama_id, variant, episode)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o750)
    key = (drama_id, variant, episode)
    held = _EXCLUSIVE.get()
    token = _EXCLUSIVE.set(held | {key})
    try:
        with path.open('a+') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                diag.event('source.lock_wait', drama_id=drama_id, variant=variant, episode=episode)
                from .stage_results import ResourceDeferred
                raise ResourceDeferred(time.time() + 1, f'正片正在使用：{episode}，稍后重试') from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        _EXCLUSIVE.reset(token)


def hold_shared(drama_id: str, episode: str, *, variant: str = 'embedded') -> None:
    """Shared lock held until this process exits. Review and master call this before opening the file."""
    check_drama(drama_id)
    check_episode(episode)
    variant = check_variant(variant)
    key = (drama_id, variant, episode)
    if key in _HELD:
        return
    path = _lock_path(drama_id, variant, episode)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+')
    fcntl.flock(handle, fcntl.LOCK_SH)
    _HELD[key] = handle


def _cache_key(path: Path) -> tuple[str, str, str] | None:
    try:
        relative = Path(path).resolve().relative_to(source_root().resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    parts = relative.parts
    if len(parts) == 2 and parts[1].endswith('.mp4'):
        return parts[0], 'embedded', Path(parts[1]).stem
    if len(parts) == 3 and parts[1] == 'clean' and parts[2].endswith('.mp4'):
        return parts[0], 'clean', Path(parts[2]).stem
    if len(parts) == 4 and parts[1] == 'subtitles' and parts[2] in SRT_LOCALES.values() and parts[3].endswith('.srt'):
        return parts[0], f'subtitles/{parts[2]}', Path(parts[3]).stem
    return None


def hold_shared_for(path: Path) -> None:
    key = _cache_key(path)
    if key:
        hold_shared(key[0], key[2], variant=key[1])


@contextmanager
def shared_for(path: Path):
    """Shared lock for one read. Released on exit so the web process does not pin the episode."""
    key = _cache_key(path)
    if key is None or key in _HELD:
        yield
        return
    lock = _lock_path(key[0], key[1], key[2])
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = lock.open('a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _usable(path: Path) -> bool:
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size <= 0:
            return False
        from .material_download import validate_downloaded_video
        validate_downloaded_video(path)
    except (FileNotFoundError, RuntimeError):
        return False
    return True


def _usable_subtitle(path: Path, episode: str = '') -> bool:
    try:
        if not path.is_file() or path.is_symlink():
            return False
        read_srt_file(path, episode=episode)
    except (FileNotFoundError, RuntimeError, ValueError, OSError):
        return False
    return True


def _reserve_for_fetch(*, budget_bytes: int | None = None) -> None:
    limits = policy()
    budget = limits['episode_budget_bytes'] if budget_bytes is None else budget_bytes
    root = source_root()
    root.mkdir(parents=True, exist_ok=True)
    anchor = root
    while not anchor.exists():
        anchor = anchor.parent
    free = shutil.disk_usage(anchor).free
    total = source_bytes(root)
    reclaim = max(limits['source_evict_below_bytes'] - free,
                  total + budget - limits['source_cache_bytes'])
    if reclaim > 0:
        evict_oldest(required_bytes=reclaim)
    if source_bytes(root) + budget > limits['source_cache_bytes']:
        raise ValueError('正片缓存容量不足：使用中的正片不能回收，请归档已完成批次或调整缓存上限')
    require_space(root, budget)


def _no_symlink_under(root: Path, path: Path) -> bool:
    cursor = path
    while cursor != root:
        if cursor.is_symlink():
            return False
        cursor = cursor.parent
    return True


def source_bytes(root: Path) -> int:
    total = 0
    for pattern in ('*/*.mp4', '*/clean/*.mp4', '*/subtitles/*/*.srt'):
        for path in root.glob(pattern):
            if path.is_file() and _no_symlink_under(root, path):
                total += path.stat().st_size
    return total


def hub_script() -> Path:
    return Path(__file__).resolve().parents[2] / 'integrations/drama-material-hub/scripts/material_hub.py'


def _fetch_argv() -> list[str] | None:
    if os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') != '1':
        return None
    raw = os.environ.get('EXACTCUT_MATERIAL_FETCH_CMD', '').strip()
    if raw:
        return shlex.split(raw)
    script = hub_script()
    if script.is_file():
        return [sys.executable, str(script), 'fetch-episode']
    return None


def _head_episode_argv() -> list[str] | None:
    argv = _fetch_argv()
    if argv and argv[-1] == 'fetch-episode':
        return [*argv[:-1], 'head-episode']
    if argv and argv[-1] == 'exactcut.dev_fetch':
        return [*argv, 'head-episode']
    return None


def _fetch_clean_argv() -> list[str] | None:
    if os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') != '1':
        return None
    raw = os.environ.get('EXACTCUT_CLEAN_FETCH_CMD', '').strip()
    if raw:
        return shlex.split(raw)
    script = hub_script()
    if script.is_file():
        return [sys.executable, str(script), 'fetch-clean-episode']
    return None


def _fetch_subtitle_argv() -> list[str] | None:
    if os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') != '1':
        return None
    raw = os.environ.get('EXACTCUT_SUBTITLE_FETCH_CMD', '').strip()
    if raw:
        return shlex.split(raw)
    script = hub_script()
    if script.is_file():
        return [sys.executable, str(script), 'fetch-subtitle']
    return None


def _head_subtitle_argv() -> list[str] | None:
    if os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') != '1':
        return None
    raw = os.environ.get('EXACTCUT_SUBTITLE_HEAD_CMD', '').strip()
    if raw:
        return shlex.split(raw)
    if os.environ.get('EXACTCUT_SUBTITLE_FETCH_CMD', '').strip():
        return None
    script = hub_script()
    if script.is_file():
        return [sys.executable, str(script), 'head-subtitle']
    return None


class SourceNotFoundError(RuntimeError):
    """The provider confirmed that this specific remote object is missing."""


class EmbeddedSourceMissingError(SourceNotFoundError):
    pass


def _source_not_found(code: int, output: str) -> bool:
    if code != 44:
        return False
    try:
        payload = json.loads(output.rstrip().split('\n')[-1])
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get('code') == 'source_not_found'


def _run_fetch(argv: list[str], drama_id: str, episode: str, dest: Path, on_progress=None, *, variant: str = 'embedded') -> None:
    from .runtime import require_material_fetch
    part = dest.with_name(dest.name + '.part')
    part.parent.mkdir(parents=True, exist_ok=True)
    success = False
    process = None
    previous = signal.getsignal(signal.SIGTERM)
    started = time.monotonic()
    tail = deque(maxlen=8)
    errors = deque(maxlen=8)
    readers = []
    diag.event('source.fetch_started', drama_id=drama_id, variant=variant, episode=episode)

    def on_term(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, on_term)
    try:
        require_material_fetch()
        process = subprocess.Popen(argv + [drama_id, episode, str(part)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def drain(stream, lines):
            with stream:
                for chunk in iter(lambda: stream.readline(2048), b''):
                    lines.append(chunk.decode('utf-8', errors='replace'))

        for stream, lines in ((process.stdout, tail), (process.stderr, errors)):
            reader = threading.Thread(target=drain, args=(stream, lines), daemon=True)
            reader.start()
            readers.append(reader)
        code = _wait_fetch(process, part, episode, on_progress)
        for reader in readers:
            reader.join(timeout=1)
        if code != 0:
            if _source_not_found(code, ''.join(tail)):
                error = EmbeddedSourceMissingError if variant == 'embedded' else SourceNotFoundError
                raise error(f'{episode} 原片不存在')
            diag.event('source.fetch_failed', level='error', drama_id=drama_id, variant=variant, episode=episode,
                       exit_code=code, provider_error=''.join(errors or tail)[-1800:])
            raise RuntimeError(f'物料命令失败：{episode}')
        from .material_download import validate_downloaded_video
        validate_downloaded_video(part)
        digest = file_sha256(part)
        size = part.stat().st_size
        os.replace(part, dest)
        write_json_atomic(dest.with_suffix('.json'), {
            'sha256': digest, 'bytes': size, 'fetched_at': now_iso(), 'complete': True, 'variant': variant,
        })
        success = True
        diag.event('source.fetch_completed', drama_id=drama_id, variant=variant, episode=episode, bytes=size,
                   duration_ms=round((time.monotonic()-started)*1000), sha256=digest)
    except BaseException as exc:
        diag.event('source.fetch_aborted', level='error', drama_id=drama_id, variant=variant, episode=episode, error=exc,
                   duration_ms=round((time.monotonic()-started)*1000))
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        if not success:
            part.unlink(missing_ok=True)
        for reader in readers:
            if reader.is_alive():
                reader.join(timeout=1)


def _parse_etag_from_output(output: str) -> str:
    for raw in reversed(output.splitlines()):
        line = raw.strip()
        if not line.startswith('{'):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get('etag'):
            return str(payload['etag']).strip('"')
    return ''


def _remote_subtitle_etag(drama_id: str, locale: str, episode: str) -> str | None:
    argv = _head_subtitle_argv()
    if argv is None:
        return None
    try:
        result = subprocess.run(
            argv + [drama_id, locale, episode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        diag.event('source.subtitle_head_failed', level='warning', drama_id=drama_id, locale=locale, episode=episode, error=exc)
        return None
    if result.returncode != 0:
        diag.event('source.subtitle_head_failed', level='warning', drama_id=drama_id, locale=locale, episode=episode,
                   exit_code=result.returncode, stderr=(result.stderr or '')[-400:])
        return None
    etag = _parse_etag_from_output(result.stdout or '')
    return etag or None


def _run_fetch_subtitle(argv: list[str], drama_id: str, locale: str, episode: str, dest: Path) -> None:
    from .runtime import require_material_fetch
    part = dest.with_name(dest.name + '.part')
    part.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    diag.event('source.subtitle_fetch_started', drama_id=drama_id, locale=locale, episode=episode)
    try:
        require_material_fetch()
        result = subprocess.run(
            argv + [drama_id, locale, episode, str(part)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            if _source_not_found(result.returncode, result.stdout or ''):
                raise SourceNotFoundError(f'缺少字幕文件：{episode}（{locale}）')
            diag.event('source.subtitle_fetch_failed', level='error', drama_id=drama_id, locale=locale,
                       episode=episode, exit_code=result.returncode, provider_error=(result.stderr or result.stdout or '')[-1800:])
            raise RuntimeError(f'缺少字幕文件：{episode}（{locale}）')
        read_srt_file(part, episode=episode)
        digest = file_sha256(part)
        size = part.stat().st_size
        etag = _parse_etag_from_output(result.stdout or '')
        os.replace(part, dest)
        meta = {
            'sha256': digest,
            'bytes': size,
            'fetched_at': now_iso(),
            'complete': True,
            'variant': f'subtitles/{locale}',
            'locale': locale,
        }
        if etag:
            meta['etag'] = etag
        write_json_atomic(dest.with_suffix('.json'), meta)
        diag.event('source.subtitle_fetch_completed', drama_id=drama_id, locale=locale, episode=episode,
                   bytes=size, duration_ms=round((time.monotonic() - started) * 1000), sha256=digest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _incoming_download(part: Path):
    """Bytes already on disk for this episode, including oss2's resumable temp file."""
    paths = [part, *sorted(part.parent.glob(part.name + '.tmp-*'))]
    signature = []
    files = 0
    total = 0
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        if not stat.st_size and path != part:
            continue
        signature.append((path.name, stat.st_size, stat.st_mtime_ns, stat.st_blocks))
        files += 1
        total += stat.st_blocks * 512
    progress = part.with_name(part.name + '.progress.json')
    try:
        stat = progress.stat()
        payload = json.loads(progress.read_text(encoding='utf-8'))
        received, expected = payload['received'], payload['total']
        if isinstance(received, int) and isinstance(expected, int) and 0 <= received <= expected and expected > 0:
            signature.append((progress.name, stat.st_mtime_ns, received))
            return tuple(signature), files, received, expected
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return tuple(signature), files, total, 0


def _wait_fetch(process, part: Path, episode: str, on_progress=None) -> int:
    """Allow slow overseas downloads while stopping after 300s without file activity."""
    elapsed = idle = 0.0
    previous = time.monotonic()
    signature = object()
    while process.poll() is None:
        now = time.monotonic()
        delta = now - previous
        previous = now
        delta = delta if delta < 10 else 2.0
        elapsed += delta
        current, files, received, total = _incoming_download(part)
        if current != signature:
            idle = 0.0
            signature = current
            if on_progress is not None:
                on_progress(episode, received, total)
        else:
            idle += delta
        diag.throttled('source.progress', str(part), interval=30, episode=episode,
                       drama_id=part.parent.name, received_bytes=received, total_bytes=total,
                       elapsed_seconds=round(elapsed, 1), idle_seconds=round(idle, 1))
        if elapsed >= FETCH_TOTAL_TIMEOUT or idle >= FETCH_IDLE_TIMEOUT:
            reason = '下载总时长超限' if elapsed >= FETCH_TOTAL_TIMEOUT else '下载长时间无文件进展'
            diag.event('source.timeout', level='error', episode=episode, drama_id=part.parent.name,
                       reason=reason, received_bytes=received, total_bytes=total, idle_seconds=idle, elapsed_seconds=elapsed)
            raise TimeoutError(reason + '，已停止本次下载，可重试')
        time.sleep(2 if FETCH_IDLE_TIMEOUT >= 2 else 0.05)
    return process.returncode


def _ensure_one(drama_id: str, episode: str, on_progress=None, *, variant: str = 'embedded') -> tuple[Path, bool]:
    dest = _resource_path(drama_id, variant, episode)
    if _usable(dest):
        diag.event('source.cache_hit', drama_id=drama_id, variant=variant, episode=episode)
        return dest, True
    with episode_lock(drama_id, episode, blocking=False, variant=variant):
        if _usable(dest):
            return dest, True
        _reserve_for_fetch()
        argv = _fetch_clean_argv() if variant == 'clean' else _fetch_argv()
        if argv is None:
            diag.event('source.unavailable', level='error', drama_id=drama_id, variant=variant, episode=episode, reason='fetch_command_missing')
            label = '无字幕正片' if variant == 'clean' else '剪辑必需正片'
            raise RuntimeError(f'缺少{label}：{episode}')
        if variant == 'embedded':
            _run_fetch(argv, drama_id, episode, dest, on_progress)
        else:
            _run_fetch(argv, drama_id, episode, dest, on_progress, variant=variant)
        if not _usable(dest):
            label = '无字幕正片' if variant == 'clean' else '剪辑必需正片'
            raise RuntimeError(f'缺少{label}：{episode}')
        return dest, False


def _ensure_one_subtitle(drama_id: str, locale: str, episode: str, *, refresh: bool = False) -> tuple[Path, bool]:
    variant = f'subtitles/{locale}'
    dest = _resource_path(drama_id, variant, episode)
    usable = _usable_subtitle(dest, episode=episode)
    if usable and not refresh:
        diag.event('source.subtitle_cache_hit', drama_id=drama_id, locale=locale, episode=episode)
        return dest, True
    if usable and refresh:
        meta = _read_json(dest.with_suffix('.json'))
        cached_etag = str(meta.get('etag') or '').strip('"') if isinstance(meta, dict) else ''
        remote_etag = _remote_subtitle_etag(drama_id, locale, episode)
        if remote_etag is None or (cached_etag and remote_etag == cached_etag):
            diag.event('source.subtitle_cache_hit', drama_id=drama_id, locale=locale, episode=episode)
            return dest, True
    with episode_lock(drama_id, episode, blocking=False, variant=variant):
        if _usable_subtitle(dest, episode=episode) and not refresh:
            return dest, True
        _reserve_for_fetch(budget_bytes=SUBTITLE_BUDGET)
        argv = _fetch_subtitle_argv()
        if argv is None:
            if _usable_subtitle(dest, episode=episode):
                return dest, True
            raise RuntimeError(f'缺少字幕文件：{episode}（{locale}）')
        _run_fetch_subtitle(argv, drama_id, locale, episode, dest)
        if not _usable_subtitle(dest, episode=episode):
            raise RuntimeError(f'字幕文件校验失败：{episode}（{locale}）')
        return dest, False


def ensure(drama_id: str, episodes, on_progress=None) -> dict[str, Path]:
    check_drama(drama_id)
    found: dict[str, Path] = {}
    reused: list[str] = []
    for episode in sorted(dict.fromkeys(episodes), key=lambda ep: int(ep[2:]) if re.fullmatch(r'EP\d+', ep or '') else 0):
        check_episode(episode)
        path, hit = _ensure_one(drama_id, episode, on_progress, variant='embedded')
        found[episode] = path
        if hit:
            reused.append(episode)
    _REUSED.set(tuple(reused))
    return found


def _head_episode(drama: str, episode: str) -> None:
    from .runtime import require_material_fetch
    require_material_fetch()
    argv = _head_episode_argv()
    if not argv:
        raise RuntimeError('未配置正片探测命令')
    result = subprocess.run([*argv, drama, episode], capture_output=True, text=True, timeout=30)
    if _source_not_found(result.returncode, result.stdout):
        raise EmbeddedSourceMissingError(f'{episode} 原片不存在')
    if result.returncode != 0:
        raise RuntimeError(f'正片探测失败：{episode}（退出码 {result.returncode}）')


def _embedded_check_path(drama: str, episode: str) -> Path:
    return source_root() / drama / f'{episode}.embedded-check.json'


def _record_embedded_miss(drama: str, episode: str) -> None:
    # A negative cache hint must never contend with readers of the clean video.
    try:
        path = _embedded_check_path(drama, episode)
        if _no_symlink_under(source_root(), path):
            write_json_atomic(path, {'embedded_checked_at': time.time()})
    except (OSError, RuntimeError, ValueError) as exc:
        diag.event('source.embedded_check_write_failed', level='warning', drama_id=drama, episode=episode, error=exc)


def embedded_recheck_due(drama: str, episode: str) -> bool:
    if not _head_episode_argv() or environment() not in {'development', 'production'}:
        return False
    path = _embedded_check_path(drama, episode)
    meta = _read_json(path) if _no_symlink_under(source_root(), path) else None
    checked = meta.get('embedded_checked_at') if isinstance(meta, dict) else None
    return not isinstance(checked, (int, float)) or time.time() - checked >= 24 * 3600


def _ensure_english_episode(drama: str, ep: str, on_progress, refresh: bool) -> tuple[Path, bool]:
    embedded = _resource_path(drama, 'embedded', ep)
    if _usable(embedded):
        return embedded, True
    locale = SRT_LOCALES['en']
    clean = _resource_path(drama, 'clean', ep)
    subtitle = _resource_path(drama, f'subtitles/{locale}', ep)
    root = source_root()
    if not _no_symlink_under(root, clean) or not _no_symlink_under(root, subtitle):
        raise RuntimeError(f'{ep} 回退缓存禁止使用符号链接')
    clean_hit = _usable(clean)
    cached = clean_hit and _usable_subtitle(subtitle, episode=ep)
    if cached:
        if embedded_recheck_due(drama, ep):
            try:
                _head_episode(drama, ep)
                return _ensure_one(drama, ep, on_progress, variant='embedded')
            except SourceNotFoundError:
                _record_embedded_miss(drama, ep)
            except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                from .stage_results import ResourceDeferred
                if isinstance(exc, ResourceDeferred):
                    raise
                diag.event('source.embedded_recheck_failed', level='warning', drama_id=drama, episode=ep, error=exc)
        if not refresh:
            return clean, True
    else:
        try:
            return _ensure_one(drama, ep, on_progress, variant='embedded')
        except SourceNotFoundError:
            pass

    # Finish and unlock each resource before acquiring the next variant's lock.
    try:
        _ensure_one_subtitle(drama, locale, ep, refresh=refresh)
    except SourceNotFoundError as exc:
        raise SourceNotFoundError(f'{ep} 缺少带英字原片，且无可用的英文字幕（{locale}）') from exc
    if cached:
        return clean, True
    if not clean_hit:
        clean, clean_hit = _ensure_one(drama, ep, on_progress, variant='clean')
    _record_embedded_miss(drama, ep)
    diag.event('source.english_fallback', drama_id=drama, episode=ep)
    return clean, clean_hit


def ensure_english_with_fallback(drama_id: str, episodes, on_progress=None, refresh_subtitles=False) -> dict[str, Path]:
    check_drama(drama_id)
    ordered = dict.fromkeys(episodes)
    for episode in ordered:
        check_episode(episode)
    found = {}
    reused = []
    for episode in sorted(ordered, key=lambda ep: int(ep[2:])):
        path, hit = _ensure_english_episode(drama_id, episode, on_progress, refresh_subtitles)
        found[episode] = path
        if hit:
            reused.append(episode)
    _REUSED.set(tuple(reused))
    return found


def ensure_clean(drama_id: str, episodes, on_progress=None) -> dict[str, Path]:
    check_drama(drama_id)
    found: dict[str, Path] = {}
    reused: list[str] = []
    for episode in sorted(dict.fromkeys(episodes), key=lambda ep: int(ep[2:]) if re.fullmatch(r'EP\d+', ep or '') else 0):
        check_episode(episode)
        path, hit = _ensure_one(drama_id, episode, on_progress, variant='clean')
        found[episode] = path
        if hit:
            reused.append(episode)
    _REUSED.set(tuple(reused))
    return found


def ensure_subtitles(drama_id: str, language: str, episodes, *, refresh: bool = False) -> dict[str, Path]:
    check_drama(drama_id)
    locale = subtitle_locale(language)
    if not locale:
        return {}
    found: dict[str, Path] = {}
    for episode in sorted(dict.fromkeys(episodes), key=lambda ep: int(ep[2:]) if re.fullmatch(r'EP\d+', ep or '') else 0):
        check_episode(episode)
        path, _ = _ensure_one_subtitle(drama_id, locale, episode, refresh=refresh)
        found[episode] = path
    return found


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _draft_body(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    body = payload.get('draft')
    return body if isinstance(body, dict) else payload


def _variants_for_language(language) -> tuple[str, ...]:
    try:
        lang = normalize_language(language)
    except ValueError:
        lang = 'en'
    if uses_clean_source(lang):
        locale = subtitle_locale(lang)
        return ('clean', f'subtitles/{locale}')
    return ('embedded', 'clean', f"subtitles/{SRT_LOCALES['en']}")


def _add_resource(keep: set[tuple[str, str, str]], drama: str, episode: str, language) -> None:
    for variant in _variants_for_language(language):
        keep.add((drama, variant, episode))


def _add_confirmed(keep: set, path: Path, *, with_variant: bool = False) -> None:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        return
    drama = str(payload.get('drama_id') or '').strip()
    manifest_lang = payload.get('subtitle_language') or 'en'
    for request in payload.get('requests') or []:
        if not isinstance(request, dict):
            continue
        lang = request.get('subtitle_language') or manifest_lang
        for item in request.get('timeline') or []:
            if not isinstance(item, dict) or item.get('type') != 'episode':
                continue
            episode = item.get('episode')
            if isinstance(episode, str) and episode:
                if with_variant:
                    _add_resource(keep, drama, episode, lang)
                else:
                    keep.add((drama, episode))


def _add_timeline_text(keep: set, path: Path, *, with_variant: bool = False) -> None:
    payload = _read_json(path)
    body = _draft_body(payload)
    drama = str(body.get('drama_id') or '').strip()
    lang = body.get('subtitle_language') or 'en'
    for row in body.get('rows') or []:
        if not isinstance(row, dict):
            continue
        for match in EPISODE_TEXT.finditer(str(row.get('timeline_text') or '')):
            number = int(match.group(1))
            if 1 <= number <= 500:
                if with_variant:
                    _add_resource(keep, drama, f'EP{number}', lang)
                else:
                    keep.add((drama, f'EP{number}'))
        for clip in row.get('clips') or []:
            if not isinstance(clip, dict):
                continue
            raw_ep = re.sub(r'(?i)^ep', '', str(clip.get('episode') or '').strip())
            if raw_ep.isdigit() and 1 <= int(raw_ep) <= 500:
                ep = f'EP{int(raw_ep)}'
                if with_variant:
                    _add_resource(keep, drama, ep, lang)
                else:
                    keep.add((drama, ep))


def _add_plots(keep: set, path: Path, *, with_variant: bool = False) -> None:
    payload = _read_json(path)
    body = _draft_body(payload)
    drama = str(body.get('drama_id') or '').strip()
    lang = body.get('subtitle_language') or 'en'
    for output in body.get('outputs') or []:
        if not isinstance(output, dict):
            continue
        for plot in output.get('plots') or []:
            if not isinstance(plot, dict):
                continue
            episode = str(plot.get('episode') or '')
            if episode:
                if with_variant:
                    _add_resource(keep, drama, episode, lang)
                else:
                    keep.add((drama, episode))


def named_resources() -> set[tuple[str, str, str]]:
    """Variant-aware (drama, variant, episode) resources referenced by unarchived batches."""
    keep: set[tuple[str, str, str]] = set()
    root = data_root() / '.web-state' / 'batches'
    if not root.is_dir():
        return keep
    for batch in root.iterdir():
        if not batch.is_dir():
            continue
        control = _read_json(batch / 'control.json')
        if isinstance(control, dict) and control.get('archived'):
            continue
        media_state = _read_json(batch / 'media-state.json')
        if isinstance(media_state, dict):
            if (media_state.get('control') or {}).get('archived') or media_state.get('deleted_at'):
                continue
            for version in (media_state.get('versions') or {}).values():
                if not isinstance(version, dict) or version.get('status') not in {'queued', 'processing'}:
                    continue
                manifest = version.get('manifest')
                if isinstance(manifest, dict):
                    drama = str(manifest.get('drama_id') or '').strip()
                    lang = manifest.get('subtitle_language') or 'en'
                    for req in manifest.get('requests') or []:
                        if not isinstance(req, dict):
                            continue
                        req_lang = req.get('subtitle_language') or lang
                        for item in req.get('timeline') or []:
                            if isinstance(item, dict) and item.get('type') == 'episode' and item.get('episode'):
                                _add_resource(keep, drama, str(item['episode']), req_lang)
        confirmed = batch / 'confirmed.json'
        draft = batch / 'draft.json'
        if confirmed.is_file():
            _add_confirmed(keep, confirmed, with_variant=True)
        elif draft.is_file():
            _add_timeline_text(keep, draft, with_variant=True)
        if draft.is_file():
            _add_plots(keep, draft, with_variant=True)
        wanted = _read_json(batch / 'source-prefetch.json')
        if isinstance(wanted, dict):
            drama = wanted.get('drama_id')
            lang = wanted.get('subtitle_language') or 'en'
            for episode in wanted.get('episodes', []):
                try:
                    check_drama(drama)
                    check_episode(episode)
                except (RuntimeError, TypeError):
                    continue
                _add_resource(keep, drama, episode, lang)
    return keep


def named_episodes() -> set[tuple[str, str]]:
    """Embedded (drama, episode) pairs named by unarchived batches (backward compatible)."""
    return {(drama, episode) for drama, variant, episode in named_resources() if variant == 'embedded'}


def _locked_unlink(directory: Path, episode: str, meta: Path, data_file: Path) -> bool:
    lock = directory / f'{episode}.lock'
    if lock.is_symlink() or data_file.is_symlink():
        return False
    with lock.open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            data_file.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
            return True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def evict_oldest(*, required_bytes=None) -> dict[str, int]:
    root = source_root()
    if not root.is_dir():
        return {'removed': 0}
    keep_resources = named_resources()
    # Respect tests or callers that monkeypatch named_episodes().
    for item in named_episodes():
        if isinstance(item, tuple) and len(item) == 2:
            keep_resources.add((item[0], 'embedded', item[1]))
    busy = _EXCLUSIVE.get()
    removed = freed = 0
    candidates: list[tuple[float, Path, Path]] = []
    for pattern, suffix in (('*/*.json', '.mp4'), ('*/clean/*.json', '.mp4'), ('*/subtitles/*/*.json', '.srt')):
        for meta in root.glob(pattern):
            if not _no_symlink_under(root, meta):
                continue
            episode = meta.stem
            if not re.fullmatch(r'EP[1-9]\d{0,2}', episode):
                continue
            data_file = meta.with_suffix(suffix)
            try:
                mtime = meta.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, meta, data_file))
    candidates.sort(key=lambda item: item[0])
    for _, meta, data_file in candidates:
        episode = meta.stem
        payload = _read_json(meta)
        if not isinstance(payload, dict) or payload.get('complete') is not True:
            continue
        key = _cache_key(data_file)
        if key is None or key in keep_resources or key in busy:
            continue
        if data_file.is_symlink():
            continue
        size = data_file.stat().st_size if data_file.is_file() else 0
        if _locked_unlink(meta.parent, episode, meta, data_file):
            removed += 1
            freed += size
            if required_bytes is not None and freed >= required_bytes:
                break
    return {'removed': removed}


def cached_names(drama_id: str, *, variant: str = 'embedded') -> list[str]:
    check_drama(drama_id)
    variant = check_variant(variant)
    directory = _variant_dir(drama_id, variant)
    if not directory.is_dir():
        return []
    suffix = '.srt' if variant.startswith('subtitles/') else '.mp4'
    return sorted(path.stem for path in directory.glob(f'EP*{suffix}') if path.is_file() and not path.is_symlink())


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ['evict']:
        evict_oldest()
        return 0
    raise SystemExit('用法：python -m exactcut.source_cache evict')


if __name__ == '__main__':
    raise SystemExit(main())
