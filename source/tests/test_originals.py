import json
import base64
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from exactcut import originals
from exactcut import webserver as server
from exactcut import workflow as w


class FakeStore:
    def __init__(self, heads=None, listings=None):
        self.heads = heads or {}
        self.listings = listings or {}
        self.calls = []

    def head(self, role, key):
        self.calls.append(('head', role, key))
        return self.heads.get((role, key), False)

    def keys(self, role, prefix):
        self.calls.append(('keys', role, prefix))
        if (role, prefix) not in self.listings and role == 'source':
            raise originals.OriginalsUnavailable(503, '原片列表暂时读不到')
        return self.listings.get((role, prefix), [])

    def sign(self, role, key, episode):
        self.calls.append(('sign', role, key, episode))
        return f'https://oss.invalid/{role}/{episode}'

    def copy_object(self, *args, **kwargs):
        raise AssertionError('original download must not copy')

    def get_object(self, *args, **kwargs):
        raise AssertionError('original download must not read object bytes')


def _enable(monkeypatch):
    monkeypatch.setenv('EXACTCUT_ENVIRONMENT', 'development')
    monkeypatch.setenv('EXACTCUT_ALLOW_MATERIAL_FETCH', '1')


def test_public_endpoint_drops_internal_host():
    assert originals.browser_endpoint('https://oss-us-east-1-internal.aliyuncs.com') == 'https://oss-us-east-1.aliyuncs.com'
    assert originals.browser_endpoint('oss-us-east-1.aliyuncs.com') == 'https://oss-us-east-1.aliyuncs.com'
    with pytest.raises(originals.OriginalsUnavailable, match='公网'):
        originals.browser_endpoint('https://oss-internal.example.local')


def test_shelf_query_is_not_capped_at_ten():
    seen = []

    def query(sql):
        seen.append(sql)
        return [{'trailer_ep': 'EP11'}, {'trailer_ep': '第2集'}, {'trailer_ep': 'EP0'}]

    assert originals.fetch_listed('101606', query=query) == {11}
    sql = seen[0].upper()
    assert 'LIMIT' not in sql
    assert 'HIDDEN = 0' in sql
    assert 'PUBLISH_AT <= NOW()' in sql
    assert '101606' in seen[0]


def test_assemble_prefers_content_and_marks_unlisted():
    result = originals.assemble(
        '101606',
        [('assets/101606/video/EP01.mp4', 10), ('assets/101606/video/EP1.mp4', 20), ('notes.txt', 1)],
        [('tb/tbl5wK7ykMP9ZNKb/101606/EP1.mp4', 99), ('tb/tbl5wK7ykMP9ZNKb/101606/EP11.mp4', 30),
         ('tb/tbl5wK7ykMP9ZNKb/101606/EP501.mp4', 5)],
        {1},
    )
    assert result['episodes'] == [
        {'episode': 'EP1', 'listed': True, 'bytes': 20},
        {'episode': 'EP11', 'listed': False, 'bytes': 30},
    ]
    assert 'notice' not in result


def test_sign_uses_content_object_without_copy_or_read(monkeypatch):
    _enable(monkeypatch)
    store = FakeStore(heads={('content', 'assets/101606/video/EP11.mp4'): True,
                             ('source', 'tb/tbl5wK7ykMP9ZNKb/101606/EP11.mp4'): True})
    signed = originals.sign_original('101606', 'EP11', store=store)
    assert signed == {'url': 'https://oss.invalid/content/EP11', 'expires_in': 900}
    assert [call[0] for call in store.calls] == ['head', 'sign']
    assert store.calls[0][1:] == ('content', 'assets/101606/video/EP11.mp4')


def test_sign_falls_back_to_source_then_reports_missing(monkeypatch):
    _enable(monkeypatch)
    store = FakeStore(heads={('source', 'tb/tbl5wK7ykMP9ZNKb/101606/EP2.mp4'): True})
    assert originals.sign_original('101606', 'EP2', store=store)['url'].endswith('/source/EP2')
    empty = FakeStore()
    with pytest.raises(originals.OriginalsUnavailable, match='源片不存在') as caught:
        originals.sign_original('101606', 'EP3', store=empty)
    assert caught.value.status == 404
    assert all(call[0] in {'head', 'keys'} for call in empty.calls)


