"""List and sign private original-episode objects.

open_original streams one object to the caller. Nothing is copied or stored."""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import stat
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from urllib.parse import urlparse

from . import diagnostics as diag
from .dialogue_subtitles import SRT_LOCALES, SUBTITLE_LOCALES, SUBTITLE_LABELS
from .errors import ValidationError
from .runtime import CODE_ROOT, data_root, environment, protect_path, require_material_fetch, source_root
from .source_cache import check_drama, check_episode

CONTENT_ROOT = 'assets'
SOURCE_ROOT = 'tb/tbl5wK7ykMP9ZNKb'
SOURCE_BUCKET_DEFAULT = 'aigc-us02'
LINK_SECONDS = 900
MAX_SRT_BUNDLE_FILES = 2000
MAX_SRT_FILE_BYTES = 2 * 1024 * 1024
MAX_SRT_BUNDLE_BYTES = 50 * 1024 * 1024
SUBTITLE_LANG_CACHE_TTL = 60.0
LOCALE = re.compile(r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}')
FILE_NAME = re.compile(r'^EP0*([1-9]\d{0,2})\.mp4$', re.IGNORECASE)
SRT_NAME = re.compile(r'^EP0*([1-9]\d{0,2})\.srt$', re.IGNORECASE)
EPISODE_LABEL = re.compile(r'EP\s*0*([1-9]\d{0,2})', re.IGNORECASE)
_SRT_SLOTS = threading.Semaphore(4)
_SUBTITLE_LANG_LOCK = threading.Lock()
_SUBTITLE_LANG_CACHE: dict[str, tuple[float, dict]] = {}
_CREDENTIALS = (
    'ALIYUN_OSS_ACCESS_KEY_ID', 'ALIYUN_OSS_ACCESS_KEY_SECRET', 'ALIYUN_SECURITY_TOKEN',
    'ALIYUN_OSS_ENDPOINT', 'ALIYUN_OSS_BUCKET', 'ALIYUN_OSS_SOURCE_BUCKET',
    'METABASE_HOST', 'METABASE_USER', 'METABASE_PASSWORD',
)
_REQUIRED = (
    'ALIYUN_OSS_ACCESS_KEY_ID', 'ALIYUN_OSS_ACCESS_KEY_SECRET', 'ALIYUN_OSS_ENDPOINT',
    'ALIYUN_OSS_BUCKET', 'METABASE_HOST', 'METABASE_USER', 'METABASE_PASSWORD',
)


