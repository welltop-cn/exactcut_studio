from __future__ import annotations

import json
import re
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .errors import MissingSourceError, ValidationError
from .runtime import source_root
from .util import load_config
from . import diagnostics as diag


_encoder_budget=ContextVar("encoder_budget",default=None)


@contextmanager
def encoder_scope(threads):
    if type(threads) is not int or not 1<=threads<=8:raise ValueError("encoder budget must be an integer from 1 to 8")
    previous=_encoder_budget.get();token=_encoder_budget.set(min(threads,previous) if previous is not None else threads)
    try:yield
    finally:_encoder_budget.reset(token)


def encoder_limit():
    section = load_config().get('media', {})
    if not isinstance(section, dict):
        raise ValueError('media 必须为对象')
    encoder_threads = section.get('encoder_threads', 4)
    if isinstance(encoder_threads, bool) or not isinstance(encoder_threads, int) or not 1 <= encoder_threads <= 8:
        raise ValueError('media.encoder_threads 必须为 1 到 8 的整数')
    budget=_encoder_budget.get()
    return min(encoder_threads,budget) if budget is not None else encoder_threads


def bounded_ffmpeg(command: list[str]) -> list[str]:
    """Our media commands have one output; decoder options belong to each input."""
    if not command or Path(command[0]).name != 'ffmpeg':return command
    encoder_threads=encoder_limit()
    bounded = [command[0], '-filter_threads', '1', '-filter_complex_threads', '1']
    for value in command[1:-1]:
        if value == '-i':
            bounded.extend(['-threads', '1'])
        bounded.append(value)
    return [*bounded, '-threads', str(encoder_threads), command[-1]]


def run_checked(command: list[str], *, capture: bool = True, timeout: int = 3600,
                light: bool = False) -> subprocess.CompletedProcess[str]:
    """light=True marks short ffmpeg work (single frames, stream copy, mux) that takes no slot."""
    command = bounded_ffmpeg(command)
    started = time.monotonic()
    tool = Path(command[0]).name
    diag.event('media.started', tool=tool, timeout_seconds=timeout)
    try:
        from contextlib import nullcontext
        from . import editor_resources,processing_cancel
        # Metadata probes and light ffmpeg are sub-second; only long CPU work
        # (encodes, full-frame -show_frames indexing) waits for a media slot.
        short=light or (tool=='ffprobe' and '-show_frames' not in command)
        with nullcontext() if short else editor_resources.media_stage():
            result = processing_cancel.run(command, text=True, capture_output=capture, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        diag.event('media.timeout', level='error', tool=tool, timeout_seconds=timeout,
                   duration_ms=round((time.monotonic()-started)*1000))
        raise RuntimeError('媒体处理超时，已停止，可查看日志后重试') from exc
    diag.event('media.completed', level='info' if result.returncode == 0 else 'error', tool=tool,
               exit_code=result.returncode, duration_ms=round((time.monotonic()-started)*1000),
               stderr_tail=(result.stderr or '')[-1800:] if result.returncode else None)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()[-4000:]
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(command[:5])}\n{detail}")
    return result


def ffprobe(path: Path) -> dict[str, Any]:
    result = run_checked([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)
    ], timeout=30)
    return json.loads(result.stdout)


def duration_ms(path: Path) -> int:
    payload = ffprobe(path)
    return round(float(payload.get("format", {}).get("duration") or 0) * 1000)


def _project_drama_id(project_dir: Path) -> str:
    config = project_dir / "project.json"
    if config.is_file():
        try:
            value = str(json.loads(config.read_text(encoding="utf-8")).get("project_id") or "").strip().strip("#")
        except (OSError, ValueError):
            value = ""
        if value:
            return value
    return project_dir.name if re.fullmatch(r"\d{6}", project_dir.name) else ""


