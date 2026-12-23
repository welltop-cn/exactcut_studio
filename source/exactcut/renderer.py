from __future__ import annotations

import hashlib
import json
import fcntl
import os
import time
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .dialogue_subtitles import (
    build_unit_dialogue_concat,
    clip_cues,
    dialogue_style_identity,
    normalize_language,
    parse_srt_bytes,
    srt_locale_for_language,
)
from .errors import ValidationError
from .fonts import text_profile, font_for_text, font_path, font_sha256, has_cjk_or_kana, has_hangul, load_font
from . import media
from .media import ResolvedEpisodeSource, run_checked, duration_ms, ffprobe
from .source_cache import hold_shared_for, shared_for
from .hook_visual import resolve_hook_visual, render_personalized_hook_png
from .hook_emphasis import resolve_emphasis, manual_emphasis, plain_hook
from .runtime import environment, protect_path, source_root
from .hook_options import HookOptions, approved_emphasis, hook_duration
from .hook_presentation import presentation, sample_timeline_frames, approved_preview
from .util import file_sha256, json_sha256, read_json, write_json_atomic
from . import diagnostics as diag
from .segment_effects import cut_timeline, has_effects, effect_plan, video_frames, apply_effects


def _font(size: int, *, text: str = '', language: str = 'en') -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    lang = normalize_language(language)
    if lang != 'en' and text:
        return load_font(font_for_text(text, language=lang, default_profile=text_profile(lang), strict=True), size)
    return load_font(font_path('title_card'), size)


def _wrap_card_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or ['']:
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if ' ' in paragraph:
            current = ''
            for word in paragraph.split():
                trial = f'{current} {word}'.strip()
                if current and draw.textlength(trial, font=font) > max_width:
                    lines.append(current)
                    current = ''
                if draw.textlength(word, font=font) > max_width and (has_cjk_or_kana(word) or has_hangul(word)):
                    for ch in word:
                        if current and draw.textlength(current + ch, font=font) > max_width:
                            lines.append(current)
                            current = ch
                        else:
                            current += ch
                else:
                    current = f'{current} {word}'.strip() if current else word
            if current:
                lines.append(current)
        else:
            current = ''
            for ch in paragraph:
                if current and draw.textlength(current + ch, font=font) > max_width:
                    lines.append(current)
                    current = ch
                else:
                    current += ch
            if current:
                lines.append(current)
    return lines or [text]