def test_source_gap_keeps_content_episodes(monkeypatch):
    _enable(monkeypatch)
    store = FakeStore(listings={('content', 'assets/101606/video/'): [('assets/101606/video/EP4.mp4', 8)]})
    result = originals.load_originals('101606', store=store, listed=set())
    assert result['episodes'] == [{'episode': 'EP4', 'listed': False, 'bytes': 8}]
    assert '源桶' in result['notice']


def test_disabled_fetch_does_not_connect(monkeypatch):
    monkeypatch.setenv('EXACTCUT_ENVIRONMENT', 'test')
    monkeypatch.delenv('EXACTCUT_ALLOW_MATERIAL_FETCH', raising=False)
    monkeypatch.setattr(originals, 'connect', lambda: (_ for _ in ()).throw(AssertionError('connected')))
    with pytest.raises(RuntimeError, match='EXACTCUT_ALLOW_MATERIAL_FETCH'):
        originals.load_originals('101606')


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('EXACTCUT_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('EXACTCUT_ENVIRONMENT', 'test')
    monkeypatch.setattr(w, 'ROOT', tmp_path)
    monkeypatch.setattr(w, 'BATCHES', tmp_path / '.web-state/batches')
    monkeypatch.setattr(w, 'FEEDBACK', tmp_path / 'feedback')
    monkeypatch.setattr(server, 'ROOT', tmp_path)
    instance = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
    instance.password = 'originals-local-test-password'
    threading.Thread(target=instance.serve_forever, daemon=True).start()
    try:
        yield instance
    finally:
        instance.shutdown()
        instance.server_close()


def call(app, method, path, auth=True):
    headers = {}
    if auth:
        headers['Authorization'] = 'Basic ' + base64.b64encode(('admin:' + app.password).encode()).decode()
    connection = HTTPConnection(*app.server_address, timeout=5)
    try:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read()
    finally:
        connection.close()


def _draft(tmp_path, batch_id, drama_id):
    path = tmp_path / '.web-state/batches' / batch_id / 'draft.json'
    document = json.loads(path.read_text())
    document['draft']['drama_id'] = drama_id
    path.write_text(json.dumps(document))


def test_list_and_redirect(app, tmp_path, monkeypatch):
    headers = {
        'Authorization': 'Basic ' + base64.b64encode(('admin:' + app.password).encode()).decode(),
        'X-Exactcut-Request': '1',
    }
    connection = HTTPConnection(*app.server_address, timeout=5)
    connection.request('POST', '/api/batches/blank', '{}', headers)
    created = json.loads(connection.getresponse().read())
    connection.close()
    _draft(tmp_path, created['id'], '101606')
    monkeypatch.setattr(originals, 'load_originals', lambda drama: {
        'drama_id': drama, 'episodes': [{'episode': 'EP1', 'listed': True, 'bytes': 3}, {'episode': 'EP11', 'listed': False, 'bytes': 4}]})
    monkeypatch.setattr(originals, 'sign_original', lambda drama, episode, store=None, variant='subtitled': {
        'url': 'https://oss.invalid/private/' + episode, 'expires_in': 900})

    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals", auth=False)
    assert status == 401
    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals")
    payload = json.loads(body)
    assert payload['drama_id'] == '101606'
    assert payload['episodes'][1]['listed'] is False
    assert 'url' not in payload['episodes'][0]

    status, headers, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP11")
    header_map = {name.lower(): value for name, value in headers}
    assert status == 302
    assert header_map['location'] == 'https://oss.invalid/private/EP11'
    assert header_map['cache-control'] == 'no-store'
    assert header_map['referrer-policy'] == 'no-referrer'
    assert body == b''


def test_missing_original_is_404_and_disabled_fetch_stays_local(app, tmp_path, monkeypatch):
    headers = {
        'Authorization': 'Basic ' + base64.b64encode(('admin:' + app.password).encode()).decode(),
        'X-Exactcut-Request': '1',
    }
    connection = HTTPConnection(*app.server_address, timeout=5)
    connection.request('POST', '/api/batches/blank', '{}', headers)
    created = json.loads(connection.getresponse().read())
    connection.close()
    _draft(tmp_path, created['id'], '101606')

    def missing(drama, episode, store=None, variant='subtitled'):
        raise originals.OriginalsUnavailable(404, '源片不存在')

    real_sign = originals.sign_original
    monkeypatch.setattr(originals, 'sign_original', missing)
    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP9")
    assert status == 404
    assert '源片不存在' in json.loads(body)['error']

    monkeypatch.setattr(originals, 'connect', lambda: (_ for _ in ()).throw(AssertionError('connected')))
    monkeypatch.setattr(originals, 'sign_original', real_sign)
    monkeypatch.setenv('EXACTCUT_ENVIRONMENT', 'test')
    monkeypatch.delenv('EXACTCUT_ALLOW_MATERIAL_FETCH', raising=False)
    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP1")
    assert status == 400
    assert 'EXACTCUT_ALLOW_MATERIAL_FETCH' in json.loads(body)['error']


def test_query_drama_id_overrides_the_saved_draft(app, tmp_path, monkeypatch):
    headers = {
        'Authorization': 'Basic ' + base64.b64encode(('admin:' + app.password).encode()).decode(),
        'X-Exactcut-Request': '1',
    }
    connection = HTTPConnection(*app.server_address, timeout=5)
    connection.request('POST', '/api/batches/blank', '{}', headers)
    created = json.loads(connection.getresponse().read())
    connection.close()
    _draft(tmp_path, created['id'], '101050')

    def listed(drama):
        from exactcut.source_cache import check_drama
        check_drama(drama)
        return {'drama_id': drama, 'episodes': [{'episode': 'EP1', 'listed': True, 'bytes': 3}]}

    monkeypatch.setattr(originals, 'load_originals', listed)
    monkeypatch.setattr(originals, 'sign_original', lambda drama, episode, store=None, variant='subtitled': {
        'url': 'https://oss.invalid/' + drama + '/' + episode, 'expires_in': 900})

    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals?drama_id=101607")
    assert status == 200
    assert json.loads(body)['drama_id'] == '101607'
    status, headers, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP1?drama_id=101607")
    header_map = {name.lower(): value for name, value in headers}
    assert status == 302
    assert header_map['location'] == 'https://oss.invalid/101607/EP1'
    assert body == b''
    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals")
    assert json.loads(body)['drama_id'] == '101050'
    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals?drama_id=12")
    assert status == 400
    assert '无效剧号' in json.loads(body)['error']


def test_open_original_streams_and_rejects_failed_fetch(monkeypatch):
    opened = []

    class Remote:
        status = 200
        headers = {'Content-Length': '3'}

        def iter_bytes(self):
            yield b'xyz'

        def close(self):
            opened.append('close')

    monkeypatch.setattr(originals, 'sign_original', lambda drama, episode, store=None, variant='subtitled': {'url': 'https://oss.invalid/EP1', 'expires_in': 900})
    remote = originals.open_original('101606', 'EP1', getter=lambda url: opened.append(url) or Remote())
    assert b''.join(remote.iter_bytes()) == b'xyz'
    remote.close()
    assert opened == ['https://oss.invalid/EP1', 'close']

    class Failed:
        status = 403
        headers = {}

        def close(self):
            opened.append('failed-close')

    with pytest.raises(originals.OriginalsUnavailable, match='原片暂时下不了'):
        originals.open_original('101606', 'EP1', getter=lambda url: Failed())
    assert opened[-1] == 'failed-close'


def test_file_stream_returns_bytes_without_redirect(app, tmp_path, monkeypatch):
    headers = {
        'Authorization': 'Basic ' + base64.b64encode(('admin:' + app.password).encode()).decode(),
        'X-Exactcut-Request': '1',
    }
    connection = HTTPConnection(*app.server_address, timeout=5)
    connection.request('POST', '/api/batches/blank', '{}', headers)
    created = json.loads(connection.getresponse().read())
    connection.close()
    _draft(tmp_path, created['id'], '101606')

    class Remote:
        headers = {'Content-Length': '4', 'Content-Type': 'video/mp4'}

        def iter_bytes(self):
            yield b'abcd'

        def close(self):
            pass

    monkeypatch.setattr(originals, 'open_original', lambda drama, episode, store=None, variant='subtitled': Remote())
    status, response_headers, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP1/file")
    header_map = {name.lower(): value for name, value in response_headers}
    assert status == 200
    assert body == b'abcd'
    assert header_map['content-type'].startswith('video/mp4')
    assert header_map['cache-control'] == 'no-store'
    assert 'location' not in header_map

    status, _, body = call(app, 'GET', f"/api/batches/{created['id']}/originals/EP1/other")
    assert status == 400
    assert '无效集号' in json.loads(body)['error']


def test_recursive_listing_is_partitioned_once(monkeypatch, caplog):
    _enable(monkeypatch)
    root = originals.SOURCE_ROOT + '/101606/'
    files = [('EP01.mp4', 2), ('EP1.mp4', 3), ('EP002.mp4', 4), ('ep02.MP4', 5),
             ('a' * 32 + '/EP3.mp4', 3), ('video/EP3.mp4', 6), ('video/EP1.mp4', 7),
             ('video/EP2.mp4', 0), ('video/sub/EP4.mp4', 5), ('subtitle/en-US/EP03.SRT', 5),
             ('subtitle/en-US/title.txt', 5), ('subtitle/.workbuddy/EP1.srt', 2),
             ('subtitle/ar/EP1.srt', 1), ('subtitle/ar/EP01.srt', 2), ('subtitle/ar/EP2.srt', 0),
             ('subtitle/bad_lang/EP2.srt', 2), ('subtitle/ar/sub/EP2.srt', 5)]
    store = FakeStore(listings={('source', root): [(root + name, size) for name, size in files]})
    result = originals.load_originals('101606', store=store, listed={1})
    assert store.calls == [('keys', 'content', 'assets/101606/video/'), ('keys', 'source', root)]
    assert result['episodes'] == [{'episode': 'EP1', 'listed': True, 'bytes': 3},
                                  {'episode': 'EP2', 'listed': False, 'bytes': 5}]
    assert 'EP1' in caplog.text
    assert result['clean']['episodes'] == [{'episode': 'EP1', 'listed': True, 'bytes': 7},
                                           {'episode': 'EP3', 'listed': False, 'bytes': 6}]
    assert result['subtitles'] == [{'locale': 'ar', 'count': 1, 'episodes': ['EP1']},
                                   {'locale': 'en-US', 'count': 1, 'episodes': ['EP3']}]


def test_clean_sign_uses_real_key_and_never_falls_back(monkeypatch):
    from unittest.mock import Mock
    from exactcut.errors import ValidationError

    _enable(monkeypatch)
    root = originals.SOURCE_ROOT + '/101606/'
    key = root + 'video/EP01.MP4'
    store = FakeStore(heads={('source', key): True, ('source', root + 'EP2.mp4'): True},
                      listings={('source', root + 'video/'): [(key, 1)], ('source', root): [(key, 1)]})
    pair = originals.OssPair.__new__(originals.OssPair)
    bucket = Mock()
    pair.buckets = {'source': bucket}
    store.sign = pair.sign
    originals.sign_original('101606', 'EP1', variant='clean', store=store)
    bucket.sign_url.assert_called_once_with('GET', key, 900, slash_safe=True, params={
        'response-content-disposition': 'attachment; filename="101606_clean_EP1.mp4"'})
    with pytest.raises(originals.OriginalsUnavailable):
        originals.sign_original('101606', 'EP2', variant='clean', store=store)
    assert all(role == 'source' and path.startswith(root + 'video/') for _, role, path in store.calls)
    with pytest.raises(originals.OriginalsUnavailable):
        originals.sign_original('101606', 'EP1', store=store)
    with pytest.raises(ValidationError):
        originals.sign_original('101606', 'EP2', variant='other', store=store)


def test_clean_http_redirect_and_proxy(app, tmp_path, monkeypatch):
    from unittest.mock import Mock

    _enable(monkeypatch)
    batch = 'a' * 32
    folder = w.BATCHES / batch
    folder.mkdir(parents=True)
    (folder / 'draft.json').write_text(json.dumps({'draft': {'drama_id': '101606'}}))
    store = FakeStore(heads={('source', originals.SOURCE_ROOT + '/101606/video/EP1.mp4'): True})
    store.close = Mock()
    monkeypatch.setattr(originals, 'connect', lambda: store)
    remote = Mock(status=200, headers={'Content-Length': '3'})
    from requests.exceptions import ChunkedEncodingError

    def interrupted():
        yield b'a'
        raise ChunkedEncodingError('fixture')

    remote.iter_bytes.side_effect = interrupted
    resumed = Mock(status=206, headers={'Content-Range': 'bytes 1-2/3', 'Content-Length': '2'})
    resumed.iter_bytes.return_value = [b'bc']
    get = Mock(side_effect=[remote, resumed])
    monkeypatch.setattr(originals, '_get_stream', get)
    path = f'/api/batches/{batch}/originals/EP1'
    status, headers, _ = call(app, 'GET', path + '?variant=clean')
    assert status == 302 and dict(headers)['Location'].endswith('/101606_clean_EP1')
    status, _, body = call(app, 'GET', path + '/file?variant=clean')
    assert status == 200 and body == b'abc'
    from unittest.mock import call as mock_call
    url = dict(headers)['Location']
    assert get.call_args_list == [mock_call(url), mock_call(url, start=1)]
    assert store.close.call_count == 3
    assert call(app, 'GET', path + '?variant=other')[0] == 400


def test_subtitle_bundle_uses_listed_keys_and_preserves_raw_bytes(monkeypatch):
    import io
    import zipfile

    _enable(monkeypatch)
    prefix = originals.SOURCE_ROOT + '/101606/'
    raw = b'\xef\xbb\xbf1\r\n\xff\xfe\r\n'
    objects = {prefix + 'subtitle/zh-Hant-TW/ep01.SRT': raw,
               prefix + 'subtitle/zh-Hant-TW/EP3.srt': b'3', prefix + 'subtitle/ar/EP2.srt': b'ar'}
    items = [(key, len(value)) for key, value in objects.items()]
    store = FakeStore(listings={('source', prefix + 'subtitle/zh-Hant-TW/'): items[:2],
                                ('source', prefix + 'subtitle/'): items, ('source', prefix + 'subtitle/de-DE/'): []})
    store.get_bytes = lambda role, key: objects[key]
    bundle = originals.fetch_subtitles_bundle('101606', 'zh-Hant-TW,zh-Hant-TW', 'EP01,2-3,3', 'json', store=store)
    assert bundle['drama_id'] == '101606'
    assert [f['episode'] for f in bundle['files']] == ['EP1', 'EP3']
    assert bundle['files'][0] == {'episode': 'EP1', 'name': 'EP1.srt', 'locale': 'zh-Hant-TW',
                                  'bytes': len(raw), 'b64': base64.b64encode(raw).decode('ascii')}
    assert bundle['missing'] == [{'episode': 'EP2', 'locale': 'zh-Hant-TW'}]
    data = originals.fetch_subtitles_bundle('101606', 'zh-Hant-TW,ar', 'EP1,EP2', 'zip', store=store)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ['101606_srt/zh-Hant-TW/EP1.srt', '101606_srt/ar/EP2.srt']
        assert archive.read(archive.namelist()[0]) == raw
        assert all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist())
    for locale, episodes, fmt in [('../ar', '1', 'json'), ('de-DE', '1', 'json'), ('ar', '../1', 'zip'),
                                  ('ar', '3-1', 'json'), ('ar', '0', 'json'), ('ar', '1', 'txt')]:
        with pytest.raises(originals.ValidationError):
            originals.fetch_subtitles_bundle('101606', locale, episodes, fmt, store=store)


