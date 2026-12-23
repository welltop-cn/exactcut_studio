"""Development download adapter: existing OSS objects only, no remote writes."""
import importlib.util
import json
import os
import sys
from pathlib import Path

from .dialogue_subtitles import SRT_LOCALES
from .runtime import environment, require_material_fetch
from .source_cache import check_drama, check_episode, hub_script
from .util import load_env_file

_SOURCE_PREFIX = 'tb/tbl5wK7ykMP9ZNKb'
_SUPPORTED_LOCALES = frozenset(SRT_LOCALES.values())


def _load_store():
    load_env_file(Path(os.environ['EXACTCUT_DEV_FETCH_ENV']))
    spec = importlib.util.spec_from_file_location('dev_material_hub', hub_script())
    hub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hub)
    return hub.OssStore()


def _source_not_found(error):
    print(json.dumps({'status': 'error', 'code': 'source_not_found', 'error': error}, ensure_ascii=False))
    raise SystemExit(44)


def main():
    if environment() != 'development':
        raise RuntimeError('仅用于本地开发下载')
    require_material_fetch()
    args = sys.argv[1:]
    if args and args[0] == 'clean':
        drama, episode, destination = args[1:]
        check_drama(drama)
        check_episode(episode)
        store = _load_store()
        key = f'{_SOURCE_PREFIX}/{drama}/video/{episode}.mp4'
        if not store.exists(key, source=True):
            raise RuntimeError(f'{drama}/{episode} 无字幕原片在源桶中不存在；本地下载不会触发远端同步')
        store.download(key, Path(destination), source=True)
        return
    if args and args[0] == 'subtitle':
        drama, locale, episode, destination = args[1:]
        check_drama(drama)
        check_episode(episode)
        if locale not in _SUPPORTED_LOCALES:
            raise RuntimeError(f'不支持的字幕语种目录：{locale}')
        store = _load_store()
        key = f'{_SOURCE_PREFIX}/{drama}/subtitle/{locale}/{episode}.srt'
        meta = store.download_small(key, Path(destination), source=True)
        if meta is None:
            _source_not_found(f'{drama}/{episode} 缺少 {locale} 字幕文件')
        print(json.dumps({'status': 'ok', 'key': key, 'etag': meta['etag'], 'bytes': meta['bytes']}))
        return
    if args and args[0] == 'head-subtitle':
        drama, locale, episode = args[1:]
        check_drama(drama)
        check_episode(episode)
        if locale not in _SUPPORTED_LOCALES:
            raise RuntimeError(f'不支持的字幕语种目录：{locale}')
        store = _load_store()
        key = f'{_SOURCE_PREFIX}/{drama}/subtitle/{locale}/{episode}.srt'
        meta = store.head_meta(key, source=True)
        if meta is None:
            _source_not_found(f'{drama}/{episode} 缺少 {locale} 字幕文件')
        print(json.dumps({'status': 'ok', 'key': key, 'etag': meta['etag'], 'bytes': meta['bytes']}))
        return
    head_only = args[0] == 'head-episode'
    if head_only:
        drama, episode = args[1:]
    else:
        drama, episode, destination = args
    check_drama(drama)
    check_episode(episode)
    store = _load_store()
    key = f'assets/{drama}/video/{episode}.mp4'
    if store.head_meta(key) is None:
        key = f'{_SOURCE_PREFIX}/{drama}/{episode}.mp4'
        if store.head_meta(key, source=True) is None:
            _source_not_found(f'{drama}/{episode} 正片不存在')
        if not head_only:
            store.download(key, Path(destination), source=True)
    elif not head_only:
        store.download(key, Path(destination))


if __name__ == '__main__':
    main()