class OriginalsUnavailable(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def browser_endpoint(endpoint):
    raw = str(endpoint or '').strip()
    if '://' not in raw:
        raw = 'https://' + raw
    host = (urlparse(raw).hostname or '').lower()
    if host.endswith('.aliyuncs.com') and '-internal.' in host:
        host = host.replace('-internal.', '.', 1)
    if not host or host.endswith('.local') or 'internal' in host.split('.')[0]:
        raise OriginalsUnavailable(503, '原片下载需要公网 OSS Endpoint')
    return 'https://' + host


def _parse_env(path):
    file = Path(path)
    if not file.is_file():
        return {}
    owner = next((name for name in ('development', 'staging', 'production', 'test')
                  if file.name in {f'.env.{name}', f'{name}.env'}), None)
    if owner and owner != environment():
        return {}
    values = {}
    for raw in file.read_text(encoding='utf-8-sig').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        if line.startswith('export '):
            line = line[7:].strip()
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def credentials():
    values = {key: os.environ.get(key, '').strip() for key in _CREDENTIALS}
    if environment() == 'development':
        paths = []
        dev_env = os.environ.get('EXACTCUT_DEV_FETCH_ENV', '').strip()
        if dev_env:
            paths.append(dev_env)
        paths.append(CODE_ROOT / '.env')
        for path in paths:
            parsed = _parse_env(path)
            for key in _CREDENTIALS:
                if not values.get(key) and parsed.get(key):
                    values[key] = parsed[key]
    if not values.get('ALIYUN_OSS_SOURCE_BUCKET'):
        values['ALIYUN_OSS_SOURCE_BUCKET'] = SOURCE_BUCKET_DEFAULT
    if any(not values.get(key) for key in _REQUIRED):
        raise OriginalsUnavailable(503, '原片下载配置缺失')
    values['ALIYUN_OSS_ENDPOINT'] = browser_endpoint(values['ALIYUN_OSS_ENDPOINT'])
    return values


def _episode_number(name):
    match = FILE_NAME.fullmatch(name.rsplit('/', 1)[-1])
    if not match:
        return None
    number = int(match.group(1))
    return number if number <= 500 else None


def _choose(items, prefix, number_of=_episode_number):
    chosen = {}
    for key, size in items:
        if not key.startswith(prefix) or '/' in key[len(prefix):]:
            continue
        number = number_of(key)
        if number is None:
            continue
        if number in chosen:
            old = chosen[number][0]
            logging.getLogger(__name__).warning('EP%d 重复，优先最短文件名：%s, %s', number, old, key)
            if (len(old), old) <= (len(key), key):
                continue
        chosen[number] = (key, int(size))
    return chosen


def _source_files(items, prefix):
    embedded, clean, subtitles = [], [], {}
    for key, size in items:
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].split('/')
        if len(parts) == 1:
            embedded.append((key, size))
        elif size > 0 and len(parts) == 2 and parts[0] == 'video':
            clean.append((key, size))
        elif (size > 0 and len(parts) == 3 and parts[0] == 'subtitle'
              and LOCALE.fullmatch(parts[1]) and SRT_NAME.fullmatch(parts[2])):
            subtitles.setdefault(parts[1], []).append((key, size))
    subs = {loc: _choose(rows, f'{prefix}subtitle/{loc}/', _srt_episode_number)
            for loc, rows in subtitles.items()}
    return _choose(embedded, prefix), _choose(clean, prefix + 'video/'), subs


def _catalog(drama_id, embedded, clean, subtitles, listed=None):
    def rows(files):
        return [{'episode': f'EP{n}', 'listed': None if listed is None else n in listed, 'bytes': files[n][1]}
                for n in sorted(files)]

    return {'drama_id': drama_id, 'episodes': rows(embedded), 'clean': {'episodes': rows(clean)},
            'subtitles': [{'locale': loc, 'count': len(files), 'episodes': [f'EP{n}' for n in sorted(files)]}
                          for loc, files in sorted(subtitles.items()) if files]}


def _label_number(value):
    text = str(value or '').strip()
    if re.fullmatch(r'\d{1,3}', text):
        number = int(text)
    else:
        match = EPISODE_LABEL.search(text)
        if not match:
            return None
        number = int(match.group(1))
    return number if 1 <= number <= 500 else None


def shelf_sql(drama_id):
    series_id = int(drama_id)
    return f"""
SELECT trailer_ep, publish_at, order_num
FROM toc_episode
WHERE series_id = {series_id}
  AND deleted = 0
  AND hidden = 0
  AND publish_at <= NOW()
ORDER BY order_num ASC
"""


def fetch_listed(drama_id, *, query=None):
    rows = (query or metabase_query)(shelf_sql(drama_id))
    listed = set()
    for row in rows:
        number = _label_number(row.get('trailer_ep'))
        if number is not None:
            listed.add(number)
    return listed


def assemble(drama_id, content_items, source_items, listed, *, source_gap=False):
    content = _choose(content_items, f'{CONTENT_ROOT}/{drama_id}/video/')
    source, clean, subs = _source_files(source_items, f'{SOURCE_ROOT}/{drama_id}/')
    result = _catalog(drama_id, source | content, clean, subs, listed)
    if source_gap:
        result['notice'] = '源桶暂时读不到，列表只包含内容桶里的原片。'
    return result


def local_only():
    return environment() == 'development' and os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') != '1'


def _safe_directory(base, directory):
    cursor = base
    for part in directory.relative_to(base).parts:
        cursor /= part
        if cursor.is_symlink():
            return False
    protect_path(directory)
    return directory.is_dir()