def test_bundle_limits_apply_before_get_and_to_actual_bytes(monkeypatch):
    from unittest.mock import Mock

    _enable(monkeypatch)
    prefix = originals.SOURCE_ROOT + '/101606/'
    locales = ['en', 'ja', 'ko', 'fr', 'de']
    items = [(f'{prefix}subtitle/{loc}/EP{i}.srt', 1) for loc in locales for i in range(1, 501)]
    store = FakeStore(listings={('source', prefix + 'subtitle/'): items,
                                ('source', prefix + 'subtitle/en/'): items})
    store.get_bytes = Mock(return_value=b'X' * (2 * 1024 * 1024))
    with pytest.raises(originals.ValidationError, match='2000'):
        originals.fetch_subtitles_bundle('101606', ','.join(locales), '1-500', store=store)
    items[:] = [(key, 2 * 1024 * 1024) for key, _ in items[:26]]
    with pytest.raises(originals.ValidationError, match='50'):
        originals.fetch_subtitles_bundle('101606', 'en', '1-26', store=store)
    items[0] = (items[0][0], 2 * 1024 * 1024 + 1)
    with pytest.raises(originals.ValidationError, match='2'):
        originals.fetch_subtitles_bundle('101606', 'en', '1', store=store)
    store.get_bytes.assert_not_called()
    items[:] = [(key, 1) for key, _ in items]
    with pytest.raises(originals.ValidationError, match='50'):
        originals.fetch_subtitles_bundle('101606', 'en', '1-26', store=store)