def resolve_episode_video(project_dir: Path, episode: str) -> Path:
    drama_id = _project_drama_id(project_dir)
    if drama_id:
        root = source_root() / drama_id
        for name in (episode, episode.upper()):
            cached = root / f"{name}.mp4"
            if cached.is_file() and not cached.is_symlink():
                return cached.resolve()
    directory = project_dir / "source" / "videos"
    candidates = [
        directory / f"{episode}.mp4",
        directory / f"{episode.lower()}.mp4",
        directory / f"{episode.upper()}.mp4",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    raise MissingSourceError(f"缺少正片：{directory / f'{episode}.mp4'}")


def _strict_shared_file(drama_id: str, rel_parts: tuple[str, ...], names: tuple[str, ...], suffix: str) -> Path | None:
    """Resolve a file strictly inside source_root()/drama_id/<rel_parts> with no symlink escape below source_root."""
    root = source_root()
    root_resolved = root.resolve()
    directory = root / drama_id
    for part in rel_parts:
        directory = directory / part
    # Reject symlinks anywhere below source_root (while allowing macOS /var -> /private/var above source_root).
    cursor = root
    for seg in (drama_id, *rel_parts):
        cursor = cursor / seg
        if cursor.is_symlink():
            return None
    if not directory.is_dir():
        return None
    expected_dir = (root_resolved / drama_id).joinpath(*rel_parts)
    if directory.resolve() != expected_dir:
        return None
    for name in names:
        candidate = directory / f"{name}{suffix}"
        if candidate.is_symlink() or not candidate.is_file():
            continue
        resolved = candidate.resolve()
        if resolved.parent == expected_dir:
            return resolved
    return None


@dataclass(frozen=True)
class ResolvedEpisodeSource:
    video: Path
    subtitle: Path | None
    variant: Literal['embedded', 'clean']


def resolve_episode_source(project_dir: Path, episode: str, *, language: str) -> ResolvedEpisodeSource:
    from .dialogue_subtitles import normalize_language
    lang = normalize_language(language)
    if lang == 'en':
        try:
            return ResolvedEpisodeSource(resolve_episode_video(project_dir, episode), None, 'embedded')
        except MissingSourceError:
            pass
    video = _clean_video(project_dir, episode)
    subtitle = resolve_episode_subtitle(project_dir, episode, language=lang)
    return ResolvedEpisodeSource(video, subtitle, 'clean')


def resolve_source_video(project_dir: Path, episode: str, *, language: str = 'en') -> Path:
    from .dialogue_subtitles import uses_clean_source
    if uses_clean_source(language):
        # Video-only prefetch can finish before the localized SRT is present.
        return _clean_video(project_dir, episode)
    return resolve_episode_source(project_dir, episode, language=language).video


def _clean_video(project_dir: Path, episode: str) -> Path:
    drama_id = _project_drama_id(project_dir)
    if drama_id:
        found = _strict_shared_file(drama_id, ("clean",), (episode, episode.upper()), ".mp4")
        if found is not None:
            return found
    raise MissingSourceError(f"缺少无字幕正片：{episode}")


def resolve_episode_subtitle(project_dir: Path, episode: str, *, language: str) -> Path:
    """Resolve the .srt subtitle file strictly from sources/<drama>/subtitles/<locale>/."""
    from .dialogue_subtitles import SUBTITLE_LABELS, normalize_language, srt_locale_for_language
    lang = normalize_language(language)
    locale = srt_locale_for_language(lang)
    drama_id = _project_drama_id(project_dir)
    if drama_id:
        found = _strict_shared_file(drama_id, ("subtitles", locale), (episode, episode.upper()), ".srt")
        if found is not None:
            return found
    raise MissingSourceError(f"缺少{SUBTITLE_LABELS[lang]}字幕：{episode}")


def _shot_bounds(shot: dict[str, Any]) -> tuple[int, int]:
    start = shot.get("start_ms", shot.get("start", shot.get("start_time_ms")))
    end = shot.get("end_ms", shot.get("end", shot.get("end_time_ms")))
    if isinstance(start, float) and start < 10000:
        start = round(start * 1000)
    if isinstance(end, float) and end < 10000:
        end = round(end * 1000)
    return int(start or 0), int(end or 0)


def load_shots(project_dir: Path, episode: str) -> list[dict[str, Any]]:
    path = project_dir / "data" / "episodes" / f"{episode}.video.json"
    if not path.exists():
        raise ValidationError(f"缺少物理镜头索引：{path}；请先运行 exactcut prepare")
    payload = json.loads(path.read_text(encoding="utf-8"))
    shots = payload.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValidationError(f"物理镜头索引为空：{path}")
    normalized = []
    for index, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        start, end = _shot_bounds(shot)
        if end <= start:
            continue
        normalized.append({
            **shot,
            "shot_id": str(shot.get("shot_id") or f"{episode}-S{index + 1:05d}"),
            "start_ms": start,
            "end_ms": end,
        })
    if not normalized:
        raise ValidationError(f"物理镜头索引没有有效区间：{path}")
    return normalized


def resolve_full_episodes(manifest: Any, project_dir: Path):
    """Resolve whole-episode intent against the actual downloaded source duration."""
    from .models import TimelineItem
    if not any(getattr(item, 'full_episode', False) or getattr(item, 'to_end', False) for request in manifest.requests for item in request.timeline):
        return manifest
    resolved = manifest.model_copy(deep=True)
    language = getattr(resolved, 'subtitle_language', 'en')
    durations = {}
    for request in resolved.requests:
        req_lang = getattr(request, 'subtitle_language', language)
        for index, item in enumerate(request.timeline):
            if not item.full_episode and not item.to_end:
                continue
            if item.episode not in durations:
                durations[item.episode] = duration_ms(resolve_source_video(project_dir, item.episode, language=req_lang))
            start = 0 if item.full_episode else item.start_ms
            if durations[item.episode] <= start:
                raise ValidationError(f'{item.episode} 实际时长未超过片段起点，不能剪到结尾')
            request.timeline[index] = TimelineItem(type='episode', episode=item.episode, start_ms=start, end_ms=durations[item.episode])
    return resolved


def validate_manifest_sources(manifest: Any, project_dir: Path) -> dict[str, Any]:
    from .dialogue_subtitles import clip_cues, read_srt_file, validate_cues_glyphs
    manifest = resolve_full_episodes(manifest, project_dir)
    language = getattr(manifest, 'subtitle_language', 'en')
    project_cfg = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    expected = str(project_cfg.get("project_id") or "").strip().strip("#")
    if expected != manifest.drama_id:
        raise ValidationError(f"表格剧ID {manifest.drama_id} 与 project.json {expected} 不一致")
    authorized = {str(item).upper() for item in project_cfg.get("authorized_episodes") or []}
    excluded = {str(item).upper() for item in project_cfg.get("excluded_episodes") or []}
    checked: dict[str, Any] = {}
    resolved = {}
    cues_cache: dict[tuple[str, str], list[Any]] = {}
    for request in manifest.requests:
        req_lang = getattr(request, 'subtitle_language', language)
        for item in request.timeline:
            if item.type != "episode":
                continue
            episode = str(item.episode).upper()
            if authorized and episode not in authorized:
                raise ValidationError(f"{request.request_id} 使用了未授权剧集：{episode}")
            if episode in excluded and episode not in request.notes.upper():
                raise ValidationError(f"{request.request_id} 使用排除剧集 {episode}，备注中没有明确授权")
            cue_key = (episode, req_lang)
            if cue_key not in resolved:
                resolved[cue_key] = resolve_episode_source(project_dir, episode, language=req_lang)
            source = resolved[cue_key].video
            if episode in checked:
                length = checked[episode]['duration_ms']
            else:
                payload = ffprobe(source)
                if not any(stream.get('codec_type') == 'video' for stream in payload.get('streams', [])):
                    raise ValidationError(f'{episode} 文件没有可读取的视频轨道，请补齐正确正片')
                length = round(float(payload.get('format', {}).get('duration') or 0) * 1000)
            if length <= 0 or int(item.start_ms or 0) >= length:
                raise ValidationError(f'{request.request_id} {episode} 片段起点超出实际素材时长')
            if int(item.end_ms or 0) > length + 50:
                raise ValidationError(f"{request.request_id} {episode} 时间超过素材时长：{item.end_ms}>{length}")
            if resolved[cue_key].subtitle is not None:
                if cue_key not in cues_cache:
                    srt_path = resolved[cue_key].subtitle
                    try:
                        cues_cache[cue_key] = read_srt_file(srt_path, episode=episode)
                    except ValueError as exc:
                        raise ValidationError(str(exc)) from exc
                clipped = clip_cues(cues_cache[cue_key], int(item.start_ms or 0), int(item.end_ms or length))
                try:
                    validate_cues_glyphs(clipped, req_lang, episode=episode)
                except (ValueError, RuntimeError) as exc:
                    raise ValidationError(str(exc)) from exc
            checked[episode] = {"source": str(source), "duration_ms": length}
    return checked