def _local_index(base, directory, number_of=_episode_number):
    if not _safe_directory(base, directory):
        return {}
    items = []
    for path in directory.iterdir():
        try:
            info = path.lstat()
        except OSError:  # The cache may evict an episode during enumeration.
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > 0:
            items.append((str(path), info.st_size))
    return _choose(items, str(directory) + '/', number_of)


def _local_videos(drama_id, variant):
    base = source_root()
    if variant == 'clean':
        return _local_index(base, base / drama_id / 'clean')

    def embedded_number(key):
        episode = Path(key).stem
        try:
            check_episode(episode)
        except RuntimeError:
            return None
        return int(episode[2:]) if key.endswith('.mp4') else None

    data = data_root()
    fallback = _local_index(data, data / 'projects' / drama_id / 'source' / 'videos', embedded_number)
    return fallback | _local_index(base, base / drama_id, embedded_number)


def _local_subtitles(drama_id):
    base = source_root()
    directory = base / drama_id / 'subtitles'
    if not _safe_directory(base, directory):
        return {}
    return {path.name: _local_index(base, path, _srt_episode_number)
            for path in directory.iterdir() if LOCALE.fullmatch(path.name)}


def local_original(drama_id, episode, variant='subtitled'):
    check_drama(drama_id)
    check_episode(episode)
    _check_variant(variant)
    item = _local_videos(drama_id, variant).get(int(episode[2:]))
    if item is None:
        raise OriginalsUnavailable(404, '本地正片尚未就绪')
    return Path(item[0])


def _store_scope(store):
    return closing(connect()) if store is None else nullcontext(store)


def load_originals(drama_id, *, store=None, listed=None):
    if local_only():
        check_drama(drama_id)
        return _catalog(drama_id, _local_videos(drama_id, 'subtitled'), _local_videos(drama_id, 'clean'),
                        _local_subtitles(drama_id))
    require_material_fetch()
    check_drama(drama_id)
    if listed is None:
        listed = fetch_listed(drama_id)
    content_prefix = f'{CONTENT_ROOT}/{drama_id}/video/'
    source_prefix = f'{SOURCE_ROOT}/{drama_id}/'
    with _store_scope(store) as store:
        content_items = store.keys('content', content_prefix)
        source_gap = False
        try:
            source_items = store.keys('source', source_prefix)
        except OriginalsUnavailable:
            source_items = []
            source_gap = True
    return assemble(drama_id, content_items, source_items, listed, source_gap=source_gap)


def _check_variant(variant):
    if variant not in ('subtitled', 'clean'):
        raise ValidationError('无效原片类型')


def _locate(store, drama_id, number, variant='subtitled'):
    _check_variant(variant)
    source = f'{SOURCE_ROOT}/{drama_id}/'
    prefixes = [('source', source + 'video/')] if variant == 'clean' else [
        ('content', f'{CONTENT_ROOT}/{drama_id}/video/'), ('source', source)]
    for role, prefix in prefixes:
        key = f'{prefix}EP{number}.mp4'
        if store.head(role, key):
            return role, key
    for role, prefix in prefixes:
        try:
            items = store.keys(role, prefix)
            if variant == 'clean':
                items = [(key, size) for key, size in items if size > 0]
            found = _choose(items, prefix)
        except OriginalsUnavailable:
            continue
        if number in found and store.head(role, found[number][0]):
            return role, found[number][0]
    return None


def sign_original(drama_id, episode, *, store=None, variant='subtitled'):
    _check_variant(variant)
    require_material_fetch()
    check_drama(drama_id)
    check_episode(episode)
    with _store_scope(store) as store:
        found = _locate(store, drama_id, int(episode[2:]), variant)
        if found is None:
            raise OriginalsUnavailable(404, '源片不存在')
        role, key = found
        name = f'{drama_id}_clean_{episode}' if variant == 'clean' else episode
        return {'url': store.sign(role, key, name), 'expires_in': LINK_SECONDS}