def test_oss_read_stops_at_limit_even_with_short_reads():
    from unittest.mock import Mock

    pair = originals.OssPair.__new__(originals.OssPair)
    bucket = Mock()
    pair.buckets = {'source': bucket}
    response = bucket.get_object.return_value
    response.read.side_effect = [b'aa', b'bb', b'c', b'never']
    with pytest.raises(originals.ValidationError):
        pair.get_bytes('source', 'key', max_bytes=4)
    assert response.read.call_count == 3
    response.resp.response.close.assert_called_once()
    response.read.side_effect = [b'aa', b'bb', b'']
    assert pair.get_bytes('source', 'key', max_bytes=4) == b'aabb'


def test_oss_listing_pages_and_pool_lifetime(monkeypatch):
    import oss2
    from unittest.mock import Mock

    _enable(monkeypatch)
    sessions = []

    def session(*, pool_size):
        assert pool_size == 12
        sessions.append(Mock())
        return sessions[-1]

    monkeypatch.setattr(oss2, 'Session', session)
    iterator = Mock(return_value=[])
    monkeypatch.setattr(oss2, 'ObjectIterator', iterator)
    monkeypatch.setattr(originals, 'credentials', lambda: {
        'ALIYUN_OSS_ACCESS_KEY_ID': 'fixture', 'ALIYUN_OSS_ACCESS_KEY_SECRET': 'fixture',
        'ALIYUN_OSS_BUCKET': 'content', 'ALIYUN_OSS_SOURCE_BUCKET': 'source',
        'ALIYUN_OSS_ENDPOINT': 'https://oss.invalid'})
    originals.load_originals('101606', listed=set())
    assert len(iterator.call_args_list) == 2
    assert all(call.kwargs['max_keys'] == 1000 for call in iterator.call_args_list)
    assert len(sessions) == 2
    for item in sessions:
        item.session.close.assert_called_once_with()


