from types import SimpleNamespace

from PIL import Image

from exactcut import safety
from exactcut.util import write_json_atomic


def test_english_preflight_samples_the_same_sources_it_fingerprints(tmp_path, monkeypatch):
    monkeypatch.setenv('EXACTCUT_SOURCE_ROOT', str(tmp_path / 'sources'))
    project = tmp_path / 'projects/101805'
    root = tmp_path / 'sources/101805'
    clean = root / 'clean/EP1.mp4'
    embedded = root / 'EP9.mp4'
    srt = root / 'subtitles/en-US/EP1.srt'
    for path in (clean, embedded, srt):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture')
    for ep in ('EP1', 'EP9'):
        write_json_atomic(project / f'data/episodes/{ep}.video.json',
                          {'shots': [{'start_ms': 0, 'end_ms': 1000}]})
    request = SimpleNamespace(subtitle_language='en', timeline=[
        dict(type='episode', episode=ep, start_ms=0, end_ms=1000) for ep in ('EP1', 'EP9')])
    sampled = []

    def extract(path, timestamp):
        sampled.append(path)
        (root / 'EP1.mp4').write_bytes(b'late upload')
        return Image.new('RGB', (8, 8))

    monkeypatch.setattr(safety, '_gemini_client', lambda: None)
    monkeypatch.setattr(safety, '_gemini_images_json', lambda *args: {'decision': 'pass'})
    monkeypatch.setattr(safety, '_extract_frame', extract)
    config = {'safety': {'editorial_model': 'fixture'}}
    report = tmp_path / 'audit/report.json'
    _, before = safety.editorial_preflight(project, request, config, report)
    assert sampled == [clean] * 3 + [embedded] * 3
    _, after = safety.editorial_preflight(project, request, config, report)
    assert before['fingerprint'] != after['fingerprint']
    assert sampled[6:] == [root / 'EP1.mp4'] * 3 + [embedded] * 3