def _check_srt_size(size, total):
    if size > MAX_SRT_FILE_BYTES:
        raise ValidationError('单个字幕文件不能超过 2 MiB')
    if total > MAX_SRT_BUNDLE_BYTES:
        raise ValidationError('字幕总大小不能超过 50 MiB，请分批下载')


def _read_srt(path):
    path = Path(path)
    if not _safe_directory(source_root(), path.parent) or path.is_symlink():
        raise ValidationError('无效字幕路径')
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as file:
            return file.read(MAX_SRT_FILE_BYTES + 1)
    except OSError as exc:
        raise OriginalsUnavailable(404, '本地字幕暂时读不到') from exc


def _requested_episodes(value):
    numbers = set()
    for token in value.split(','):
        match = re.fullmatch(r'(?:EP)?0*([1-9]\d{0,2})(?:-(?:EP)?0*([1-9]\d{0,2}))?', token.strip(), re.I)
        if not match:
            raise ValidationError('无效字幕集号')
        first, last = int(match[1]), int(match[2] or match[1])
        if first > last or last > 500:
            raise ValidationError('无效字幕集号范围')
        numbers.update(range(first, last + 1))
    return sorted(numbers)


def fetch_subtitles_bundle(drama_id, locales, episodes, fmt='json', *, store=None):
    check_drama(drama_id)
    if fmt not in ('json', 'zip'):
        raise ValidationError('无效字幕格式')
    locales = list(dict.fromkeys(loc.strip() for loc in locales.split(',')))
    if not all(LOCALE.fullmatch(loc) for loc in locales):
        raise ValidationError('无效字幕语种')
    numbers = _requested_episodes(episodes)
    if not _SRT_SLOTS.acquire(timeout=30):
        raise OriginalsUnavailable(503, '字幕下载繁忙，请稍后重试')
    try:
        if local_only():
            return _subtitle_bundle(drama_id, locales, numbers, fmt, None)
        require_material_fetch()
        with _store_scope(store) as store:
            return _subtitle_bundle(drama_id, locales, numbers, fmt, store)
    finally:
        _SRT_SLOTS.release()


def _subtitle_bundle(drama_id, locales, numbers, fmt, store):
    if store is None:
        subs = _local_subtitles(drama_id)
    else:
        prefix = f'{SOURCE_ROOT}/{drama_id}/'
        sub_prefix = f'{prefix}subtitle/{locales[0]}/' if len(locales) == 1 else f'{prefix}subtitle/'
        _, _, subs = _source_files(store.keys('source', sub_prefix), prefix)
    tasks, missing = [], []
    listed_bytes = 0
    for loc in locales:
        if not subs.get(loc):
            raise ValidationError('该剧没有所选字幕语种')
        for n in numbers:
            if n in subs[loc]:
                if len(tasks) >= MAX_SRT_BUNDLE_FILES:
                    raise ValidationError('字幕文件不能超过 2000 个，请分批下载')
                key, size = subs[loc][n]
                listed_bytes += size
                _check_srt_size(size, listed_bytes)
                tasks.append((loc, f'EP{n}', key))
            else:
                missing.append({'locale': loc, 'episode': f'EP{n}'})

    def read(task):
        loc, episode, key = task
        raw = store.get_bytes('source', key) if store is not None else _read_srt(key)
        return loc, episode, raw

    files = []
    if tasks:
        # Limit outstanding results even if object sizes changed after listing.
        workers = min(12, len(tasks))
        total = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(tasks), workers):
                for loc, episode, raw in pool.map(read, tasks[start:start + workers]):
                    total += len(raw)
                    _check_srt_size(len(raw), total)
                    files.append((loc, episode, raw))
    if fmt == 'zip':
        if not files:
            raise OriginalsUnavailable(404, '所选集暂无对应语种字幕')
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as archive:
            for loc, episode, raw in files:
                archive.writestr(f'{drama_id}_srt/{loc}/{episode}.srt', raw)
        return output.getvalue()
    return {'drama_id': drama_id, 'missing': missing, 'files': [
        {'locale': loc, 'episode': episode, 'name': episode + '.srt', 'bytes': len(raw),
         'b64': base64.b64encode(raw).decode('ascii')} for loc, episode, raw in files]}


