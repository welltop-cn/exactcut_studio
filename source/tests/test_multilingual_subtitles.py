"""Tests for Japanese (ja) and Korean (ko) subtitle & localization support."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from exactcut import (
    brand_overlay,
    dialogue_subtitles,
    ending,
    errors,
    fonts,
    hook_emphasis,
    hook_presentation,
    hook_visual,
    intake,
    material_versions,
    media,
    orchestrator,
    originals,
    renderer,
    segment_effects,
    source_cache,
    source_prefetch,
    stage_results,
    workflow,
)
from exactcut.brand_overlay import BrandOverlay
from exactcut.models import BatchManifest, CutRequest, TimelineItem
from exactcut.util import load_config, write_json_atomic


def _make_clean_mp4(dest: Path, duration: float = 3.0, size: str = "1080x1920") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=0x16202a:s={size}:d={duration}:r=30",
        "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100:d={duration}",
        "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        str(dest),
    ]
    subprocess.run(cmd, check=True)
    return dest


def _extract_frame(video: Path, at_seconds: float, dest: Path) -> Image.Image:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{at_seconds:.3f}", "-i", str(video),
        "-frames:v", "1", str(dest),
    ]
    subprocess.run(cmd, check=True)
    return Image.open(dest).convert("RGB")


def _bright_pixels_in_band(img: Image.Image, y0: int, y1: int, threshold: int = 200) -> int:
    crop = img.crop((0, y0, img.width, y1))
    pixels = crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata()
    return sum(1 for r, g, b in pixels if r >= threshold and g >= threshold and b >= threshold)


def _sample_request(language: str = "en", **overrides) -> CutRequest:
    data = dict(
        request_id="R001",
        seq=1,
        title_cn="测试",
        output_filename="101570-20261127-Alice-agent-typezxraw-1.mp4",
        hook_text="",
        timeline=[TimelineItem(type="episode", episode="EP1", start_ms=0, end_ms=2000)],
        subtitle_language=language,
    )
    data.update(overrides)
    return CutRequest(**data)


# ---------------------------------------------------------------------------
# 1. Model serialization & English backward compatibility
# ---------------------------------------------------------------------------

def test_model_omits_default_en_subtitle_language():
    req_default = _sample_request()
    req_explicit_en = _sample_request(language="en")
    dumped_default = req_default.model_dump(mode="json")
    dumped_en = req_explicit_en.model_dump(mode="json")
    assert "subtitle_language" not in dumped_default
    assert dumped_default == dumped_en

    manifest_en = BatchManifest(
        source_workbook="test.xlsx",
        drama_id="101570",
        drama_title="Test",
        business_date="20261127",
        author="Alice",
        requests=[req_default],
        subtitle_language="en",
    )
    assert "subtitle_language" not in manifest_en.model_dump(mode="json")

    req_ja = _sample_request(language="ja")
    assert req_ja.model_dump(mode="json")["subtitle_language"] == "ja"
    req_ko = _sample_request(language="ko")
    assert req_ko.model_dump(mode="json")["subtitle_language"] == "ko"

    with pytest.raises(ValidationError):
        _sample_request(language="nl")


def test_material_versions_semantic_hash_stable_for_en():
    row = {"request_id": "R1", "seq": "1", "hook_text": "Hello", "timeline_text": "EP1 00:00-00:05"}
    draft_legacy = {"drama_id": "101570", "author": "Alice", "rows": [row]}
    draft_en = {"drama_id": "101570", "author": "Alice", "subtitle_language": "en", "rows": [row]}
    draft_ja = {"drama_id": "101570", "author": "Alice", "subtitle_language": "ja", "rows": [row]}
    assert material_versions._semantic(draft_legacy, row) == material_versions._semantic(draft_en, row)
    assert material_versions._semantic(draft_legacy, row) != material_versions._semantic(draft_ja, row)


# ---------------------------------------------------------------------------
# 2. Bundled fonts & strict glyph coverage
# ---------------------------------------------------------------------------

def test_bundled_jp_kr_fonts_and_strict_glyph_check():
    jp_path = fonts.font_path("jp")
    kr_path = fonts.font_path("kr")
    assert Path(jp_path).name == "NotoSansJP-Bold.otf" and Path(jp_path).is_file()
    assert Path(kr_path).name == "NotoSansKR-Bold.otf" and Path(kr_path).is_file()
    assert len(fonts.font_sha256(jp_path)) == 64
    assert len(fonts.font_sha256(kr_path)) == 64

    # Routing by language & script
    assert fonts.font_for_text("彼女の秘密が暴かれる", default_profile="default", language="ja", strict=True) == jp_path
    assert fonts.font_for_text("그녀의 비밀이 드러났다", default_profile="default", language="ko", strict=True) == kr_path
    assert fonts.font_for_text("命运反转", default_profile="default", language="en", strict=True) == fonts.font_path("title_card")
    assert fonts.font_for_text("She Never Left", default_profile="default", language="en", strict=True) == fonts.font_path("default")
    # Shared kanji under ja vs ko picks distinct bundled fonts
    assert fonts.font_for_text("運命", default_profile="title_card", language="ja", strict=True) == jp_path
    assert fonts.font_for_text("運命", default_profile="title_card", language="ko", strict=True) == kr_path

    # Strict check rejects private-use missing glyph
    with pytest.raises(RuntimeError, match="字形"):
        fonts.font_for_text("テスト\ue000", default_profile="jp", language="ja", strict=True)


# ---------------------------------------------------------------------------
# 3. SRT parser, cue rebasing, kinsoku wrapping & PIL rendering
# ---------------------------------------------------------------------------

def test_srt_parse_and_edge_cases():
    raw = (
        "\ufeff1\r\n"
        "00:00:00,500 --> 00:00:02,000\r\n"
        "{\\an8}<i>彼は本当に社長だった！</i>\r\n"
        "\r\n"
        "2\r\n"
        "00:00:01,800 --> 00:00:03,200\r\n"
        "信じられない…\r\n"
    )
    cues = dialogue_subtitles.parse_srt(raw, episode="EP1")
    assert len(cues) == 2
    assert cues[0].text == "彼は本当に社長だった！"
    assert (cues[0].start_ms, cues[0].end_ms) == (500, 2000)
    assert (cues[1].start_ms, cues[1].end_ms) == (1800, 3200)

    # Sweep-line merge in clip_cues produces strictly non-overlapping intervals
    merged = dialogue_subtitles.clip_cues(cues, 0, 4000)
    assert all(a.end_ms <= b.start_ms for a, b in zip(merged, merged[1:]))
    assert merged[0] == dialogue_subtitles.Cue(500, 1800, "彼は本当に社長だった！")
    assert merged[1].start_ms == 1800 and merged[1].end_ms == 2000
    assert "彼は本当に社長だった！" in merged[1].text and "信じられない…" in merged[1].text
    assert merged[2] == dialogue_subtitles.Cue(2000, 3200, "信じられない…")

    with pytest.raises(ValueError):
        dialogue_subtitles.parse_srt("not an srt file at all", episode="EP1")


def test_clip_cues_preserves_short_intact_and_drops_tiny_cut_fragments():
    cues = [
        # Originally short 100ms cue fully inside [1000, 3000) -> MUST keep!
        dialogue_subtitles.Cue(1100, 1200, "あっ！"),
        # Long cue whose tail barely pokes 80ms into [1000, 3000) -> cut remnant < 150ms -> drop!
        dialogue_subtitles.Cue(0, 1080, "前のセリフ"),
        # Normal cue crossing end boundary with 500ms remaining -> keep clipped to [1500, 2000)
        dialogue_subtitles.Cue(2500, 4000, "次の展開は？"),
    ]
    clipped = dialogue_subtitles.clip_cues(cues, 1000, 3000)
    assert [(c.start_ms, c.end_ms, c.text) for c in clipped] == [
        (100, 200, "あっ！"),
        (1500, 2000, "次の展開は？"),
    ]


def test_jp_kinsoku_wrap_and_pil_render(tmp_path):
    text = "まさか彼が本当の御曹司だったなんて、誰も想像できなかった。"
    png = tmp_path / "jp_sub.png"
    rendered = dialogue_subtitles.render_dialogue_overlay_png(text, "ja", 1080, 1920, png)
    assert rendered == png and png.is_file()
    img = Image.open(png)
    assert img.size == (1080, 1920)
    # Subtitle sits in calibrated bottom band above LOGO (y roughly 1350..1680)
    rgb = img.convert("RGB")
    assert _bright_pixels_in_band(rgb, 1300, 1700) > 500
    # Nothing drawn inside bottom LOGO zone (bottom 174px => y > 1746)
    assert _bright_pixels_in_band(rgb, 1750, 1920) == 0

    # Verify kinsoku line break does not start line 2 with forbidden punctuation
    font_file = dialogue_subtitles.dialogue_font_path("ja")
    font = fonts.load_font(font_file, 56)
    from PIL import ImageDraw
    draw = ImageDraw.Draw(Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)))
    lines = dialogue_subtitles.wrap_dialogue_text(text, draw, font, max_width=700, language="ja")
    assert 1 <= len(lines) <= 3
    for ln in lines[1:]:
        assert ln[0] not in dialogue_subtitles._KINSOKU_NO_START

    # Korean overlay
    ko_png = tmp_path / "ko_sub.png"
    dialogue_subtitles.render_dialogue_overlay_png("그가 진짜 대표였다니 믿을 수 없어!", "ko", 1080, 1920, ko_png)
    assert _bright_pixels_in_band(Image.open(ko_png).convert("RGB"), 1300, 1700) > 500


def test_ffconcat_quotes_and_covers_unit(tmp_path):
    work = tmp_path / "O'Brien's dir"
    cues = [dialogue_subtitles.Cue(500, 1500, "これはテスト字幕です")]
    concat = dialogue_subtitles.build_unit_dialogue_concat(cues, 2000, "ja", 1080, 1920, work)
    assert concat is not None and concat.is_file()
    content = concat.read_text(encoding="utf-8")
    assert "ffconcat version 1.0" in content
    assert "'\\''" in content  # standard single-quote escaping


# ---------------------------------------------------------------------------
# 4. Fail-closed clean source & SRT isolation + OSS language probe
# ---------------------------------------------------------------------------

def test_clean_source_never_falls_back_to_embedded_english(tmp_path, monkeypatch):
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))

    # Put embedded English video in BOTH shared sources and legacy project dir
    embedded_shared = tmp_path / "sources" / "101570" / "EP1.mp4"
    embedded_legacy = tmp_path / "projects" / "101570" / "source" / "videos" / "EP1.mp4"
    embedded_shared.parent.mkdir(parents=True, exist_ok=True)
    embedded_legacy.parent.mkdir(parents=True, exist_ok=True)
    embedded_shared.write_bytes(b"fake-embedded")
    embedded_legacy.write_bytes(b"fake-legacy")

    project = tmp_path / "projects" / "101570"
    # English resolves embedded shared video
    assert media.resolve_source_video(project, "EP1", language="en") == embedded_shared
    # Japanese and Korean MUST fail closed (never fall back to embedded!)
    with pytest.raises(errors.ValidationError, match="无字幕"):
        media.resolve_source_video(project, "EP1", language="ja")
    with pytest.raises(errors.ValidationError, match="无字幕"):
        media.resolve_source_video(project, "EP1", language="ko")

    # Renderer safety guard rejects non-clean path for ja/ko
    with pytest.raises(errors.ValidationError, match="纯净原片"):
        renderer._assert_clean_source_path(embedded_shared, "EP1", "ja")

    # Once clean video exists, ja/ko resolve it cleanly
    clean_video = tmp_path / "sources" / "101570" / "clean" / "EP1.mp4"
    clean_video.parent.mkdir(parents=True, exist_ok=True)
    clean_video.write_bytes(b"fake-clean")
    assert media.resolve_source_video(project, "EP1", language="ja") == clean_video
    renderer._assert_clean_source_path(clean_video, "EP1", "ja")

    # Subtitle missing fails closed
    with pytest.raises(errors.ValidationError, match="字幕"):
        media.resolve_episode_subtitle(project, "EP1", language="ja")
    srt = tmp_path / "sources" / "101570" / "subtitles" / "ja-JP" / "EP1.srt"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nテスト\n", encoding="utf-8")
    assert media.resolve_episode_subtitle(project, "EP1", language="ja") == srt


@pytest.mark.integration
def test_source_prefetch_and_stage_results_language_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setattr(workflow, "ROOT", tmp_path)
    monkeypatch.setattr(workflow, "BATCHES", tmp_path / ".web-state" / "batches")

    # Create clean EP1 + meta, WITHOUT ja-JP SRT yet
    clean_dir = tmp_path / "sources" / "101570" / "clean"
    clean_dir.mkdir(parents=True, exist_ok=True)
    clean_mp4 = _make_clean_mp4(clean_dir / "EP1.mp4", duration=1.0)
    write_json_atomic(clean_dir / "EP1.json", {"complete": True, "bytes": clean_mp4.stat().st_size})

    # Without ja-JP SRT, ja is NOT cached/ready!
    assert source_prefetch.cached("101570", "EP1", language="ja") is False
    assert source_prefetch.cached("101570", "EP1", language="en") is False

    # Add ja-JP SRT + meta -> ja becomes ready, ko STILL NOT ready!
    ja_dir = tmp_path / "sources" / "101570" / "subtitles" / "ja-JP"
    ja_dir.mkdir(parents=True, exist_ok=True)
    ja_srt = ja_dir / "EP1.srt"
    ja_srt.write_text("1\n00:00:00,100 --> 00:00:00,900\nこんにちは\n", encoding="utf-8")
    write_json_atomic(ja_dir / "EP1.json", {"complete": True, "bytes": ja_srt.stat().st_size})

    assert source_prefetch.cached("101570", "EP1", language="ja") is True
    assert source_prefetch.cached("101570", "EP1", language="ko") is False

    # stage_results.source_paths and stage_results.fingerprint keys match for ja
    batch_id = "a" * 32
    batches = tmp_path / ".web-state" / "batches"
    batch_dir = batches / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    manifest_ja = BatchManifest(
        source_workbook="test.xlsx",
        drama_id="101570",
        drama_title="Test",
        business_date="20261127",
        author="Alice",
        requests=[_sample_request(language="ja")],
        subtitle_language="ja",
    )
    write_json_atomic(batch_dir / "confirmed.json", manifest_ja.model_dump(mode="json"))
    job = {"id": "j1", "batch_id": batch_id, "phase": "render", "request_id": "R001"}
    paths = stage_results.source_paths(job, batches, tmp_path)
    assert set(paths.keys()) == {"clean:EP1", "srt:ja-JP:EP1"}
    assert paths["clean:EP1"] == clean_mp4
    assert paths["srt:ja-JP:EP1"] == ja_srt

    # Fingerprint changes if SRT changes
    fp1 = stage_results.fingerprint(job, batches, tmp_path)
    ja_srt.write_text("1\n00:00:00,100 --> 00:00:00,900\nこんばんは\n", encoding="utf-8")
    fp2 = stage_results.fingerprint(job, batches, tmp_path)
    assert fp1 != fp2

    # source_cache.source_bytes counts clean + srt
    assert source_cache.source_bytes(tmp_path / "sources") == clean_mp4.stat().st_size + ja_srt.stat().st_size


def test_originals_subtitle_languages_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    originals.clear_subtitle_language_cache()

    class FakeStore:
        def __init__(self, mapping):
            self.mapping = mapping

        def keys(self, role, prefix):
            assert role == "source"
            calls.append(prefix)
            return self.mapping.get(prefix, [])

    prefix = f"{originals.SOURCE_ROOT}/101570"
    calls = []
    store = FakeStore({
        f"{prefix}/video/": [(f"{prefix}/video/EP1.mp4", 1024), (f"{prefix}/video/EP2.mp4", 2048)],
        f"{prefix}/subtitle/": [(f"{prefix}/subtitle/{locale}/EP1.srt", 120)
                                 for locale in ("ja-JP", "de-DE", "es-ES", "fr-FR", "it-IT", "pt-PT")],
    })
    res = originals.subtitle_languages("101570", store=store)
    by_code = {item["code"]: item for item in res["languages"]}
    assert calls == [f"{prefix}/video/", f"{prefix}/subtitle/"]
    assert all(by_code[lang]["available"] for lang in ("de", "es", "fr", "it", "pt"))
    assert by_code["en"]["available"] is True
    assert by_code["ja"]["available"] is True
    assert by_code["ja"]["subtitle_count"] == 1
    assert by_code["ko"]["available"] is False

    # No clean video -> neither ja nor ko available even if SRT exists
    store_no_clean = FakeStore({
        f"{prefix}/video/": [],
        f"{prefix}/subtitle/": [(f"{prefix}/subtitle/ja-JP/EP1.srt", 120), (f"{prefix}/subtitle/ko-KR/EP1.srt", 120)],
    })
    res2 = originals.subtitle_languages("101570", store=store_no_clean)
    by_code2 = {item["code"]: item for item in res2["languages"]}
    assert by_code2["en"]["available"] is True
    assert by_code2["ja"]["available"] is False
    assert by_code2["ko"]["available"] is False
    assert "无字幕原片" in by_code2["ja"]["reason"]


# ---------------------------------------------------------------------------
# 5. Multilingual text layers, Hook wrapping/emphasis/placement
# ---------------------------------------------------------------------------

def test_jp_kr_hook_visual_and_emphasis_and_placement(tmp_path):
    # Space-less Japanese hook with manual highlight wraps cleanly without offset crash
    jp_text = "まさか彼が本当の社長だったなんて誰も知らなかった"
    emphasis = {
        "text": jp_text,
        "highlights": [{"start": 5, "end": 10, "phrase": "本当の社長"}],
        "source": "manual",
        "reason": "核心反转",
    }
    decision = hook_visual.choose_hook_visual({"hook_text": jp_text}, {}, emphasis=emphasis, language="ja")
    png = hook_visual.render_personalized_hook_png(
        jp_text, tmp_path, decision, video_w=1080, video_h=1920
    )
    assert png.is_file() and 1 <= len(decision["layout"]["lines"]) <= 3
    assert _bright_pixels_in_band(Image.open(png).convert("RGB"), 0, 1920) > 400

    # Space-less Japanese emphasis validation uses CJK char budget
    validated = hook_emphasis.grounded_analysis(
        jp_text,
        {
            "highlights": [
                {"phrase": "本当の社長", "occurrence": 1, "role": "identity"},
                {"phrase": "誰も", "occurrence": 1, "role": "reversal"},
            ],
            "style": "default",
            "reason": "核心反转",
        },
    )
    assert len(validated["highlights"]) == 2

    # Hook auto-selection avoids bottom dialogue safe zone when top is blocked by face
    from exactcut.hook_options import HookOptions
    face_at_top = [{"x": 0.2, "y": 0.05, "width": 0.6, "height": 0.25, "kind": "face"}]
    auto_pos = hook_presentation.select_position(
        face_at_top,
        extra_regions=[dialogue_subtitles.dialogue_safe_zone_ratio(1920)],
    )
    assert auto_pos["position"] != "bottom"

    # Manual bottom placement in ja/ko emits a bottom dialogue overlap warning
    manual_bottom = hook_presentation.placement(
        [],
        HookOptions(position="bottom"),
        emphasis,
        tmp_path,
        language="ko",
    )
    assert manual_bottom["position"] == "bottom"
    assert manual_bottom.get("warning") and "底部" in manual_bottom["warning"]


def test_multilingual_text_layers_render_non_empty(tmp_path):
    # Segment caption in JP & KO
    jp_cap = segment_effects.caption_image("衝撃の真実が明らかに", 1080, 1920, language="ja")
    ko_cap = segment_effects.caption_image("충격적인 진실이 밝혀졌다", 1080, 1920, language="ko")
    assert jp_cap.getbbox() is not None
    assert ko_cap.getbbox() is not None

    # Title card in JP & KO
    jp_card = renderer.title_card_image("三年後、再会の日", 1080, 1920, language="ja")
    ko_card = renderer.title_card_image("3년 후, 다시 만난 날", 1080, 1920, language="ko")
    assert _bright_pixels_in_band(jp_card, 0, 1920) > 500
    assert _bright_pixels_in_band(ko_card, 0, 1920) > 500

    # Brand title overlay in JP & KO
    jp_brand = tmp_path / "brand_ja.png"
    ko_brand = tmp_path / "brand_ko.png"
    brand_overlay.render(BrandOverlay(title_enabled=True, title="偽りの結婚契約"), 1080, 1920, jp_brand, language="ja")
    brand_overlay.render(BrandOverlay(title_enabled=True, title="거짓 결혼 계약"), 1080, 1920, ko_brand, language="ko")
    assert Image.open(jp_brand).getbbox() is not None
    assert Image.open(ko_brand).getbbox() is not None

    # Ending guide in JP & KO
    base = Image.new("RGB", (1080, 1920), (16, 20, 28))
    jp_end = ending.draw_guide(base, "続きはアプリで視聴", language="ja")
    ko_end = ending.draw_guide(base, "다음 화는 앱에서 시청하세요", language="ko")
    assert _bright_pixels_in_band(jp_end, 1200, 1920) > 500
    assert _bright_pixels_in_band(ko_end, 1200, 1920) > 500


# ---------------------------------------------------------------------------
# 6. End-to-end FFmpeg render for Japanese & Korean
# ---------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.parametrize(
    "lang,locale,srt_line,hook_text,card_text,caption_text",
    [
        ("ja", "ja-JP", "彼女こそが本当の令嬢だった！", "衝撃の正体がついに判明", "翌日", "秘密の会議"),
        ("ko", "ko-KR", "그녀가 바로 진짜 후계자였다!", "충격적인 정체가 밝혀졌다", "다음 날", "비밀 회의"),
        ("de", "de-DE", "ÄÖÜßẞ", "Grüße", "Übermorgen", "Schön"),
        ("es", "es-ES", "¿Qué? ¡Mañana!", "¿Por qué?", "Mañana", "Señora"),
        ("fr", "fr-FR", "Ça Œuvre Ÿ", "Été", "Après", "Cœur"),
        ("it", "it-IT", "Com'è andata?", "Città", "Più tardi", "È vero"),
        ("pt", "pt-PT", "ÃÕ Não!", "Coração", "Amanhã", "Então"),
    ],
)
def test_e2e_ffmpeg_render_localized(tmp_path, monkeypatch, lang, locale, srt_line, hook_text, card_text, caption_text):
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setattr(workflow, "ROOT", tmp_path)

    drama = "101570"
    project = tmp_path / "projects" / drama
    (project / "cache").mkdir(parents=True, exist_ok=True)
    clean_mp4 = _make_clean_mp4(tmp_path / "sources" / drama / "clean" / "EP1.mp4", duration=2.5)
    write_json_atomic(clean_mp4.with_suffix(".json"), {"complete": True})

    srt_path = tmp_path / "sources" / drama / "subtitles" / locale / "EP1.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(
        f"1\n00:00:00,200 --> 00:00:02,200\n{srt_line}\n",
        encoding="utf-8",
    )
    write_json_atomic(srt_path.with_suffix(".json"), {"complete": True})

    config = load_config()
    req = CutRequest(
        request_id=f"R_{lang}",
        seq=1,
        title_cn="测试",
        output_filename=f"out_{lang}.mp4",
        hook_text=hook_text,
        hook_options={
            "style": "default",
            "mode": "none",
            "position": "top",
            "duration_ms": 2000,
        },
        timeline=[
            TimelineItem(
                type="episode",
                episode="EP1",
                start_ms=0,
                end_ms=2000,
                segment_caption={"text": caption_text, "duration_ms": 1200},
            ),
        ],
        subtitle_language=lang,
    )
    timeline = [item.model_dump(mode="json") for item in req.timeline]
    output = tmp_path / f"out_{lang}.mp4"
    result = renderer.render_request(project, req, timeline, output, config)
    assert output.is_file() and output.stat().st_size > 10_000
    assert result["base_cache_reused"] is False
    assert result["subtitle_language"] == lang

    # Inspect rendered frame at t=1.0s: BOTH bottom dialogue band and top Hook/caption have bright pixels!
    frame_mid = _extract_frame(output, 1.0, tmp_path / f"frame_{lang}_mid.png")
    assert frame_mid.size == (1080, 1920)
    assert _bright_pixels_in_band(frame_mid, 1350, 1680) > 400, f"Expected burned-in {lang} dialogue pixels"
    assert _bright_pixels_in_band(frame_mid, 80, 800) > 400, f"Expected burned-in {lang} Hook/caption pixels"

    # Also verify a request with episode + localized title card renders cleanly
    req_card = CutRequest(
        request_id=f"R_{lang}_card",
        seq=2,
        title_cn="字卡测试",
        output_filename=f"out_{lang}_card.mp4",
        hook_text="",
        timeline=[
            TimelineItem(type="episode", episode="EP1", start_ms=0, end_ms=1000),
            TimelineItem(type="title_card", text=card_text, duration_ms=600),
        ],
        subtitle_language=lang,
    )
    output_card = tmp_path / f"out_{lang}_card.mp4"
    renderer.render_request(project, req_card, [i.model_dump(mode="json") for i in req_card.timeline], output_card, config)
    frame_card = _extract_frame(output_card, 1.3, tmp_path / f"frame_{lang}_card.png")
    assert _bright_pixels_in_band(frame_card, 600, 1300) > 300, f"Expected {lang} title card text pixels"

    # Editing SRT invalidates request fingerprint!
    fp_before = orchestrator._request_fingerprint(project, req, config)
    srt_path.write_text(
        f"1\n00:00:00,200 --> 00:00:02,200\n{srt_line}！\n",
        encoding="utf-8",
    )
    fp_after = orchestrator._request_fingerprint(project, req, config)
    assert fp_before != fp_after


def test_webserver_subtitle_languages_endpoint_and_draft_normalization(tmp_path, monkeypatch):
    from exactcut import webserver

    batch_dir = tmp_path / "b"
    batch_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(batch_dir / "draft.json", {"draft": {"drama_id": "101570", "rows": []}})

    captured = {}

    def fake_probe(drama_id, *, refresh=False):
        captured["drama_id"] = drama_id
        captured["refresh"] = refresh
        return {
            "drama_id": drama_id,
            "source": "oss",
            "clean_video_count": 2,
            "languages": [
                {"code": "en", "label": "英语", "available": True, "default": True},
                {"code": "ja", "label": "日语", "available": True, "subtitle_count": 2},
                {"code": "ko", "label": "韩语", "available": False, "subtitle_count": 0},
            ],
        }

    monkeypatch.setattr(originals, "subtitle_languages", fake_probe)

    responses = []

    class DummyHandler:
        query = {"drama_id": ["101588"], "refresh": ["1"]}

        def respond(self, code, payload):
            responses.append((code, payload))

    webserver.Handler._subtitle_languages(DummyHandler(), batch_dir)
    assert captured == {"drama_id": "101588", "refresh": True}
    assert responses[0][0] == 200
    assert responses[0][1]["drama_id"] == "101588"


# ---------------------------------------------------------------------------
# 7. Oracle & Linus Review Regression Tests (P0 / P1 / P2)
# ---------------------------------------------------------------------------

def test_missing_clean_source_classified_as_missing_not_invalid(tmp_path, monkeypatch):
    """Oracle P0-1 / Linus P1-4: Missing clean video must return source_status='missing', error=''."""
    from exactcut import timing_review

    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    project = tmp_path / "projects" / "101570"
    project.mkdir(parents=True, exist_ok=True)
    tl = [{"type": "episode", "episode": "EP1", "start_ms": 0, "end_ms": 3000}]

    for lang in ("en", "ja", "ko"):
        _, states = timing_review.local_timeline(project, tl, wait=False, language=lang)
        assert states == [{"source_status": "missing", "error": ""}], f"Unexpected state for {lang}: {states}"


@pytest.mark.parametrize("lang", ["en", "de", "es", "fr", "it", "pt"])
def test_latin_dialogue_glyphs(tmp_path, monkeypatch, lang):
    events = []
    monkeypatch.setattr(dialogue_subtitles.diag, "event", lambda name, **kw: events.append((name, kw)))
    text = "ÄÖÜßẞ¿¡ñÇŒŸÃÕ"
    font = dialogue_subtitles.dialogue_font_path(lang)
    assert Path(font).name == "DejaVuSans-Bold.ttf"
    assert not fonts.missing_glyphs(font, text)
    noisy = text + "❤️♪🔥‍🚀​"
    dialogue_subtitles.validate_cues_glyphs([dialogue_subtitles.Cue(0, 500, noisy)], lang)
    png = dialogue_subtitles.render_dialogue_overlay_png(noisy, lang, 1080, 1920, tmp_path / "a.png")
    assert Image.open(png).getbbox()
    assert ("dialogue.glyph_normalized", "warning") in [(name, kw["level"]) for name, kw in events]
    with pytest.raises(errors.ValidationError, match="字形"):
        dialogue_subtitles.validate_cues_glyphs([dialogue_subtitles.Cue(0, 500, "𐀀")], lang)


def test_en_zero_regression_for_emoji_and_rare_symbols(tmp_path):
    """Oracle P1-1: English text layers must NOT fail on emoji/rare symbols."""
    text = "He lied 🔥"
    hook_visual.validate_hook_layout(text, language="en")
    cap = segment_effects.caption_image(text, 1080, 1920, language="en")
    assert cap.getbbox() is not None
    card = renderer.title_card_image(text, 1080, 1920, language="en")
    assert card.size == (1080, 1920)
    brand_png = tmp_path / "brand_en.png"
    brand_overlay.render(BrandOverlay(title_enabled=True, title=text), 1080, 1920, brand_png, language="en")
    assert brand_png.is_file()
    end_img = ending.draw_guide(Image.new("RGB", (1080, 1920), (10, 10, 10)), text, language="en")
    assert end_img.size == (1080, 1920)


def test_reject_project_local_clean_and_subtitle_fallback_and_symlinks(tmp_path, monkeypatch):
    """Oracle P1-2 / Linus P1-1: ja/ko MUST reject project-local clean/subtitle dirs and symlinks."""
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    project = tmp_path / "projects" / "101570"

    # Put clean video and SRT inside project-local dir (NOT shared source_root)
    proj_clean = project / "source" / "videos" / "clean" / "EP1.mp4"
    proj_clean.parent.mkdir(parents=True, exist_ok=True)
    proj_clean.write_bytes(b"proj-local-clean")
    proj_srt = project / "source" / "subtitles" / "ja-JP" / "EP1.srt"
    proj_srt.parent.mkdir(parents=True, exist_ok=True)
    proj_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nテスト\n", encoding="utf-8")

    with pytest.raises(errors.MissingSourceError):
        media.resolve_source_video(project, "EP1", language="ja")
    with pytest.raises(errors.MissingSourceError):
        media.resolve_episode_subtitle(project, "EP1", language="ja")
    with pytest.raises(errors.ValidationError):
        renderer._assert_clean_source_path(proj_clean, "EP1", "ja", drama_id="101570")
    with pytest.raises(errors.ValidationError):
        renderer._assert_subtitle_source_path(proj_srt, "EP1", "ja", drama_id="101570")

    # Symlink inside shared source_root pointing outside MUST also be rejected
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    shared_clean = tmp_path / "sources" / "101570" / "clean" / "EP1.mp4"
    shared_clean.parent.mkdir(parents=True, exist_ok=True)
    shared_clean.symlink_to(outside)
    with pytest.raises(errors.MissingSourceError):
        media.resolve_source_video(project, "EP1", language="ja")
    with pytest.raises(errors.ValidationError):
        renderer._assert_clean_source_path(shared_clean, "EP1", "ja", drama_id="101570")


def test_micro_overlap_gap_and_overflow_and_glyph_early_check(tmp_path):
    """Oracle P1-3/P1-4 & Linus P1-7: micro-overlap trim, micro-gap bridge, overflow rejection, U+FE0F safe."""
    # Micro-overlap (5ms) trims cue A instead of flashing stacked A\nB
    micro = dialogue_subtitles.clip_cues(
        [dialogue_subtitles.Cue(0, 1000, "セリフA"), dialogue_subtitles.Cue(995, 2000, "セリフB")],
        0, 2500,
    )
    assert micro == [
        dialogue_subtitles.Cue(0, 995, "セリフA"),
        dialogue_subtitles.Cue(995, 2000, "セリフB"),
    ]

    # Micro-gap (30ms) bridges seamlessly without 1-frame blank flash
    gapped = dialogue_subtitles.clip_cues(
        [dialogue_subtitles.Cue(0, 1000, "セリフA"), dialogue_subtitles.Cue(1030, 2000, "セリフB")],
        0, 2500,
    )
    assert gapped == [
        dialogue_subtitles.Cue(0, 1030, "セリフA"),
        dialogue_subtitles.Cue(1030, 2000, "セリフB"),
    ]

    # Zero-length cue is gracefully skipped (Oracle P2-8)
    parsed = dialogue_subtitles.parse_srt(
        "1\n00:00:01,000 --> 00:00:01,000\n空\n\n2\n00:00:01,100 --> 00:00:02,000\n有効\n",
        episode="EP1",
    )
    assert parsed == [dialogue_subtitles.Cue(1100, 2000, "有効")]

    # Variation selector U+FE0F is ignored by strict glyph check, private-use char fails fast
    dialogue_subtitles.validate_cues_glyphs(
        [dialogue_subtitles.Cue(0, 1000, "愛\ufe0fしてる")], "ja", episode="EP1"
    )
    with pytest.raises(errors.ValidationError, match="字形"):
        dialogue_subtitles.validate_cues_glyphs(
            [dialogue_subtitles.Cue(0, 1000, "テスト\ue000")], "ja", episode="EP1"
        )

    # Overflowing 10-line dialogue fails closed instead of invading bottom LOGO zone
    huge_text = "\n".join(["これは非常に長いテスト用の日本語字幕テキストです"] * 8)
    with pytest.raises(errors.ValidationError, match="超长"):
        dialogue_subtitles.render_dialogue_overlay_png(huge_text, "ja", 1080, 1920, tmp_path / "overflow.png")


def test_originals_probe_requires_clean_subtitle_intersection(tmp_path, monkeypatch):
    """Linus P1-6 / Oracle P2-1: Disjoint clean & subtitle episode sets MUST report available=False."""
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    originals.clear_subtitle_language_cache()

    class FakeStore:
        def __init__(self, mapping):
            self.mapping = mapping

        def keys(self, role, prefix):
            return self.mapping.get(prefix, [])

    prefix = f"{originals.SOURCE_ROOT}/101570"
    store = FakeStore({
        f"{prefix}/video/": [(f"{prefix}/video/EP1.mp4", 1024)],
        f"{prefix}/subtitle/": [(f"{prefix}/subtitle/ja-JP/EP2.srt", 120), (f"{prefix}/subtitle/ko-KR/EP1.srt", 120)],
    })
    res = originals.subtitle_languages("101570", store=store)
    by_code = {item["code"]: item for item in res["languages"]}
    assert by_code["ja"]["available"] is False
    assert by_code["ja"]["paired_count"] == 0
    assert "集号不匹配" in by_code["ja"]["reason"]
    assert by_code["ko"]["available"] is True
    assert by_code["ko"]["paired_count"] == 1


def test_malformed_cmap_bounds_safe():
    """Linus P2-9: Malformed/truncated cmap tables never crash or over-allocate."""
    assert fonts._parse_cmap_table(b"", 0) == frozenset()
    # Format 12 claiming huge num_groups beyond subtable length
    bad = b"\x00\x00\x00\x01" + b"\x00\x03\x00\x0a\x00\x00\x00\x0c" + b"\x00\x0c\x00\x00\x00\x00\x00\x10\x00\x00\x00\x00\xff\xff\xff\xff"
    assert fonts._parse_cmap_table(bad, 0, len(bad)) == frozenset()


@pytest.mark.integration
def test_e2e_frame_exact_dialogue_boundaries_and_atomic_srt_snapshot(tmp_path, monkeypatch):
    """Linus P1-2/P1-3 & Oracle P1-5:
    1) Non-40ms boundaries with start_ms>0 appear/disappear on the EXACT expected 30fps frames.
    2) Replacing SRT on disk right after source_fingerprints does NOT pollute base_cut cache!
    """
    monkeypatch.setenv("EXACTCUT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("EXACTCUT_SOURCE_ROOT", str(tmp_path / "sources"))
    monkeypatch.setattr(workflow, "ROOT", tmp_path)

    drama = "101570"
    project = tmp_path / "projects" / drama
    (project / "cache").mkdir(parents=True, exist_ok=True)
    clean_mp4 = _make_clean_mp4(tmp_path / "sources" / drama / "clean" / "EP1.mp4", duration=2.0)
    write_json_atomic(clean_mp4.with_suffix(".json"), {"complete": True, "bytes": clean_mp4.stat().st_size})

    # Clip window will be [500ms, 1500ms) -> 1.0s = 30 frames at 30fps.
    # Cue 1: [600ms, 733ms) -> relative [100ms, 233ms) -> frames 3..6 (inclusive: 3,4,5,6)
    # Blank gap: [233ms, 367ms) -> frames 7,8,9,10 (4 blank frames!)
    # Cue 2: [867ms, 1100ms) -> relative [367ms, 600ms) -> frames 11..17 (inclusive: 11..17)
    # Blank tail: frames 18..29
    srt_path = tmp_path / "sources" / drama / "subtitles" / "ja-JP" / "EP1.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_a = (
        "1\n00:00:00,600 --> 00:00:00,733\n最初のセリフ\n\n"
        "2\n00:00:00,867 --> 00:00:01,100\n二番目のセリフ\n"
    )
    srt_path.write_text(srt_a, encoding="utf-8")
    write_json_atomic(srt_path.with_suffix(".json"), {"complete": True, "bytes": srt_path.stat().st_size})

    # Simulate concurrent SRT replacement right after source_check (fingerprinting) finishes!
    # Replace SRT on disk with empty SRT during progress('base_cache_check').
    # Because renderer uses the atomic snapshot taken during fingerprinting, SRT A MUST still be burned!
    def race_progress(stage, **details):
        if stage == "base_cache_check":
            srt_path.write_text("", encoding="utf-8")

    config = load_config()
    req = CutRequest(
        request_id="R_EXACT",
        seq=1,
        title_cn="帧精确测试",
        output_filename="out_exact.mp4",
        hook_text="",
        timeline=[TimelineItem(type="episode", episode="EP1", start_ms=500, end_ms=1500)],
        subtitle_language="ja",
    )
    output = tmp_path / "out_exact.mp4"
    renderer.render_request(
        project, req, [i.model_dump(mode="json") for i in req.timeline], output, config,
        progress=race_progress,
    )

    # Verify audio stream is present and total frame count is 30
    probe = media.ffprobe(output)
    assert any(s.get("codec_type") == "audio" for s in probe.get("streams", []))
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(output), str(frames_dir / "f_%02d.png")], check=True)
    extracted = sorted(frames_dir.glob("f_*.png"))
    assert len(extracted) == 30

    # Check exact frame presence of subtitle pixels in bottom band (y=1350..1680)!
    has_sub = [
        _bright_pixels_in_band(Image.open(fp).convert("RGB"), 1350, 1680) > 200
        for fp in extracted
    ]
    expected = [
        (3 <= i <= 6) or (11 <= i <= 17)
        for i in range(30)
    ]
    assert has_sub == expected, f"Frame mismatch:\ngot: {has_sub}\nexp: {expected}"


def test_parse_srt_without_blank_separator_between_cues():
    """P0 regression: missing blank line between SRT cues must not burn index/timestamp as dialogue."""
    # Case 1: With numeric cue indices and no blank line between cues
    srt_with_indices = (
        "1\n"
        "00:00:01,000 --> 00:00:02,000\n"
        "最初のセリフ\n"
        "2\n"
        "00:00:02,500 --> 00:00:03,500\n"
        "二番目のセリフ\n"
    )
    cues = dialogue_subtitles.parse_srt(srt_with_indices, episode="EP1")
    assert len(cues) == 2
    assert cues[0] == dialogue_subtitles.Cue(start_ms=1000, end_ms=2000, text="最初のセリフ")
    assert cues[1] == dialogue_subtitles.Cue(start_ms=2500, end_ms=3500, text="二番目のセリフ")

    # Case 2: Without numeric cue indices and no blank line between cues
    srt_without_indices = (
        "00:00:01,000 --> 00:00:02,000\n"
        "Line A\n"
        "00:00:02,500 --> 00:00:03,500\n"
        "Line B\n"
    )
    cues2 = dialogue_subtitles.parse_srt(srt_without_indices, episode="EP1")
    assert len(cues2) == 2
    assert cues2[0] == dialogue_subtitles.Cue(start_ms=1000, end_ms=2000, text="Line A")
    assert cues2[1] == dialogue_subtitles.Cue(start_ms=2500, end_ms=3500, text="Line B")

    # Case 3: Legitimate single-digit dialogue line (not followed by a timestamp) is preserved
    srt_digit_body = (
        "1\n"
        "00:00:01,000 --> 00:00:02,000\n"
        "3\n"
        "2\n"
        "00:00:02,500 --> 00:00:03,500\n"
        "OK\n"
    )
    cues3 = dialogue_subtitles.parse_srt(srt_digit_body, episode="EP1")
    assert len(cues3) == 2
    assert cues3[0] == dialogue_subtitles.Cue(start_ms=1000, end_ms=2000, text="3")
    assert cues3[1] == dialogue_subtitles.Cue(start_ms=2500, end_ms=3500, text="OK")

    # Case 4: Malformed arrow line inside body must fail closed instead of burning silently
    bad_srt = (
        "1\n"
        "00:00:01,000 --> 00:00:02,000\n"
        "最初のセリフ\n"
        "00:00:99,000 --> BAD\n"
        "二番目のセリフ\n"
    )
    with pytest.raises(ValueError, match="非法时间轴"):
        dialogue_subtitles.parse_srt(bad_srt, episode="EP1")


def test_language_scoped_sequence_allocation_and_fbbm_filename(tmp_path, monkeypatch):
    """Each language gets an independent sequence; English keeps its historical name."""
    monkeypatch.setattr(workflow, "BATCHES", tmp_path / "batches")
    (tmp_path / "batches").mkdir(parents=True, exist_ok=True)

    base_en = {
        "drama_id": "101692",
        "business_date": "2026-11-27",
        "material_type": "typezxraw",
        "author": "alice",
        "subtitle_language": "en",
        "rows": [{"request_id": "R01", "seq": "1"}],
    }
    # Existing EN batch using seq 1
    en_dir = tmp_path / "batches" / "batch_en"
    en_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(en_dir / "draft.json", {"draft": base_en})

    # New JA batch with seq 1 does NOT collide with EN batch
    ja_draft = {**base_en, "subtitle_language": "ja", "rows": [{"request_id": "R01", "seq": "1"}]}
    assert workflow.allocate_sequences(ja_draft, "batch_ja_1") is False
    assert ja_draft["rows"][0]["seq"] == "1"

    # Save JA batch 1; a second JA batch MUST bump seq to 2
    ja_dir = tmp_path / "batches" / "batch_ja_1"
    ja_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(ja_dir / "draft.json", {"draft": ja_draft})

    ja_draft_2 = {**base_en, "subtitle_language": "ja", "rows": [{"request_id": "R01", "seq": "1"}]}
    assert workflow.allocate_sequences(ja_draft_2, "batch_ja_2") is True
    assert ja_draft_2["rows"][0]["seq"] == "2"

    for lang in ("de", "es", "fr", "it", "pt"):
        draft = {**base_en, "subtitle_language": lang, "rows": [{"request_id": "R01", "seq": "1"}]}
        assert not workflow.allocate_sequences(draft, f"batch_{lang}")
        write_json_atomic(tmp_path / "batches" / f"batch_{lang}" / "draft.json", {"draft": draft})
        assert workflow.allocate_sequences(draft, f"batch_{lang}_2")
        assert draft["rows"][0]["seq"] == "2"

    for lang in ("en", "ja", "ko", "de", "es", "fr", "it", "pt"):
        expected_suffix = "_#101692#.mp4" if lang == "en" else f"_#101692#_{lang}.mp4"
        manifest, val_errors = intake.validate_draft({
            "drama_id": "101692",
            "business_date": "2026-11-27",
            "material_type": "typezxraw",
            "author": "alice",
            "subtitle_language": lang,
            "rows": [{
                "request_id": "R01",
                "seq": "1",
                "title_cn": "测试",
                "hook_text": "",
                "timeline_text": "EP1 00:00-00:10",
            }],
        })
        assert val_errors == [], f"Unexpected errors for {lang}: {val_errors}"
        assert manifest is not None
        assert manifest.requests[0].output_filename.endswith(expected_suffix)





def test_english_resolution_and_clipped_validation(monkeypatch, tmp_path):
    monkeypatch.setenv('EXACTCUT_SOURCE_ROOT', str(tmp_path / 'sources'))
    monkeypatch.setattr(workflow, 'ROOT', tmp_path)
    drama = '101805'
    project = tmp_path / 'projects' / drama
    write_json_atomic(project / 'project.json', {'project_id': drama})
    root = tmp_path / 'sources' / drama
    clean = root / 'clean/EP1.mp4'
    clean.parent.mkdir(parents=True)
    clean.write_bytes(b'clean')
    with pytest.raises(errors.MissingSourceError):
        media.resolve_source_video(project, 'EP1', language='en')
    srt = root / 'subtitles/en-US/EP1.srt'
    srt.parent.mkdir(parents=True)
    srt.write_text('00:00:00,000 --> 00:00:01,000\nHi ❤️🔥\n\n00:00:02,500 --> 00:00:03,000\n𐀀')
    manifest = BatchManifest(source_workbook='test.xlsx', drama_id=drama, drama_title='Test',
                             business_date='20261127', author='Alice', requests=[_sample_request()])
    monkeypatch.setattr(media, 'ffprobe', lambda p: {'streams': [{'codec_type': 'video'}], 'format': {'duration': '3'}})
    assert media.validate_manifest_sources(manifest, project)['EP1']['source'] == str(clean)
    assert media.resolve_episode_source(project, 'EP1', language='en').subtitle == srt
    srt.write_text('00:00:00,000 --> 00:00:01,000\n𐀀')
    with pytest.raises(errors.ValidationError, match='字形'):
        media.validate_manifest_sources(manifest, project)
    embedded = root / 'EP1.mp4'
    embedded.write_bytes(b'embedded')
    assert media.validate_manifest_sources(manifest, project)['EP1']['source'] == str(embedded)
    assert media.resolve_episode_source(project, 'EP1', language='en').subtitle is None


@pytest.mark.integration
def test_mixed_english_single_snapshot_and_hook(tmp_path, monkeypatch):
    import base64
    import io
    from exactcut import hook_preview
    from exactcut.util import file_sha256, json_sha256

    monkeypatch.setenv('EXACTCUT_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('EXACTCUT_SOURCE_ROOT', str(tmp_path / 'sources'))
    root = tmp_path / 'sources/101805'
    project = tmp_path / 'projects/101805'
    project.mkdir(parents=True)
    _make_clean_mp4(root / 'clean/EP1.mp4', duration=1.1)
    embedded = _make_clean_mp4(root / 'EP9.mp4', duration=1.1)
    srt = root / 'subtitles/en-US/EP1.srt'
    srt.parent.mkdir(parents=True)
    srt.write_text('00:00:00,000 --> 00:00:01,000\nHello ❤️🔥')
    (srt.parent / 'EP9.srt').write_text('00:00:00,000 --> 00:00:01,000\nNever draw this')
    req = _sample_request(timeline=[TimelineItem(type='episode', episode=ep, start_ms=0, end_ms=1000)
                                    for ep in ('EP1', 'EP9', 'EP1')])
    timeline = [i.model_dump(mode='json') for i in req.timeline]
    config = load_config()
    output = tmp_path / 'mixed.mp4'
    resolved = []
    real_resolve = media.resolve_episode_source

    def count(project, episode, **kw):
        resolved.append(episode)
        return real_resolve(project, episode, **kw)

    def upload(stage, **details):
        if stage == 'base_cache_check':
            (root / 'EP1.mp4').write_bytes(b'invalid late upload')
            srt.write_text('')

    with monkeypatch.context() as patch:
        patch.setattr(media, 'resolve_episode_source', count)
        renderer.render_request(project, req, timeline, output, config, progress=upload)
    assert resolved == ['EP1', 'EP9']
    for index, visible in enumerate([True, False, True]):
        frame = _extract_frame(output, index + .5, tmp_path / f'{index}.png')
        assert (_bright_pixels_in_band(frame, 1350, 1680) > 400) == visible
    (root / 'EP1.mp4').unlink()
    srt.write_text('00:00:00,000 --> 00:00:01,000\nHello!')
    preview = _sample_request(timeline=req.timeline, hook_text='Preview', hook_options={'position': 'bottom', 'mode': 'none'})
    resolved.clear()
    with monkeypatch.context() as patch:
        patch.setattr(media, 'resolve_episode_source', count)
        result, doc, _ = hook_preview.compute(project, preview, tmp_path / 'preview')
    assert resolved == ['EP1', 'EP9']
    assert doc['sources_complete'] and '对白字幕' in result['decision']['placement']['warning']
    image = Image.open(io.BytesIO(base64.b64decode(result['image'].split(',')[1]))).convert('RGB')
    assert _bright_pixels_in_band(image, 500, 550) > 30
    pure = _sample_request(timeline=[req.timeline[1]])
    plan = renderer.render_request(project, pure, timeline[1:2], tmp_path / 'pure.mp4', config)
    legacy = {'version': 3, 'timeline': renderer.cut_timeline(timeline[1:2]),
              'sources': [{'episode': 'EP9', 'sha256': file_sha256(embedded)}],
              'render': {k: v for k, v in config['render'].items() if not k.startswith('hook_')}}
    assert plan['base_cache_key'] == json_sha256(legacy)


def test_mixed_english_evidence_and_refresh(tmp_path, monkeypatch):
    from exactcut import hook_preview
    monkeypatch.setenv('EXACTCUT_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('EXACTCUT_SOURCE_ROOT', str(tmp_path / 'sources'))
    monkeypatch.setattr(workflow, 'ROOT', tmp_path)
    root = tmp_path / 'sources/101805'
    project = tmp_path / 'projects/101805'
    clean, embedded, srt = root / 'clean/EP1.mp4', root / 'EP9.mp4', root / 'subtitles/en-US/EP1.srt'
    for path, body in [(clean, b'clean'), (embedded, b'embedded'), (srt, b'00:00:00,000 --> 00:00:01,000\nHello')]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        write_json_atomic(path.with_suffix('.json'), {'complete': True, 'bytes': len(body)})
    req = _sample_request(timeline=[TimelineItem(type='episode', episode=ep, start_ms=0, end_ms=1000)
                                    for ep in ('EP1', 'EP9')])
    manifest = BatchManifest(source_workbook='test.xlsx', drama_id='101805', drama_title='Test',
                             business_date='20261127', author='Alice', requests=[req])
    batches = tmp_path / '.web-state/batches'
    job = {'phase': 'render', 'batch_id': 'batch', 'request_id': req.request_id}
    write_json_atomic(batches / 'batch/confirmed.json', manifest.model_dump(mode='json'))
    paths = {'clean:EP1': clean, 'srt:en-US:EP1': srt, 'EP9': embedded}
    assert stage_results.source_paths(job, batches, tmp_path) == paths
    rows = stage_results.artifacts({**job, 'phase': 'fetch'}, batches, tmp_path)
    assert {Path(row['path']) for row in rows} == set(paths.values())
    assert source_prefetch.cached('101805', 'EP1')

    def signatures():
        return [stage_results.fingerprint(job, batches, tmp_path), hook_preview.source_identity(project, req),
                orchestrator._request_fingerprint(project, req, {}), source_prefetch.signature('101805', 'EP1')]

    before = signatures()
    srt.write_text('')
    assert all(a != b for a, b in zip(before, signatures()))
    (root / 'EP1.mp4').write_bytes(b'uploaded')
    assert set(stage_results.source_paths(job, batches, tmp_path)) == {'EP1', 'EP9'}
    before = signatures()
    srt.write_text('invalid')
    assert before == signatures()


def test_legacy_embedded_request_fingerprint(monkeypatch):
    monkeypatch.setattr(media, 'resolve_episode_video', lambda *a: Path('EP1.mp4'))
    monkeypatch.setattr(orchestrator, '_cached_sha256', lambda *a: 'abcd')
    # Captured at 0005677 with the same path, hash and serialized request.
    expected = '280ce813cabf08aadd1593a4dcef24fba4ece5894b1d7b47a1d3b66c03da7796'
    assert orchestrator._request_fingerprint(Path('101805'), _sample_request(), {}) == expected


def test_normalize_before_dialogue_quantization_and_skip_empty_overlay(tmp_path):
    cue = dialogue_subtitles.Cue
    build = dialogue_subtitles.build_unit_dialogue_concat
    empty = cue(300, 600, '🔥\u200d🚀\ufe0e')
    assert build([empty], 900, 'en', 360, 640, tmp_path / 'only') is None
    assert not (tmp_path / 'only').exists()
    cues = [cue(0, 300, '1️⃣\ufe00'), empty, cue(600, 900, '1\ufe0e')]
    dialogue_subtitles.validate_cues_glyphs(cues, 'en')
    path = build(cues, 900, 'en', 360, 640, tmp_path / 'mixed')
    assert path.read_text().count('cue_0000.png') == 3
    assert path.read_text().count('blank.png') == 1
    assert not (path.parent / 'cue_0001.png').exists()


def test_emoji_only_hook_sample_keeps_frame_without_overlay(tmp_path, monkeypatch):
    timeline = [{'type': 'episode', 'episode': 'EP1', 'start_ms': 0, 'end_ms': 1000}]
    sample = tmp_path / 'sample.jpg'
    Image.new('RGB', (360, 640), 'black').save(sample)
    monkeypatch.setattr(hook_presentation, 'run_checked', lambda cmd, **kw: Path(cmd[-1]).write_bytes(sample.read_bytes()))
    frames, _ = hook_presentation.sample_timeline_frames(
        tmp_path, timeline, tmp_path, 1000,
        resolved_map={'EP1': media.ResolvedEpisodeSource(tmp_path / 'EP1.mp4', tmp_path / 'EP1.srt', 'clean')},
        subtitle_snapshots={'EP1': '00:00:00,000 --> 00:00:01,000\n🔥🚀'.encode()})
    assert frames and not (tmp_path / 'sample-dialogue.png').exists()


@pytest.mark.integration
def test_batch_fingerprint_and_output_share_snapshot_during_late_upload(tmp_path, monkeypatch):
    monkeypatch.setenv('EXACTCUT_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('EXACTCUT_SOURCE_ROOT', str(tmp_path / 'sources'))
    root = tmp_path / 'sources/101805'
    project = tmp_path / 'projects/101805'
    write_json_atomic(project / 'project.json', {'project_id': '101805'})
    clean = _make_clean_mp4(root / 'clean/EP1.mp4', duration=2.1)
    srt = root / 'subtitles/en-US/EP1.srt'
    srt.parent.mkdir(parents=True)
    srt.write_text('00:00:00,000 --> 00:00:02,000\nOriginal dialogue')
    request = _sample_request()
    manifest = BatchManifest(source_workbook='test.xlsx', drama_id='101805', drama_title='Test',
                             business_date='20261127', author='Alice', requests=[request])
    config = load_config()
    before = orchestrator._request_fingerprint(project, request, config)

    def race(stage, request_id):
        if stage == 'rendering':
            (root / 'EP1.mp4').write_bytes(clean.read_bytes())
            srt.write_text('')

    monkeypatch.setattr(orchestrator, 'upload_generated_preview', lambda *a: None)
    monkeypatch.setattr(orchestrator, 'upload_generated_original', lambda *a: None)
    monkeypatch.setattr(orchestrator, 'make_preview', lambda *a: {})
    monkeypatch.setattr(orchestrator, 'inspect_output', lambda *a: {'allowed': True, 'actual_duration_ms': 2000})
    result = orchestrator.execute_batch(project, manifest, config, progress=race)['requests'][request.request_id]
    assert result['status'] == 'qc_passed' and result['fingerprint'] == before
    assert before != orchestrator._request_fingerprint(project, request, config)
    frame = _extract_frame(Path(result['output']), 1.0, tmp_path / 'batch.png')
    assert _bright_pixels_in_band(frame, 1350, 1680) > 400
