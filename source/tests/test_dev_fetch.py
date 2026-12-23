import json
from types import SimpleNamespace

import pytest

from exactcut import dev_fetch


@pytest.mark.parametrize('exists', [True, False])
def test_download_only_existing_objects(monkeypatch, tmp_path, exists):
    calls = []
    store = SimpleNamespace(head_meta=lambda key, **kw: {} if exists else None,
                            download=lambda key, dest: calls.append((key, dest)))
    hub = SimpleNamespace(OssStore=lambda: store)
    monkeypatch.setattr(dev_fetch, 'environment', lambda: 'development')
    monkeypatch.setattr(dev_fetch, 'require_material_fetch', lambda: None)
    monkeypatch.setattr(dev_fetch, 'load_env_file', lambda path: None)
    monkeypatch.setenv('EXACTCUT_DEV_FETCH_ENV', str(tmp_path / 'credentials'))
    monkeypatch.setattr(dev_fetch.sys, 'argv', ['dev_fetch', '101607', 'EP1', str(tmp_path / 'EP1.mp4')])
    monkeypatch.setattr(dev_fetch.importlib.util, 'spec_from_file_location',
                        lambda *args: SimpleNamespace(loader=SimpleNamespace(exec_module=lambda module: None)))
    monkeypatch.setattr(dev_fetch.importlib.util, 'module_from_spec', lambda spec: hub)
    if exists:
        dev_fetch.main()
        assert calls == [('assets/101607/video/EP1.mp4', tmp_path / 'EP1.mp4')]
    else:
        with pytest.raises(SystemExit) as exc:
            dev_fetch.main()
        assert exc.value.code == 44
        assert calls == []


def test_refuses_non_development(monkeypatch):
    monkeypatch.setattr(dev_fetch, 'environment', lambda: 'production')
    with pytest.raises(RuntimeError, match='本地开发'):
        dev_fetch.main()


def test_missing_source_subtitle(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dev_fetch, 'environment', lambda: 'development')
    monkeypatch.setattr(dev_fetch, 'require_material_fetch', lambda: None)
    monkeypatch.setattr(dev_fetch, '_load_store', lambda: SimpleNamespace(download_small=lambda *a, **kw: None))
    monkeypatch.setattr(dev_fetch.sys, 'argv', ['dev_fetch', 'subtitle', '101805', 'en-US', 'EP1', str(tmp_path / 's')])
    with pytest.raises(SystemExit) as exc:
        dev_fetch.main()
    assert exc.value.code == 44
    assert json.loads(capsys.readouterr().out)['code'] == 'source_not_found'


@pytest.mark.parametrize('available', ['target', 'source', None])
def test_head_episode_is_read_only(monkeypatch, capsys, available):
    seen = []

    def head(key, *, source=False):
        seen.append(key)
        return {} if available == ('source' if source else 'target') else None

    monkeypatch.setattr(dev_fetch, 'environment', lambda: 'development')
    monkeypatch.setattr(dev_fetch, 'require_material_fetch', lambda: None)
    monkeypatch.setattr(dev_fetch, '_load_store', lambda: SimpleNamespace(head_meta=head))
    monkeypatch.setattr(dev_fetch.sys, 'argv', ['dev_fetch', 'head-episode', '101805', 'EP1'])
    if available:
        dev_fetch.main()
    else:
        with pytest.raises(SystemExit) as exc:
            dev_fetch.main()
        assert exc.value.code == 44
        assert json.loads(capsys.readouterr().out)['code'] == 'source_not_found'
    assert seen == ['assets/101805/video/EP1.mp4', 'tb/tbl5wK7ykMP9ZNKb/101805/EP1.mp4'][:1 if available == 'target' else 2]