def test_failed_subtitle_read_releases_slots_and_only_owned_stores(monkeypatch):
    from unittest.mock import Mock

    _enable(monkeypatch)
    prefix = originals.SOURCE_ROOT + '/101606/subtitle/ar/'
    store = FakeStore(listings={('source', prefix): [(prefix + 'EP1.srt', 1)]})
    store.get_bytes = Mock(side_effect=originals.OriginalsUnavailable(502, '字幕暂时读不到'))
    store.close = Mock()
    monkeypatch.setattr(originals, 'connect', lambda: store)
    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(originals, '_SRT_SLOTS', gate)
    for injected in (store, None):
        with pytest.raises(originals.OriginalsUnavailable, match='字幕暂时读不到') as error:
            originals.fetch_subtitles_bundle('101606', 'ar', '1', store=injected)
        assert error.value.status == 502 and gate.acquire(blocking=False)
        gate.release()
        assert store.close.call_count == int(injected is None)
    with pytest.raises(originals.OriginalsUnavailable, match='源片不存在'):
        originals.sign_original('101606', 'EP3')
    assert store.close.call_count == 2


def test_clean_sign_skips_zero_length_canonical_and_fallback_objects(monkeypatch):
    from unittest.mock import Mock

    _enable(monkeypatch)
    prefix = originals.SOURCE_ROOT + '/101606/video/'
    pair = originals.OssPair.__new__(originals.OssPair)
    bucket = Mock()
    pair.buckets = {'source': bucket}
    sizes = {prefix + 'EP1.mp4': 0, prefix + 'EP01.mp4': 0, prefix + 'EP001.mp4': 10}
    bucket.head_object.side_effect = lambda key: Mock(content_length=sizes[key])
    pair.keys = lambda role, path: list(sizes.items())
    originals.sign_original('101606', 'EP1', store=pair, variant='clean')
    assert bucket.sign_url.call_args.args[1] == prefix + 'EP001.mp4'
    sizes[prefix + 'EP001.mp4'] = 0
    with pytest.raises(originals.OriginalsUnavailable) as error:
        originals.sign_original('101606', 'EP1', store=pair, variant='clean')
    assert error.value.status == 404