class _Remote:
    def __init__(self, response):
        self._response = response
        self.status = response.status_code
        self.headers = response.headers

    def iter_bytes(self):
        return self._response.iter_content(chunk_size=256 * 1024)

    def close(self):
        self._response.close()


def _get_stream(url, start=0):
    import requests
    session = requests.Session()
    session.trust_env = False
    # Content-Length and Range offsets must describe the bytes we forward.
    headers = {'Accept-Encoding': 'identity'}
    if start:
        headers['Range'] = f'bytes={start}-'
    try:
        response = session.get(url, stream=True, timeout=(20, 300), headers=headers)
    except requests.RequestException as exc:
        raise OriginalsUnavailable(502, '原片暂时下不了') from exc
    return _Remote(response)


def open_original(drama_id, episode, *, store=None, getter=None, start=0, variant='subtitled'):
    """Open the object, optionally continuing from ``start`` bytes already delivered."""
    signed = sign_original(drama_id, episode, store=store, variant=variant)
    diag.bind(upstream_url=diag.redact_url(signed['url']))
    get = getter or _get_stream
    remote = get(signed['url'], start=start) if start else get(signed['url'])
    expected = 206 if start else 200
    if remote.status != expected:
        remote.close()
        raise OriginalsUnavailable(502, '原片暂时下不了')
    if str(remote.headers.get('Content-Encoding') or '').strip().lower() not in ('', 'identity'):
        remote.close()
        raise OriginalsUnavailable(502, '原片暂时无法下载，请稍后重试')
    return remote


def validate_resume(remote, start, *, length=None, etag=None):
    """Reject a different byte range or object before forwarding its body."""
    known_length = length is not None and str(length).isdigit()
    if start == 0 and remote.status == 200:
        valid = not known_length or remote.headers.get('Content-Length') == str(length)
    else:
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+|\*)', str(remote.headers.get('Content-Range', '')))
        valid = remote.status == 206 and match is not None
        if valid:
            first, last = int(match[1]), int(match[2])
            total = None if match[3] == '*' else int(match[3])
            valid = first == start and last >= first and (total is None or last == total - 1)
            if known_length:
                valid = valid and total == int(length)
            remaining = remote.headers.get('Content-Length')
            if remaining is not None:
                valid = valid and str(remaining).isdigit() and int(remaining) == last - first + 1
    if etag:
        valid = valid and not etag.startswith('W/') and remote.headers.get('ETag') == etag
    if not valid:
        remote.close()
        raise OriginalsUnavailable(502, '原片续传响应不一致，请重新下载')


def metabase_query(sql):
    import requests
    values = credentials()
    session = requests.Session()
    session.trust_env = False
    try:
        login = session.post(
            values['METABASE_HOST'].rstrip('/') + '/api/session',
            json={'username': values['METABASE_USER'], 'password': values['METABASE_PASSWORD']},
            timeout=20,
        )
        token = login.json().get('id') if login.ok else None
        if not token:
            raise OriginalsUnavailable(503, '上架状态暂时读不到')
        response = session.post(
            values['METABASE_HOST'].rstrip('/') + '/api/dataset',
            headers={'X-Metabase-Session': token},
            json={'database': 2, 'type': 'native', 'native': {'query': sql}},
            timeout=60,
        )
        payload = response.json() if response.ok else {}
    except OriginalsUnavailable:
        raise
    except Exception as exc:
        raise OriginalsUnavailable(503, '上架状态暂时读不到') from exc
    if not response.ok or payload.get('error'):
        raise OriginalsUnavailable(503, '上架状态暂时读不到')
    data = payload.get('data') or {}
    columns = [item.get('name') for item in data.get('cols') or []]
    return [dict(zip(columns, row)) for row in data.get('rows') or []]