def _draw_centered_text(image: Image.Image, text: str, *, y: int, font_size: int, max_chars: int = 28,
                        language: str = 'en') -> None:
    draw = ImageDraw.Draw(image)
    lang = normalize_language(language)
    font = _font(font_size, text=text, language=lang)
    stripped = text.strip()
    if lang == 'en':
        lines = textwrap.wrap(stripped, width=max_chars) or [text]
    else:
        lines = _wrap_card_text(draw, stripped, font, int(image.width * 0.84))
    boxes = [draw.textbbox((0, 0), line, font=font, stroke_width=2) for line in lines]
    heights = [box[3] - box[1] for box in boxes]
    total_height = sum(heights) + max(0, len(lines) - 1) * 18
    cursor = y - total_height // 2
    for line, box, height in zip(lines, boxes, heights):
        width = box[2] - box[0]
        draw.text(((image.width - width) // 2, cursor), line, font=font, fill="white", stroke_width=4, stroke_fill="black")
        cursor += height + 18


def title_card_image(text: str, width: int, height: int, *, language: str = 'en') -> Image.Image:
    image = Image.new("RGB", (width, height), "black")
    _draw_centered_text(image, text, y=height // 2, font_size=64, max_chars=26, language=language)
    return image


def _make_card_png(path: Path, text: str, width: int, height: int, *, language: str = 'en') -> None:
    title_card_image(text, width, height, language=language).save(path)


def _render_episode_unit(episode: str, start_ms: int, end_ms: int, output: Path, render: dict,
                         *, language: str, resolved_map: dict[str, ResolvedEpisodeSource],
                         subtitle_snapshots: dict[str, bytes], parsed_srts: dict[str, list]) -> None:
    resolved = resolved_map[episode]
    hold_shared_for(resolved.video)
    concat = None
    if resolved.variant == 'clean':
        if episode not in parsed_srts:
            try:
                parsed_srts[episode] = parse_srt_bytes(subtitle_snapshots[episode], episode=episode)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        cues = clip_cues(parsed_srts[episode], start_ms, end_ms)
        if cues:
            concat = build_unit_dialogue_concat(
                cues, end_ms - start_ms, language, int(render['width']), int(render['height']),
                output.parent / f'{output.stem}-dialogue', fps=render['fps'], episode=episode,
            )
    _encode_episode_unit(resolved.video, start_ms, end_ms, output, render, dialogue_concat=concat)


def _encode_episode_unit(source: Path, start_ms: int, end_ms: int, output: Path, render: dict[str, Any],
                         *, dialogue_concat: Path | None = None) -> None:
    duration = (end_ms - start_ms) / 1000
    if duration <= 0:
        raise ValidationError("渲染片段时长必须大于0")
    if dialogue_concat is not None:
        fps = render['fps']
        # Rescale both video and png_pipe (1/25s) concat overlay onto a common 1/90000 timebase
        # so every frame-quantized dialogue boundary aligns bit-exact at any fps (24/25/30/60/NTSC).
        graph = (
            f"[0:v]scale={render['width']}:{render['height']}:force_original_aspect_ratio=increase,"
            f"crop={render['width']}:{render['height']},setsar=1,fps={fps},"
            f"settb=1/90000,setpts=N*90000/({fps})[v0];"
            f"[1:v]settb=1/90000,setpts=PTS*25/({fps}),format=rgba[sub];"
            f"[v0][sub]overlay=0:0:format=auto:eof_action=pass:shortest=0,format=yuv420p[v]"
        )
        run_checked([
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start_ms / 1000:.3f}", "-accurate_seek", "-i", str(source),
            "-f", "concat", "-safe", "0", "-i", str(dialogue_concat),
            "-t", f"{duration:.3f}",
            "-filter_complex", graph,
            "-map", "[v]", "-map", "0:a:0?",
            "-r", str(fps),
            "-af", "aresample=async=1:first_pts=0",
            "-c:v", render["video_codec"], "-preset", render["preset"], "-crf", str(render["crf"]),
            "-pix_fmt", "yuv420p",
            "-c:a", render["audio_codec"], "-ar", str(render["audio_rate"]), "-ac", str(render["audio_channels"]),
            "-movflags", "+faststart", str(output),
        ])
        return
    vf = (
        f"scale={render['width']}:{render['height']}:force_original_aspect_ratio=increase,"
        f"crop={render['width']}:{render['height']},setsar=1,fps={render['fps']},format=yuv420p"
    )
    run_checked([
        "ffmpeg", "-y", "-v", "error", "-ss", f"{start_ms / 1000:.3f}", "-accurate_seek",
        "-i", str(source), "-t", f"{duration:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", vf, "-af", "aresample=async=1:first_pts=0", "-c:v", render["video_codec"],
        "-preset", render["preset"], "-crf", str(render["crf"]), "-pix_fmt", "yuv420p",
        "-c:a", render["audio_codec"], "-ar", str(render["audio_rate"]), "-ac", str(render["audio_channels"]),
        "-movflags", "+faststart", str(output),
    ])


def _render_card_unit(text: str, duration_ms: int, output: Path, render: dict[str, Any], work: Path,
                      *, language: str = 'en') -> None:
    png = work / f"{output.stem}.png"
    _make_card_png(png, text, int(render["width"]), int(render["height"]), language=language)
    _render_still_unit(png, duration_ms, output, render)


def _render_still_unit(png: Path, duration_ms: int, output: Path, render: dict[str, Any], *, sar: str | None = None) -> None:
    duration = duration_ms / 1000
    vf = (f'setsar={sar},' if sar else '') + 'format=yuv420p'
    run_checked([
        "ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", str(render["fps"]), "-i", str(png),
        "-f", "lavfi", "-i", f"anullsrc=r={render['audio_rate']}:cl=stereo", "-t", f"{duration:.3f}",
        "-map", "0:v:0", "-map", "1:a:0", "-vf", vf, "-c:v", render["video_codec"],
        "-preset", render["preset"], "-crf", str(render["crf"]), "-c:a", render["audio_codec"],
        "-ar", str(render["audio_rate"]), "-ac", str(render["audio_channels"]), str(output),
    ])


def _concat_units(inputs: list[Path], output: Path, render: dict[str, Any], expected_ms: int,
                  *, frame_lengths: list[int] | None = None) -> None:
    # Units have already been normalized and independently checked. Copy their
    # video packets; reconstruct audio at frame boundaries to avoid accumulating
    # AAC padding or container-duration rounding at each join.
    from fractions import Fraction
    videos = [next(s for s in ffprobe(item)['streams'] if s['codec_type'] == 'video') for item in inputs]
    fields = ('codec_name', 'profile', 'level', 'width', 'height', 'pix_fmt',
              'time_base', 'r_frame_rate', 'sample_aspect_ratio')
    signature = tuple(videos[0].get(key) for key in fields)
    if (videos[0].get('codec_name') != 'h264'
            or Fraction(videos[0]['r_frame_rate']) != Fraction(str(render['fps']))
            or any(int(video.get('has_b_frames', 0)) > 2 for video in videos)
            or any(tuple(video.get(key) for key in fields) != signature for video in videos)
            or any(not str(video.get('nb_frames', '')).isdigit() for video in videos)):
        return _concat_units_encoded(inputs, output, render, expected_ms,
                                     **({'frame_lengths': frame_lengths} if frame_lengths is not None else {}))
    lengths = [int(video['nb_frames']) / Fraction(video['r_frame_rate']) for video in videos]
    with tempfile.TemporaryDirectory(prefix='join-', dir=output.parent) as directory:
        listing = Path(directory) / 'video.ffconcat'
        lines = ['ffconcat version 1.0']
        for index, (item, length) in enumerate(zip(inputs, lengths)):
            video_only = Path(directory) / f'{index}.mp4'
            run_checked(['ffmpeg', '-y', '-v', 'error', '-i', str(item),
                         '-map', '0:v:0', '-c:v', 'copy', '-an', str(video_only)], light=True)
            item = video_only
            quoted = str(item.resolve()).replace("'", "'\\''")
            lines += [f"file '{quoted}'", f'duration {float(length):.9f}']
        listing.write_text('\n'.join(lines) + '\n')
        command = ['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', str(listing)]
        chains = []
        for index, (item, length) in enumerate(zip(inputs, lengths), 1):
            command += ['-i', str(item)]
            chains.append(f'[{index}:a]aresample={render["audio_rate"]},apad,'
                          f'atrim=duration={float(length):.9f},asetpts=PTS-STARTPTS[a{index}]')
        chains.append(''.join(f'[a{i}]' for i in range(1, len(inputs)+1)) +
                      f'concat=n={len(inputs)}:v=0:a=1[a]')
        command += ['-filter_complex', ';'.join(chains), '-map', '0:v:0', '-map', '[a]',
                    # Preserve presentation order while making decoding timestamps continuous
                    # across independent GOPs (including one-frame cuts).
                    '-c:v', 'copy', '-bsf:v', f'setts=pts=PTS:dts=(N-2)/({render["fps"]}*TB)', '-c:a', render['audio_codec'], '-ar', str(render['audio_rate']),
                    '-ac', str(render['audio_channels']), '-movflags', '+faststart', str(output)]
        run_checked(command, light=True)


def _concat_units_encoded(inputs: list[Path], output: Path, render: dict[str, Any], expected_ms: int,
                          *, frame_lengths: list[int] | None = None) -> None:
    command = ["ffmpeg", "-y", "-v", "error"]
    for item in inputs:
        command += ["-i", str(item)]
    if frame_lengths is not None:
        from fractions import Fraction
        if len(frame_lengths) != len(inputs) or any(n <= 0 for n in frame_lengths):
            raise ValidationError('编码拼接缺少片段帧边界')
        rate = Fraction(str(render['fps']))
        chains = []
        for index, count in enumerate(frame_lengths):
            seconds = float(Fraction(count, 1) / rate)
            chains.extend([
                f'[{index}:v]trim=end_frame={count},setpts=N/({render["fps"]}*TB)[v{index}]',
                f'[{index}:a]aresample={render["audio_rate"]},apad,atrim=duration={seconds:.9f},asetpts=PTS-STARTPTS[a{index}]'])
        chains.extend([
            ''.join(f'[v{i}]' for i in range(len(inputs))) + f'concat=n={len(inputs)}:v=1:a=0,setpts=N/({render["fps"]}*TB)[v]',
            ''.join(f'[a{i}]' for i in range(len(inputs))) + f'concat=n={len(inputs)}:v=0:a=1[a]'])
        command += ['-filter_complex', ';'.join(chains), '-map', '[v]', '-map', '[a]',
                    '-r', str(render['fps']), '-t', f'{float(Fraction(sum(frame_lengths), 1) / rate):.9f}',
                    '-c:v', render['video_codec'], '-preset', render['preset'], '-crf', str(render['crf']),
                    '-pix_fmt', 'yuv420p', '-c:a', render['audio_codec'], '-ar', str(render['audio_rate']),
                    '-ac', str(render['audio_channels']), '-movflags', '+faststart', str(output)]
        run_checked(command)
        return
    chains = []
    labels = []
    for index in range(len(inputs)):
        chains.append(f"[{index}:v]setpts=PTS-STARTPTS[v{index}]")
        chains.append(f"[{index}:a]aresample={render['audio_rate']},asetpts=PTS-STARTPTS[a{index}]")
        labels.append(f"[v{index}][a{index}]")
    chains.append(f"{''.join(labels)}concat=n={len(inputs)}:v=1:a=1[joined][a];[joined]fps={render['fps']},setpts=N/({render['fps']}*TB)[v]")
    command += [
        "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]",
        "-r", str(render["fps"]), "-t", f"{expected_ms / 1000:.3f}",
        "-c:v", render["video_codec"], "-preset", render["preset"], "-crf", str(render["crf"]),
        "-pix_fmt", "yuv420p", "-c:a", render["audio_codec"], "-ar", str(render["audio_rate"]),
        "-ac", str(render["audio_channels"]), "-movflags", "+faststart", str(output),
    ]
    run_checked(command)


def _burn_brand(input_video: Path, brand_png: Path, output: Path, render: dict[str, Any],
                 normalized_input: bool = False) -> None:
    total_s = duration_ms(input_video) / 1000
    cadence = "" if normalized_input else f"fps={render['fps']},"
    command = [
        "ffmpeg", "-y", "-v", "error", "-i", str(input_video),
        "-loop", "1", "-framerate", str(render["fps"]), "-t", f"{total_s:.3f}", "-i", str(brand_png),
        "-filter_complex",
        "[1:v]format=rgba[brand];"
        f"[0:v][brand]overlay=0:0:format=auto:eof_action=pass,{cadence}setpts=N/({render['fps']}*TB),format=yuv420p[v]",
        "-map", "[v]", "-map", "0:a:0?", "-r", str(render["fps"]), "-t", f"{total_s:.3f}",
        "-c:v", render["video_codec"], "-preset", render["preset"], "-crf", str(render["crf"]),
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(output),
    ]
    run_checked(command)


def _apply_hook(input_video: Path, hook_text: str, output: Path, render: dict[str, Any], work: Path,
                emphasis: dict[str, Any] | None = None, options: HookOptions | None = None,
                frames: list[bytes] | None = None, cache_dir: Path | None = None,
                preview_decision: dict | None = None, normalized_input: bool = False,
                segment_plan: dict | None = None, brand_png: Path | None = None,
                hook_floor: float = 0, language: str = 'en', has_dialogue_overlay: bool = False) -> dict[str, Any] | None:
    if not hook_text.strip():
        if segment_plan is not None:
            apply_effects(input_video, output, render, work, segment_plan, brand=brand_png, language=language)
        elif brand_png is not None:
            _burn_brand(input_video, brand_png, output, render, normalized_input)
        else:
            shutil.copy2(input_video, output)
        return None
    if preview_decision is not None:
        decision = dict(preview_decision)
        overlay = render_personalized_hook_png(hook_text,work,decision,
            video_w=int(render['width']),video_h=int(render['height']))
        decision['preview_approved'] = True
    elif options is not None:
        overlay, decision = presentation(hook_text, emphasis, options, frames or [], work,
                                         cache_dir or work/'placement', int(render['width']), int(render['height']),
                                         language=language, has_dialogue_overlay=has_dialogue_overlay)
    else:
        style = str(render.get("hook_style", "auto"))
        decision = resolve_hook_visual({"hook_text": hook_text}, input_video, work,
            forced_style=None if style == "auto" else style, emphasis=emphasis, language=language)
        overlay = render_personalized_hook_png(hook_text, work, decision,
            video_w=int(render["width"]), video_h=int(render["height"]))
    total_ms = duration_ms(input_video)
    total_s = total_ms / 1000
    end_s = (hook_duration(hook_text, options, total_ms) if options is not None
             else min(total_ms, int(render["hook_duration_ms"]))) / 1000
    fade_s = min(end_s, int(render.get("hook_fade_out_ms", 1000)) / 1000)
    if end_s <= 0 or fade_s < 0:
        raise ValidationError("Hook 时长必须大于零，淡出时长不能为负")
    if segment_plan is not None:
        apply_effects(input_video, output, render, work, segment_plan,
                      hook=overlay, hook_end=end_s, hook_fade=fade_s, brand=brand_png, language=language)
        return {**decision, 'duration_ms': round(end_s * 1000), 'fade_out_ms': round(fade_s * 1000)}
    overlay_filter = "[1:v]format=rgba"
    if fade_s:
        overlay_filter += f",fade=t=out:st={end_s - fade_s:.3f}:d={fade_s:.3f}:alpha=1"
    overlay_filter += "[ov];"
    # Normalized cuts already have the target frame cadence. Re-running fps after
    # overlay can consume its EOF at the final PTS and drop/repeat the last frame.
    cadence = "" if normalized_input else f"fps={render['fps']},"
    command = [
        "ffmpeg", "-y", "-v", "error", "-i", str(input_video),
        # Invisible PNG frames otherwise keep decoding and fading for the entire film.
        # The existing eof_action=pass retains all main-video frames after the Hook.
        "-loop", "1", "-framerate", str(render["fps"]), "-t", f"{end_s:.3f}", "-i", str(overlay),
    ]
    if brand_png is not None:
        command += ["-loop", "1", "-framerate", str(render["fps"]), "-t", f"{total_s:.3f}", "-i", str(brand_png)]
        graph = (overlay_filter + "[2:v]format=rgba[brand];"
                 "[0:v][brand]overlay=0:0:format=auto:eof_action=pass[branded];"
                 f"[branded][ov]overlay=0:0:format=auto:eof_action=pass:enable='lt(t,{end_s:.3f})',{cadence}setpts=N/({render['fps']}*TB),format=yuv420p[v]")
    else:
        graph = overlay_filter + f"[0:v][ov]overlay=0:0:format=auto:eof_action=pass:enable='lt(t,{end_s:.3f})',{cadence}setpts=N/({render['fps']}*TB),format=yuv420p[v]"
    command += [
        "-filter_complex", graph,
        "-map", "[v]", "-map", "0:a:0?", "-r", str(render["fps"]), "-t", f"{total_s:.3f}",
        "-c:v", render["video_codec"], "-preset", render["preset"],
        "-crf", str(render["crf"]), "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(output),
    ]
    from .hook_splice import try_hook_splice
    # A full-length logo cannot be copied through the untouched tail of a Hook splice.
    if brand_png is not None or not normalized_input or not try_hook_splice(input_video, output, render, end_s, command):
        run_checked(command)
    return {**decision, "duration_ms": round(end_s * 1000), "fade_out_ms": round(fade_s * 1000)}


def _assert_clean_source_path(source: Path, episode: str, language: str, *, drama_id: str | None = None) -> None:
    resolved = source.resolve()
    root_resolved = source_root().resolve()
    if source.is_symlink():
        raise ValidationError(f'{episode} 在 {language} 模式下禁止使用符号链接作为无字幕纯净原片：{source.name}')
    if drama_id:
        expected_dir = root_resolved / drama_id / 'clean'
        if resolved.parent != expected_dir:
            raise ValidationError(f'{episode} 在 {language} 模式下必须使用共享无字幕纯净原片（当前路径异常：{source}）')
    else:
        if resolved.parent.name != 'clean' or not resolved.is_relative_to(root_resolved):
            raise ValidationError(f'{episode} 在 {language} 模式下必须使用共享无字幕纯净原片（当前路径异常：{source}）')


def _assert_subtitle_source_path(subtitle: Path, episode: str, language: str, *, drama_id: str | None = None) -> None:
    resolved = subtitle.resolve()
    root_resolved = source_root().resolve()
    locale = srt_locale_for_language(language)
    if subtitle.is_symlink() or not locale:
        raise ValidationError(f'{episode} 在 {language} 模式下字幕路径无效：{subtitle.name}')
    if drama_id:
        expected_dir = root_resolved / drama_id / 'subtitles' / locale
        if resolved.parent != expected_dir:
            raise ValidationError(f'{episode} 在 {language} 模式下必须使用共享字幕缓存（当前路径异常：{subtitle}）')
    else:
        if resolved.parent.name != locale or not resolved.is_relative_to(root_resolved):
            raise ValidationError(f'{episode} 在 {language} 模式下必须使用共享字幕缓存（当前路径异常：{subtitle}）')


def resolve_render_sources(project_dir: Path, timeline: list[dict], language: str, *, allow_missing=False):
    drama_id = project_dir.name if project_dir.name.isdigit() else None
    resolved_map: dict[str, ResolvedEpisodeSource] = {}
    subtitle_snapshots: dict[str, bytes] = {}
    for episode in dict.fromkeys(item['episode'] for item in timeline if item['type'] == 'episode'):
        try:
            resolved = media.resolve_episode_source(project_dir, episode, language=language)
        except media.MissingSourceError:
            if allow_missing:
                continue
            raise
        resolved_map[episode] = resolved
        if resolved.subtitle is not None:
            _assert_clean_source_path(resolved.video, episode, language, drama_id=drama_id)
            _assert_subtitle_source_path(resolved.subtitle, episode, language, drama_id=drama_id)
            with shared_for(resolved.subtitle):
                protect_path(resolved.subtitle)
                subtitle_snapshots[episode] = resolved.subtitle.read_bytes()
    return resolved_map, subtitle_snapshots


def source_fingerprints(
    project_dir: Path,
    timeline: list[dict],
    source_cache=None,
    *,
    language: str = 'en',
    resolved_map: dict[str, ResolvedEpisodeSource] | None = None,
    subtitle_snapshots: dict[str, bytes] | None = None,
) -> list[dict]:
    if resolved_map is None:
        resolved_map, snapshots = resolve_render_sources(project_dir, timeline, language)
        if subtitle_snapshots is not None:
            subtitle_snapshots.update(snapshots)
        subtitle_snapshots = snapshots
    sources = []
    for episode, resolved in resolved_map.items():
        source = resolved.video
        with shared_for(source):
            protect_path(source)
            stat = source.stat()
            identity = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            cached = (source_cache or {}).get(str(source))
            digest = cached['sha256'] if cached and cached['identity'] == identity else file_sha256(source)
        if source_cache is not None:
            source_cache[str(source)] = {'identity':identity,'sha256':digest}
        entry = {'episode': episode, 'sha256': digest}
        if resolved.subtitle is not None:
            entry['subtitle_sha256'] = hashlib.sha256(subtitle_snapshots[episode]).hexdigest()
        sources.append(entry)
    return sources


@diag.traced('render')
def render_request(project_dir: Path, request: Any, safe_timeline: list[dict[str, Any]], output: Path,
                   config: dict[str, Any], *, source_cache=None, progress=None, render_sources=None) -> dict[str, Any]:
    def step(name, **details):
        diag.event('render.step', request_id=getattr(request, 'request_id', None), drama_id=project_dir.name, stage=name, **details)
        if progress:
            progress(name, **details)
    step('storage_check')
    render = config["render"]
    language = normalize_language(getattr(request, 'subtitle_language', 'en'))
    diag.event('render.plan', request_id=getattr(request, 'request_id', None), drama_id=project_dir.name,
               hook_characters=len(request.hook_text), config_sha256=json_sha256(config),
               segments=len(safe_timeline), fps=render['fps'], width=render['width'], height=render['height'],
               subtitle_language=language)
    for index, item in enumerate(safe_timeline):
        diag.event('render.segment_plan', request_id=getattr(request, 'request_id', None), segment=index+1,
                   **{k: item.get(k) for k in ('type', 'episode', 'start_ms', 'end_ms', 'duration_ms')})
    protect_path(project_dir)
    protect_path(output)
    from .storage import prepare_render
    prepare_render(project_dir,output,safe_timeline,render)
    output.parent.mkdir(parents=True, exist_ok=True)
    timings = {}
    started = time.monotonic()
    emphasis = None
    options = getattr(request, 'hook_options', None)
    step('source_check')
    if render_sources is None:
        render_sources = resolve_render_sources(project_dir, safe_timeline, language)
    resolved_map, subtitle_snapshots = render_sources
    sources = source_fingerprints(
        project_dir, safe_timeline, source_cache, language=language,
        resolved_map=resolved_map, subtitle_snapshots=subtitle_snapshots,
    )
    preview_decision = approved_preview(project_dir,request,safe_timeline,sources) if options is not None else None
    if request.hook_text.strip() and render.get('hook_emphasis') == 'ai_semantic_v1':
        step('ai_emphasis')
        if preview_decision is not None:
            emphasis = preview_decision['emphasis']
        elif options is not None:
            emphasis = approved_emphasis(request.hook_text, options, project_dir/'cache/hook-emphasis')
        elif environment() == 'production':
            emphasis = resolve_emphasis(request.hook_text, project_dir/'cache/hook-emphasis')
        else:
            emphasis = manual_emphasis(request.hook_text) or {
                'source':'isolated_disabled','text':plain_hook(request.hook_text),'highlights':[],
                'reason':'隔离环境未调用 AI；正式环境需要语义分析结果','style':'default','version':1}
    timings['ai_emphasis'] = round(time.monotonic()-started, 3)
    # Hook-only edits and renaming reuse the checked cut; source bytes and encoder settings are part of the key.
    base_render = {k:v for k,v in render.items() if not k.startswith('hook_')}
    decorated = has_effects(safe_timeline)
    identity: dict[str, Any] = {'version':3,'timeline':cut_timeline(safe_timeline),'sources':sources,
                                'render':base_render}
    if language != 'en' or subtitle_snapshots:
        identity['dialogue_layer'] = dialogue_style_identity(language)
    if language != 'en':
        identity['subtitle_language'] = language
        card_fonts = sorted({
            font_sha256(font_for_text(str(item['text']), language=language, default_profile=text_profile(language), strict=True))
            for item in safe_timeline if item['type'] == 'title_card'
        })
        if card_fonts:
            identity['title_card_fonts'] = card_fonts
    key = json_sha256(identity)
    cache = project_dir/'cache/render-base'
    cache.mkdir(parents=True, exist_ok=True)
    base = cache/f'{key}.mp4'
    meta_path = cache/f'{key}.json'
    with tempfile.TemporaryDirectory(prefix=f"exactcut-{request.request_id}-") as temporary:
        work = Path(temporary)
        started = time.monotonic()
        with (cache/f'{key}.lock').open('a') as lock:
            step('base_cache_check')
            lock_started = time.monotonic()
            fcntl.flock(lock, fcntl.LOCK_EX)
            diag.event('render.cache_lock_acquired', cache_key=key, wait_ms=round((time.monotonic()-lock_started)*1000))
            reused = False
            if base.exists() and meta_path.exists():
                try:
                    meta = read_json(meta_path)
                    reused = meta['identity'] == identity and meta['sha256'] == file_sha256(base)
                    reused = reused and abs(duration_ms(base)-meta['expected_duration_ms']) <= int(render['duration_tolerance_ms'])
                    if decorated:
                        lengths = meta.get('segment_frames', [])
                        reused = reused and len(lengths) == len(safe_timeline) and all(type(n) is int and n > 0 for n in lengths)
                        if reused:
                            reused = video_frames(base, render['fps']) == sum(lengths)
                except (ValueError, KeyError, OSError, RuntimeError):
                    reused = False
            if not reused:
                units, boundaries_ms, unit_checks, segment_frames = [], [], [], []
                parsed_srts: dict[str, list] = {}
                expected_ms = 0
                for index, item in enumerate(safe_timeline):
                    step('base_cut', segment=index+1, total=len(safe_timeline), completed=index)
                    unit = work/f'unit-{index:04d}.mp4'
                    if item['type'] == 'episode':
                        start_ms, end_ms = int(item['start_ms']), int(item['end_ms'])
                        duration = end_ms - start_ms
                        _render_episode_unit(item['episode'], start_ms, end_ms, unit, render, language=language,
                                             resolved_map=resolved_map, subtitle_snapshots=subtitle_snapshots,
                                             parsed_srts=parsed_srts)
                    else:
                        duration = int(item['duration_ms'])
                        if language == 'en':
                            _render_card_unit(str(item['text']),duration,unit,render,work)
                        else:
                            _render_card_unit(str(item['text']),duration,unit,render,work,language=language)
                    actual = duration_ms(unit)
                    tolerance = max(50,round(2000/float(render['fps'])))
                    diag.event('render.segment_qc', request_id=getattr(request, 'request_id', None), segment=index+1,
                               expected_ms=duration, actual_ms=actual, tolerance_ms=tolerance,
                               passed=abs(actual-duration)<=tolerance)
                    if abs(actual-duration)>tolerance:
                        raise ValidationError(f'片段 {index+1} 时长不符：预期 {duration}ms，实际 {actual}ms；未进入拼接')
                    unit_checks.append({'segment':index+1,'expected_ms':duration,'actual_ms':actual})
                    if decorated:
                        segment_frames.append(video_frames(unit, render['fps']))
                    expected_ms += duration
                    if index+1 < len(safe_timeline):
                        boundaries_ms.append(expected_ms)
                    units.append(unit)
                    step('base_cut', segment=index+1, total=len(safe_timeline), completed=index+1)
                joined = work/'joined.mp4'
                step('concat', completed=len(units), total=len(units))
                _concat_units(units,joined,render,expected_ms,
                              **({'frame_lengths': segment_frames} if decorated else {}))
                if decorated and video_frames(joined, render['fps']) != sum(segment_frames):
                    raise ValidationError('拼接后片段帧边界不一致，未应用字幕或闪白')
                if abs(duration_ms(joined)-expected_ms)>int(render['duration_tolerance_ms']):
                    raise ValidationError('拼接后的计划与实际时长不一致，未缓存')
                # Atomic publication on the cache filesystem; never link a writable original/output.
                temporary_base = cache/f'.{key}-{os.getpid()}.mp4'
                try:
                    shutil.copy2(joined,temporary_base)
                    os.replace(temporary_base,base)
                finally:
                    temporary_base.unlink(missing_ok=True)
                meta = {'identity':identity,'sha256':file_sha256(base),'expected_duration_ms':expected_ms,
                        'edit_boundaries_ms':boundaries_ms,'unit_checks':unit_checks}
                if decorated:
                    meta['segment_frames'] = segment_frames
                write_json_atomic(meta_path,meta)
            timings['base_cut'] = round(time.monotonic()-started,3)
            diag.event('render.cache_result', cache_key=key, reused=reused, expected_ms=meta['expected_duration_ms'])
            os.utime(base,None)  # LRU usage, updated while its lifetime lock is held.
            # Pin validated bytes in this request's work before cleanup can evict the cache.
            # Reuse the joined path so a fresh cut needs no additional temporary-video peak.
            request_base = work/'joined.mp4'
            shutil.copy2(base,request_base)
        segment_plan = effect_plan(safe_timeline, meta['segment_frames'], render['fps']) if decorated else None
        frames = []
        coverage=None
        if options is not None and request.hook_text.strip() and preview_decision is None:
            step('frame_sampling')
            started = time.monotonic()
            visible=hook_duration(request.hook_text,options,meta['expected_duration_ms'])
            frames,coverage=sample_timeline_frames(project_dir,safe_timeline,work,visible,
                                                   width=render['width'],height=render['height'],language=language,
                                                   resolved_map=resolved_map, subtitle_snapshots=subtitle_snapshots)
            timings['frame_sampling'] = round(time.monotonic()-started,3)
        started = time.monotonic()
        step('hook_overlay', base_cache_reused=reused)
        ending = getattr(request, 'ending', None)
        has_ending = ending is not None and ending.mode != 'none'
        hook_output = work/'hooked.mp4' if has_ending else output
        from .brand_overlay import render as render_brand, active as brand_active
        brand_png, hook_floor = (None, 0)
        if brand_active(getattr(request, 'brand_overlay', None)):
            brand_png, hook_floor = render_brand(request.brand_overlay, int(render['width']), int(render['height']),
                                                 work/'brand.png', language=language)
        hook_visual = _apply_hook(request_base,request.hook_text,hook_output,render,work,emphasis=emphasis,
                                 options=options,frames=frames,cache_dir=project_dir/'cache/hook-placement',
                                 preview_decision=preview_decision, normalized_input=True,
                                 brand_png=brand_png, hook_floor=hook_floor, language=language,
                                 has_dialogue_overlay=bool(subtitle_snapshots),
                                 **({'segment_plan': segment_plan} if segment_plan else {}))
        timings['hook_overlay'] = round(time.monotonic()-started,3)
        if hook_visual and coverage:hook_visual['sampling']=coverage
        expected_ms = meta['expected_duration_ms']
        boundaries = list(meta['edit_boundaries_ms'])
        checks = list(meta['unit_checks'])
        ending_visual = None
        if has_ending:
            from .ending import still_image
            started = time.monotonic()
            step('ending_overlay')
            png = still_image(project_dir, request_base, ending, render, work, language=language)
            unit = work/'ending.mp4'
            from fractions import Fraction
            video = next(s for s in ffprobe(hook_output)['streams'] if s['codec_type'] == 'video')
            sar = video.get('sample_aspect_ratio')
            sar = str(Fraction(sar.replace(':', '/'))) if sar and sar != 'N/A' else None
            _render_still_unit(png, ending.duration_ms, unit, render, sar=sar)
            actual_ms = duration_ms(unit)
            if abs(actual_ms-ending.duration_ms) > max(50, round(2000/float(render['fps']))):
                raise ValidationError('结尾时长不符，未进入拼接')
            boundaries.append(expected_ms)
            expected_ms += ending.duration_ms
            checks.append({'segment': len(safe_timeline)+1, 'type': 'ending',
                           'expected_ms': ending.duration_ms, 'actual_ms': actual_ms})
            _concat_units([hook_output, unit], output, render, expected_ms)
            if abs(duration_ms(output)-expected_ms) > int(render['duration_tolerance_ms']):
                raise ValidationError('追加结尾后的计划与实际时长不一致')
            ending_visual = {**ending.model_dump(mode='json'), 'start_ms': meta['expected_duration_ms'],
                             'image_sha256': file_sha256(png)}
            timings['ending_overlay'] = round(time.monotonic()-started, 3)
    from .storage import cleanup, data_root
    if project_dir.is_relative_to(data_root()):cleanup(data_root())
    return {'expected_duration_ms':expected_ms,'edit_boundaries_ms':boundaries,
            'unit_checks':checks,'timeline':safe_timeline,'hook_visual':hook_visual,'ending_visual':ending_visual,
            'base_cache_reused':reused,'base_cache_key':key,'stage_seconds':timings,
            **({'segment_effects': segment_plan} if segment_plan else {}),
            **({'subtitle_language': language} if language != 'en' else {})}
