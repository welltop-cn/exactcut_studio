"""Multilingual (ja/ko) state must not be handed back to a pre-subtitle image."""
import json
from pathlib import Path

import pytest
from test_linux_release import ops, initialize, release, Engine


@pytest.mark.parametrize('relpath,record', [
    ('data/.web-state/batches/a/draft.json', {'draft': {'subtitle_language': 'ja'}}),
    ('data/.web-state/batches/a/confirmed.json', {'subtitle_language': 'ko', 'requests': []}),
    ('data/.web-state/batches/a/source-prefetch.json', {'language': 'ja', 'episodes': []}),
    ('data/.web-state/batches/a/media-state.json', {
        'versions': {'v': {'manifest': {'requests': [{'output_filename': '20261127_typezxraw_张三_agent_1_#101692#_ja.mp4'}]}}}},
    ),
    ('data/projects/101692/requests/import-a/normalized.json', {'subtitle_language': 'ja'}),
])
def test_old_image_blocked_when_multilingual_state_exists(ops, tmp_path, relpath, record):
    initialize(ops, tmp_path)
    release(ops, tmp_path, 'old')
    target = tmp_path / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    ops.write(target, record)
    engine = Engine()
    engine.media_protocol = lambda image: True
    engine.editor_protocol = lambda image: True
    assert not ops.check_switch(tmp_path, 'old', engine=engine)['allowed']
    with pytest.raises(RuntimeError, match='多语言字幕协议'):
        ops.transition(tmp_path, 'old', engine=engine, timeout=0)
    assert not engine.calls
    engine.subtitle_protocol = lambda image: True
    assert ops.check_switch(tmp_path, 'old', engine=engine)['allowed']


def test_en_only_state_still_allows_rollback_to_old_image(ops, tmp_path):
    initialize(ops, tmp_path)
    release(ops, tmp_path, 'old')
    ops.write(tmp_path / 'data/.web-state/batches/a/draft.json', {'draft': {'subtitle_language': 'en'}})
    ops.write(tmp_path / 'data/.web-state/batches/a/confirmed.json', {
        'requests': [{'output_filename': '20261127_typezxraw_张三_agent_1_#101692#.mp4'}],
    })
    engine = Engine()
    engine.media_protocol = lambda image: True
    engine.editor_protocol = lambda image: True
    assert ops.check_switch(tmp_path, 'old', engine=engine)['allowed']


def test_failed_health_cannot_restore_old_image_after_multilingual_state(ops, tmp_path):
    initialize(ops, tmp_path)
    release(ops, tmp_path, 'old')
    new = release(ops, tmp_path, 'new')
    new['image'] = 'sha256:' + 'c' * 64
    ops.write(tmp_path / 'releases/new/release.json', new)
    ops.write(tmp_path / 'current.json', {'version': 'old'})
    engine = Engine()
    engine.media_protocol = lambda image: True
    engine.editor_protocol = lambda image: True
    engine.subtitle_protocol = lambda image: image == new['image']

    def health(*args):
        ops.write(tmp_path / 'data/.web-state/batches/a/draft.json', {'draft': {'subtitle_language': 'ko'}})
        raise RuntimeError('startup failed')

    engine.health = health
    with pytest.raises(RuntimeError, match='恢复失败'):
        ops.transition(tmp_path, 'new', engine=engine, timeout=0)
    assert ('apply', 'old') not in engine.calls
    assert (tmp_path / 'data/.web-state/maintenance.json').exists()


@pytest.mark.parametrize('relpath,record', [
    ('.web-state/batches/a/draft.json', {'draft': {'subtitle_language': 'de'}}),
    ('.web-state/batches/a/confirmed.json', {'requests': [{'subtitle_language': 'es'}]}),
    ('.web-state/batches/a/media-state.json', {'versions': [{'output_filename': 'x_fr.mp4'}]}),
    ('.web-state/batches/a/source-prefetch.json', {'language': 'it'}),
    ('projects/101805/requests/x/normalized.json', {'subtitle_language': 'pt'}),
    ('.web-state/jobs/test.json', {'language': 'de'}),
    ('.web-state/jobs/test.json', {'output_filename': 'x_nl.mp4'}),
])
def test_european_state_requires_protocol_two(ops, tmp_path, relpath, record):
    ops.write(tmp_path / 'data' / relpath, record)
    engine = Engine()
    engine.subtitle_protocol = lambda image: True
    for version in (0, 1, 2):
        engine.subtitle_protocol_version = lambda image: version
        if version < 2:
            with pytest.raises(RuntimeError, match='多语言字幕协议'):
                ops.require_subtitle_compatibility(tmp_path, {'image': 'old'}, engine)
        else:
            ops.require_subtitle_compatibility(tmp_path, {'image': 'new'}, engine)


def test_runtime_only_upgrades_subtitle_label(ops, monkeypatch):
    base, runtime = (Path(__file__).parents[1] / 'Dockerfile').read_text().split('FROM runtime-base AS runtime')
    assert 'LABEL io.exactcut.subtitle-protocol="1"' in base
    assert 'LABEL io.exactcut.subtitle-protocol="2"' in runtime
    docker = ops.Docker()
    for label, expected in [(None, 0), ('0', 0), ('1', 1), ('2', 2), ('bad', 0)]:
        result = [{'Config': {'Labels': {'io.exactcut.subtitle-protocol': label}}}]
        monkeypatch.setattr(ops, 'output', lambda *a: json.dumps(result))
        assert docker.subtitle_protocol_version('image') == expected
        assert docker.subtitle_protocol('image') == (expected >= 1)


@pytest.mark.parametrize('language', ['zh', 'en-US'])
def test_unrelated_job_language_does_not_block_legacy_image(ops, tmp_path, language):
    ops.write(tmp_path / 'data/.web-state/jobs/test.json', {'language': language})
    ops.require_subtitle_compatibility(tmp_path, {'image': 'legacy'}, Engine())