class OssPair:
    """Read-only access to original metadata, signed URLs and bounded subtitle bytes."""

    def __init__(self, values):
        import oss2
        token = values.get('ALIYUN_SECURITY_TOKEN') or ''
        auth = oss2.StsAuth(values['ALIYUN_OSS_ACCESS_KEY_ID'], values['ALIYUN_OSS_ACCESS_KEY_SECRET'], token) if token else oss2.Auth(
            values['ALIYUN_OSS_ACCESS_KEY_ID'], values['ALIYUN_OSS_ACCESS_KEY_SECRET'])
        endpoint = values['ALIYUN_OSS_ENDPOINT']
        self.buckets = {
            'content': oss2.Bucket(auth, endpoint, values['ALIYUN_OSS_BUCKET'], session=oss2.Session(pool_size=12), connect_timeout=30),
            'source': oss2.Bucket(auth, endpoint, values['ALIYUN_OSS_SOURCE_BUCKET'], session=oss2.Session(pool_size=12), connect_timeout=30),
        }
        for bucket in self.buckets.values():
            bucket.session.session.trust_env = False

    def close(self):
        for bucket in self.buckets.values():
            bucket.session.session.close()

    def head(self, role, key):
        import oss2
        try:
            meta = self.buckets[role].head_object(key)
            if role == 'source' and '/video/' in key:
                return (meta.content_length or 0) > 0
            return True
        except oss2.exceptions.OssError as exc:
            if getattr(exc, 'status', None) == 404:
                return False
            raise OriginalsUnavailable(503, '原片暂时无法确认') from exc

    def keys(self, role, prefix):
        import oss2
        try:
            found = []
            for item in oss2.ObjectIterator(self.buckets[role], prefix=prefix, max_keys=1000):
                if not item.key.endswith('/'):
                    found.append((item.key, int(item.size)))
            return found
        except Exception as exc:
            raise OriginalsUnavailable(503, '原片列表暂时读不到') from exc

    def get_bytes(self, role, key, max_bytes=MAX_SRT_FILE_BYTES):
        if not 0 <= max_bytes <= MAX_SRT_FILE_BYTES:
            raise ValidationError('无效字幕读取上限')
        try:
            result = self.buckets[role].get_object(key)
            try:
                data = bytearray()
                while chunk := result.read(min(65536, max_bytes + 1 - len(data))):
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise ValidationError('单个字幕文件不能超过 2 MiB')
                return bytes(data)
            finally:
                result.resp.response.close()
        except ValidationError:
            raise
        except Exception as exc:
            raise OriginalsUnavailable(502, '字幕暂时读不到') from exc

    def sign(self, role, key, episode):
        disposition = f'attachment; filename="{episode}.mp4"'
        return self.buckets[role].sign_url(
            'GET', key, LINK_SECONDS,
            params={'response-content-disposition': disposition},
            slash_safe=True,
        )


def connect():
    return OssPair(credentials())


def _srt_episode_number(name):
    match = SRT_NAME.fullmatch(name.rsplit('/', 1)[-1])
    if not match:
        return None
    number = int(match.group(1))
    return number if number <= 500 else None


def _oss_source_credentials():
    keys = (
        'ALIYUN_OSS_ACCESS_KEY_ID', 'ALIYUN_OSS_ACCESS_KEY_SECRET',
        'ALIYUN_SECURITY_TOKEN', 'ALIYUN_OSS_ENDPOINT', 'ALIYUN_OSS_SOURCE_BUCKET',
    )
    values = {key: os.environ.get(key, '').strip() for key in keys}
    if environment() == 'development':
        paths = []
        dev_env = os.environ.get('EXACTCUT_DEV_FETCH_ENV', '').strip()
        if dev_env:
            paths.append(dev_env)
        paths.append(CODE_ROOT / '.env')
        for path in paths:
            parsed = _parse_env(path)
            for key in keys:
                if not values.get(key) and parsed.get(key):
                    values[key] = parsed[key]
    if not values.get('ALIYUN_OSS_SOURCE_BUCKET'):
        values['ALIYUN_OSS_SOURCE_BUCKET'] = SOURCE_BUCKET_DEFAULT
    required = ('ALIYUN_OSS_ACCESS_KEY_ID', 'ALIYUN_OSS_ACCESS_KEY_SECRET', 'ALIYUN_OSS_ENDPOINT')
    if any(not values.get(key) for key in required):
        raise OriginalsUnavailable(503, '阿里云字幕查询配置缺失')
    endpoint = values['ALIYUN_OSS_ENDPOINT']
    if '://' not in endpoint:
        endpoint = 'https://' + endpoint
    values['ALIYUN_OSS_ENDPOINT'] = endpoint
    return values


class _SourceBucketReader:
    """Read-only source-bucket prefix lister for subtitle availability checks."""

    def __init__(self, values):
        import oss2
        token = values.get('ALIYUN_SECURITY_TOKEN') or ''
        auth = (oss2.StsAuth(values['ALIYUN_OSS_ACCESS_KEY_ID'], values['ALIYUN_OSS_ACCESS_KEY_SECRET'], token)
                if token else oss2.Auth(values['ALIYUN_OSS_ACCESS_KEY_ID'], values['ALIYUN_OSS_ACCESS_KEY_SECRET']))
        self.bucket = oss2.Bucket(auth, values['ALIYUN_OSS_ENDPOINT'], values['ALIYUN_OSS_SOURCE_BUCKET'], connect_timeout=15)
        self.bucket.session.session.trust_env = False

    def keys(self, role, prefix):
        import oss2
        if role != 'source':
            raise ValueError(f'Unsupported bucket role: {role}')
        try:
            found = []
            for item in oss2.ObjectIterator(self.bucket, prefix=prefix, max_keys=1000):
                if not item.key.endswith('/'):
                    found.append((item.key, int(item.size)))
            return found
        except Exception as exc:
            raise OriginalsUnavailable(503, '阿里云字幕目录暂时读不到') from exc


def _safe_dir_episodes(base: Path, directory: Path, pattern: str, matcher) -> set[int]:
    cursor = directory
    while cursor != base:
        if cursor.is_symlink():
            return set()
        cursor = cursor.parent
    protect_path(directory)
    if not directory.is_dir():
        return set()
    found: set[int] = set()
    for path in directory.glob(pattern):
        number = matcher(path.name)
        if number is None:
            continue
        if not path.is_symlink() and path.is_file() and path.stat().st_size > 0:
            found.add(number)
    return found


def _local_clean_and_subtitles(drama_id: str) -> tuple[set[int], dict[str, set[int]]]:
    base = source_root()
    clean = _safe_dir_episodes(base, base / drama_id / 'clean', 'EP*.mp4', _episode_number)
    subs = {
        code: _safe_dir_episodes(base, base / drama_id / 'subtitles' / locale, 'EP*.srt', _srt_episode_number)
        for code, locale in SRT_LOCALES.items()
    }
    return clean, subs


def clear_subtitle_language_cache() -> None:
    with _SUBTITLE_LANG_LOCK:
        _SUBTITLE_LANG_CACHE.clear()


SUBTITLE_LANG_REFRESH_MIN_INTERVAL = 5.0


def subtitle_languages(drama_id: str, *, store=None, refresh: bool = False) -> dict:
    """Return available subtitle languages for a drama from OSS and/or local cache.

    A localized language is considered available ONLY when there is at least one
    episode having BOTH clean video AND that language's SRT (non-empty episode intersection).
    """
    import copy
    check_drama(drama_id)
    local_clean, local_subs = _local_clean_and_subtitles(drama_id)
    fetch_enabled = os.environ.get('EXACTCUT_ALLOW_MATERIAL_FETCH') == '1'

    def _lang_entry(code: str, label: str, clean_eps: set[int], sub_eps: set[int], *, scope_prefix: str = '该剧') -> dict:
        paired = clean_eps & sub_eps
        avail = bool(paired)
        if avail:
            reason = ''
        elif not clean_eps:
            reason = f'{scope_prefix}暂无无字幕原片'
        elif not sub_eps:
            reason = f'{scope_prefix}暂无{label}字幕'
        else:
            reason = f'{scope_prefix}无字幕原片与{label}字幕集号不匹配'
        return {
            'code': code,
            'label': label,
            'available': avail,
            'clean_count': len(clean_eps),
            'subtitle_count': len(paired),
            'raw_subtitle_count': len(sub_eps),
            'paired_count': len(paired),
            'reason': reason,
        }

    if store is None and not fetch_enabled:
        languages = [{'code': 'en', 'label': SUBTITLE_LABELS['en'], 'available': True, 'reason': ''}]
        for code in SUBTITLE_LOCALES:
            label = SUBTITLE_LABELS[code]
            languages.append(_lang_entry(code, label, local_clean, local_subs[code], scope_prefix='本地'))
        return {
            'drama_id': drama_id,
            'checked': True,
            'source': 'local',
            'clean_count': len(local_clean),
            'languages': languages,
        }

    now = time.monotonic()
    if store is None:
        with _SUBTITLE_LANG_LOCK:
            cached = _SUBTITLE_LANG_CACHE.get(drama_id)
            if cached:
                age = now - cached[0]
                if (not refresh and age < SUBTITLE_LANG_CACHE_TTL) or (refresh and age < SUBTITLE_LANG_REFRESH_MIN_INTERVAL):
                    return copy.deepcopy(cached[1])

    try:
        try:
            reader = store or _SourceBucketReader(_oss_source_credentials())
        except OriginalsUnavailable:
            raise
        except Exception as exc:
            raise OriginalsUnavailable(503, '阿里云字幕目录暂时读不到') from exc
        clean_items = reader.keys('source', f'{SOURCE_ROOT}/{drama_id}/video/')
        oss_clean = {n for key, size in clean_items if size > 0 and (n := _episode_number(key)) is not None}
        clean_all = oss_clean | local_clean
        languages = [{'code': 'en', 'label': SUBTITLE_LABELS['en'], 'available': True, 'reason': ''}]
        prefix = f'{SOURCE_ROOT}/{drama_id}/'
        _, _, subtitles = _source_files(reader.keys('source', prefix + 'subtitle/'), prefix)
        for code, locale in SUBTITLE_LOCALES.items():
            label = SUBTITLE_LABELS[code]
            oss_subs = set(subtitles.get(locale, {}))
            sub_all = oss_subs | local_subs[code]
            entry = _lang_entry(code, label, clean_all, sub_all, scope_prefix='该剧')
            entry['oss_paired_count'] = len(oss_clean & oss_subs)
            entry['local_paired_count'] = len(local_clean & local_subs[code])
            languages.append(entry)
        result = {
            'drama_id': drama_id,
            'checked': True,
            'source': 'oss',
            'clean_count': len(clean_all),
            'oss_clean_count': len(oss_clean),
            'local_clean_count': len(local_clean),
            'languages': languages,
        }
        if store is None:
            with _SUBTITLE_LANG_LOCK:
                if len(_SUBTITLE_LANG_CACHE) >= 256:
                    _SUBTITLE_LANG_CACHE.clear()
                _SUBTITLE_LANG_CACHE[drama_id] = (now, copy.deepcopy(result))
        return result
    except OriginalsUnavailable as exc:
        languages = [{'code': 'en', 'label': SUBTITLE_LABELS['en'], 'available': True, 'reason': ''}]
        for code in SUBTITLE_LOCALES:
            label = SUBTITLE_LABELS[code]
            local_paired = local_clean & local_subs[code]
            local_ready = bool(local_paired)
            languages.append({
                'code': code, 'label': label,
                'available': True if local_ready else None,
                'clean_count': len(local_clean), 'subtitle_count': len(local_paired),
                'raw_subtitle_count': len(local_subs[code]), 'paired_count': len(local_paired),
                'reason': '' if local_ready else str(exc),
            })
        return {
            'drama_id': drama_id,
            'checked': False,
            'source': 'unavailable',
            'clean_count': len(local_clean),
            'notice': str(exc),
            'languages': languages,
        }
