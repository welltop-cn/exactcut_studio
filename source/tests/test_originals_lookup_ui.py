from test_clip_text_ui import page
import pytest

pytestmark = pytest.mark.ui


def pending_lookup(page):
    page.evaluate("clearTimeout(originalsLookupTimer);window.lookups=[];api=()=>new Promise((resolve,reject)=>lookups.push({resolve,reject}));scheduleOriginalsLookup(true)")


def test_available_catalog_enables_download_without_second_lookup(page):
    pending_lookup(page)
    assert page.locator('#originalsOpen').is_disabled()
    page.evaluate("lookups[0].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10},{episode:'EP2',listed:false,bytes:20}]})")
    page.wait_for_function("!document.querySelector('#originalsOpen').disabled")
    assert 'EP1–EP2' in page.locator('#originalsStatus').inner_text()
    page.locator('#originalsOpen').click()
    assert page.locator('[data-original-pick]').count() == 2
    assert page.evaluate('lookups.length') == 1


def test_empty_and_failed_catalog_are_distinct_and_retryable(page):
    pending_lookup(page)
    page.evaluate("lookups[0].resolve({drama_id:'101494',episodes:[]})")
    page.wait_for_function("originalsLookup.status==='missing'")
    assert page.locator('#originalsOpen').is_disabled()
    page.evaluate("scheduleOriginalsLookup(true);lookups[1].resolve({drama_id:'101494',episodes:[],notice:'源桶暂时读不到，列表只包含内容桶里的原片。'})")
    page.wait_for_function("originalsLookup.status==='error'")
    assert '没有' not in page.locator('#originalsStatus').inner_text()
    page.locator('#originalsLookupRetry').click()
    page.evaluate("lookups[2].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10}]})")
    page.wait_for_function("!document.querySelector('#originalsOpen').disabled")


def test_late_catalog_cannot_enable_another_drama(page):
    pending_lookup(page)
    page.locator('#meta-drama_id').fill('101606')
    page.evaluate("scheduleOriginalsLookup(true);lookups[1].resolve({drama_id:'101606',episodes:[]});lookups[0].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10}]})")
    page.wait_for_function("originalsLookup.status==='missing'")
    assert page.evaluate('originalsLookup.drama') == '101606'
    assert page.locator('#originalsOpen').is_disabled()


def test_incomplete_catalog_does_not_claim_episode_absence(page):
    pending_lookup(page)
    page.evaluate("current.draft.rows[0].clips=[{...blankClip(),episode:'2'}];lookups[0].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10}],notice:'源桶暂时读不到，列表只包含内容桶里的原片。'})")
    page.wait_for_function("originalsLookup.status==='ready'")
    assert '不在物料库' not in page.locator('#originalsStatus').inner_text()
    assert '源桶暂时读不到' in page.locator('#originalsStatus').inner_text()
    page.locator('#originalsOpen').click()
    assert '源桶暂时读不到' in page.locator('#originalsBox').inner_text()
    assert '该剧暂无无字幕视频' not in page.locator('#originalsBox').inner_text()


def test_missing_episode_warning_updates_with_draft(page):
    pending_lookup(page)
    page.evaluate("current.draft.rows[0].clips=[{...blankClip(),episode:'2'}];lookups[0].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10}]})")
    page.wait_for_function("originalsLookup.status==='ready'")
    assert 'EP2 不在物料库' in page.locator('#originalsStatus').inner_text()
    page.evaluate("current.draft.rows[0].clips[0].episode='1';changed()")
    assert '不在物料库' not in page.locator('#originalsStatus').inner_text()


def test_late_dialog_catalog_cannot_replace_new_project_list(page):
    pending_lookup(page)
    page.evaluate("loadOriginals(true);current.id='second';current.draft.drama_id='101606';renderEditor();document.querySelector('#originalsBox').innerHTML='new project'")
    page.evaluate("lookups[1].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10}]})")
    page.wait_for_timeout(50)
    assert page.locator('#originalsBox').inner_text() == 'new project'


def test_local_catalog_preserves_unknown_listing_status_through_cache_and_dialog(page):
    pending_lookup(page)
    page.evaluate("lookups[0].resolve({drama_id:'101494',episodes:[{episode:'EP1',listed:true,bytes:10},{episode:'EP2',listed:false,bytes:20},{episode:'EP3',listed:null,bytes:30}]})")
    page.wait_for_function("!document.querySelector('#originalsOpen').disabled")
    assert page.evaluate('originalsLookup.catalog.episodes.map(ep=>ep.listed)') == [True, False, None]
    assert page.locator('#originalsStatus').inner_text() == '有 3 集原片（EP1–EP3）'
    page.locator('#originalsOpen').click()
    rows = page.locator('.original-row')
    assert rows.count() == 3
    assert rows.nth(0).locator('.unlisted').count() == 0
    assert rows.nth(1).locator('.unlisted').inner_text() == '未上架'
    assert rows.nth(2).locator('.unlisted').count() == 0
    assert '上架状态未查询' not in page.locator('#originalsBox').inner_text()


def open_clean_catalog(page, locales=('en-US', 'ar'), *, embedded=True, clean=True):
    pending_lookup(page)
    catalog = {'drama_id': '101494', 'episodes': [{'episode': 'EP9', 'bytes': 3}] if embedded else [],
               'clean': {'episodes': [{'episode': 'EP1', 'bytes': 3}, {'episode': 'EP2', 'bytes': 3}] if clean else []},
               'subtitles': [{'locale': loc, 'episodes': ['EP1'], 'count': 1} for loc in locales]}
    page.evaluate('data=>lookups[0].resolve(data)', catalog)
    page.locator('#originalsOpen').click(timeout=2500)
    assert page.get_by_role('radio').count() == 2
    assert page.get_by_label('内嵌字幕视频').is_checked()
    if clean:
        page.get_by_label('无字幕视频+SRT').check()


def test_originals_modes_and_language_preferences(page):
    open_clean_catalog(page)
    assert page.locator('[data-original-pick]').count() == 2
    assert page.get_by_label('英语').is_checked()
    assert page.get_by_label('ar', exact=False).last.is_checked()
    assert '缺 1 集' in page.locator('#originalsBox').inner_text()
    page.get_by_label('英语').uncheck()
    page.get_by_label('内嵌字幕视频').check()
    assert page.locator('[data-original-pick="EP9"]').count() == 1
    assert not page.get_by_label('英语').is_visible()
    page.locator('#closeOriginals').click()
    open_clean_catalog(page, ('en-US', 'ja-JP'))
    assert not page.get_by_label('英语').is_checked() and page.get_by_label('日语').is_checked()
    page.get_by_role('button', name='清空', exact=True).click()
    assert not page.get_by_label('日语').is_checked()
    page.get_by_role('button', name='全选', exact=True).click()
    assert page.get_by_label('英语').is_checked()


def test_clean_availability_and_video_only_hint(page):
    open_clean_catalog(page, clean=False)
    assert page.get_by_label('无字幕视频+SRT').is_disabled()
    assert '该剧暂无无字幕视频与多语言 SRT' in page.locator('#originalsBox').inner_text()
    page.locator('#closeOriginals').click()
    page.evaluate("current.draft.rows[0].clips=[{...blankClip(),episode:'1'}]")
    open_clean_catalog(page, (), embedded=False)
    assert page.locator('#originalsLookup.missing').count() == 1
    assert '有 2 集原片（EP1–EP2）' in page.locator('#originalsStatus').inner_text()
    assert 'EP1 缺少英语字幕' in page.locator('#originalsStatus').inner_text()
    assert '该剧暂无多语言 SRT，仅下载无字幕视频' in page.locator('#originalsBox').inner_text()


def directory_download(page):
    page.evaluate('''async()=>{
      window.realApi=api;
      window.root=await navigator.storage.getDirectory();await writeOriginalsDir(root);
      window.fileAt=async path=>{const names=path.split('/'),name=names.pop();let dir=root;
        for(const part of names)dir=await dir.getDirectoryHandle(part);
        return Array.from(new Uint8Array(await (await (await dir.getFileHandle(name)).getFile()).arrayBuffer()))};
    }''')
    open_clean_catalog(page)
    page.evaluate('()=>{api=realApi}')
    assert page.get_by_text('仅下载字幕 (.zip)').count() == 0


@pytest.mark.parametrize('page', ['http://localhost/'], indirect=True)
def test_directory_srt_before_clean_video_and_single_episode_overwrite(page):
    from urllib.parse import parse_qs, urlsplit

    directory_download(page)
    calls = []

    def download(route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        if url.path.endswith('/subtitles'):
            languages = query['locales'][0]
            calls.append((languages, query['episodes'][0], query['format'][0]))
            missing = [{'locale': languages, 'episode': 'EP2'}] if ',' not in languages else []
            route.fulfill(json={'missing': missing, 'files': [{'episode': 'EP1', 'locale': lang, 'name': 'EP1.srt', 'bytes': 3,
                                          'b64': '/w0K' if ',' in languages else 'YWJj'}
                                         for lang in languages.split(',')]})
        else:
            calls.append((url.path.split('/')[-2], query.get('variant')))
            route.fulfill(body=b'vid')

    page.route('**/originals/**', download)
    page.locator('#originalsDownloadAll').click()
    page.wait_for_function('!originalsDownload.running&&!originalsDownload.choosingDirectory')
    assert calls == [('en-US', '1,2', 'json'), ('ar', '1,2', 'json'), ('EP1', ['clean']), ('EP2', ['clean'])]
    assert '缺失 2 个' in page.locator('[data-originals-progress]').inner_text()
    assert page.evaluate("fileAt('101494/subtitle/en-US/EP1.srt')") == [97, 98, 99]
    assert page.evaluate("fileAt('101494/video/EP2.mp4')") == list(b'vid')
    page.locator('[data-original-download="EP1"]').click()
    page.wait_for_function('!originalsDownload.running&&!originalsDownload.choosingDirectory')
    assert len(calls) == 5 and calls[-1] == ('en-US,ar', '1', 'json')
    assert page.evaluate("fileAt('101494/subtitle/ar/EP1.srt')") == [255, 13, 10]


@pytest.mark.parametrize('page', ['http://localhost/'], indirect=True)
@pytest.mark.parametrize('end', ['stop', 'switch', 'bad-size'])
def test_srt_abort_or_error_never_starts_video(page, end):
    directory_download(page)
    urls = []
    pending = []

    def pause(route):
        urls.append(route.request.url)
        pending.append(route)

    page.route('**/originals/**', pause)
    with page.expect_request('**/originals/subtitles?*', timeout=3000) as first:
        page.locator('#originalsDownloadAll').click()
    assert page.get_by_label('内嵌字幕视频').is_disabled()
    assert page.get_by_label('英语').is_disabled()
    assert '正在下载字幕' in page.locator('[data-originals-progress]').inner_text()
    if end == 'bad-size':
        pending[0].fulfill(json={'files': [{'locale': 'en-US', 'episode': 'EP1', 'name': 'EP1.srt',
                                            'b64': 'YWJj', 'bytes': 9}]})
    else:
        with page.expect_event('requestfailed', predicate=lambda req: req == first.value, timeout=3000):
            if end == 'stop':
                page.locator('#originalsStopInline').click()
            else:
                page.locator('#closeOriginals').click()
                page.evaluate("()=>{api=async()=>({...current,id:'second'});return openBatch('second')}")
    page.wait_for_function('!originalsDownload.running', timeout=3000)
    assert len(urls) == 1
    assert page.locator('#originalsDownloadAll').is_enabled()
    assert page.get_by_label('内嵌字幕视频').is_enabled()


def test_browser_fallback_subtitles_link_and_zip_before_video(page):
    from urllib.parse import parse_qs, urlsplit

    open_clean_catalog(page)
    page.locator('[data-original-pick="EP1"]').check()
    page.get_by_label('英语').uncheck()
    link = page.get_by_role('link', name='仅下载字幕 (.zip)')
    assert link.is_visible()
    pending = []
    page.route('**/originals/subtitles?*', lambda route: pending.append(route))
    for action in (link, page.locator('#originalsDownloadAll')):
        with page.expect_request('**/originals/subtitles?*', timeout=2500) as first:
            action.click()
        query = parse_qs(urlsplit(first.value.url).query)
        assert query == {'format': ['zip'], 'episodes': ['1'], 'locales': ['ar'], 'drama_id': ['101494']}
        assert first.value.resource_type == 'fetch'
        assert page.locator('iframe[src*="variant=clean"]').count() == 0
        with page.expect_download(timeout=2500) as saved:
            pending.pop().fulfill(body=b'PK-fixture', content_type='application/zip')
        assert saved.value.suggested_filename == '101494_srt.zip'
        assert saved.value.path().read_bytes() == b'PK-fixture'
    page.wait_for_function("document.querySelectorAll('iframe[src*=\"variant=clean\"]').length===2", timeout=3000)
    urls = [urlsplit(url) for url in page.locator('iframe[src*="/originals/"]').evaluate_all('els=>els.map(e=>e.src)')]
    assert [url.path.split('/')[-1] for url in urls] == ['EP1', 'EP2']


def test_single_locale_fallback_clear_and_video_only_download(page):
    open_clean_catalog(page)
    page.get_by_label('英语').uncheck()
    page.locator('#closeOriginals').click()
    open_clean_catalog(page, ('en-US',))
    assert page.get_by_label('英语').is_checked()
    page.get_by_role('button', name='清空', exact=True).click()
    page.get_by_label('内嵌字幕视频').check()
    page.get_by_label('无字幕视频+SRT').check()
    assert not page.get_by_label('英语').is_checked()
    assert not page.locator('#originalsChooseDir').is_visible()
    assert '同大小' not in page.locator('#originalsBox').inner_text()
    with page.expect_request('**/originals/EP1?*', timeout=2500) as video:
        page.locator('[data-original-download="EP1"]').click()
    assert 'variant=clean' in video.value.url
    assert page.locator('iframe[src*="/subtitles?"]').count() == 0


@pytest.mark.parametrize('status,message', [(404, '所选集暂无对应语种字幕'), (503, '字幕下载繁忙，请稍后重试')])
def test_browser_zip_errors_visible_and_do_not_start_video(page, status, message):
    open_clean_catalog(page)
    page.locator('[data-original-pick="EP1"]').check()
    page.route('**/originals/subtitles?*', lambda route: route.fulfill(status=status, json={'error': message}))
    with page.expect_response('**/originals/subtitles?*', timeout=2500):
        page.locator('#originalsZip' if status == 404 else '#originalsDownloadAll').click()
    page.wait_for_function('!originalsDownload.running', timeout=3000)
    assert message in page.locator('[data-originals-progress]').inner_text()
    assert page.locator('#originalsZip').is_visible()
    assert not page.locator('iframe[src*="variant=clean"]').count()


def test_browser_zip_busy_stop_and_empty_selection(page):
    open_clean_catalog(page)
    page.locator('[data-original-pick="EP1"]').check()
    pending = []
    page.route('**/originals/subtitles?*', lambda route: pending.append(route))
    with page.expect_request('**/originals/subtitles?*', timeout=2500) as first:
        page.evaluate("()=>{const zip=document.querySelector('#originalsZip');zip.click();zip.click()}")
    assert page.locator('#originalsDownloadAll').is_disabled()
    assert '正在下载字幕' in page.locator('[data-originals-progress]').inner_text()
    with page.expect_event('requestfailed', predicate=lambda req: req == first.value, timeout=2500):
        page.locator('#originalsStopInline').click()
    page.wait_for_function('!originalsDownload.running', timeout=2500)
    assert len(pending) == 1
    page.locator('[data-original-pick="EP1"]').uncheck()
    page.locator('[data-original-pick="EP2"]').check()
    page.locator('#originalsZip').click()
    assert '所选集暂无对应语种字幕' in page.locator('[data-originals-progress]').inner_text()
    with page.expect_request('**/originals/EP2?*', timeout=2500):
        page.locator('#originalsDownloadSelected').click()
    assert len(pending) == 1


def test_manual_language_clear_survives_switch_and_reopen(page):
    open_clean_catalog(page)
    for checkbox in page.locator('[data-original-language]').all():
        checkbox.uncheck()
    page.get_by_label('内嵌字幕视频').check()
    page.get_by_label('无字幕视频+SRT').check()
    assert not page.locator('[data-original-language]:checked').count()
    page.locator('#closeOriginals').click()
    page.locator('#originalsOpen').click()
    page.get_by_label('无字幕视频+SRT').check()
    assert not page.locator('[data-original-language]:checked').count()


def test_invalid_stored_language_list_defaults_to_all_and_can_be_updated(page):
    page.evaluate("localStorage.setItem('exactcut.originals.languages',JSON.stringify({unchecked:{}}))")
    open_clean_catalog(page)
    assert page.locator('[data-original-language]:checked').count() == 2
    page.get_by_label('英语').uncheck()
    page.get_by_label('内嵌字幕视频').check()
    page.get_by_label('无字幕视频+SRT').check()
    assert not page.get_by_label('英语').is_checked()


def test_union_counts_and_language_specific_missing_episodes(page):
    page.locator('#meta-drama_id').fill('101805')
    page.evaluate("""() => {
        clearTimeout(subtitleLangTimer);
        subtitleLangLookup={batchId:current.id,drama:'101805',status:'ready',languages:{de:{available:true}}};
        current.draft.rows[0].clips=['1','9'].map(episode=>({...blankClip(),episode}));
        paintSubtitleLanguages();
    }""")
    pending_lookup(page)
    rows = [{'episode': f'EP{i}', 'bytes': 3} for i in range(1, 31)]
    page.evaluate('data=>lookups[0].resolve(data)', {
        'drama_id': '101805', 'episodes': rows[8:21], 'clean': {'episodes': rows},
        'subtitles': [{'locale': 'en-US', 'episodes': ['EP1'], 'count': 1},
                      {'locale': 'de-DE', 'episodes': ['EP9'], 'count': 1}],
    })
    page.wait_for_function("originalsLookup.status==='ready'")
    status = page.locator('#originalsStatus')
    assert status.inner_text() == '有 30 集原片（EP1–EP30）'
    select = page.locator('#meta-subtitle_language')
    assert select.locator('option').count() == 8
    select.select_option('de')
    assert page.evaluate('missingDraftEpisodes()') == ['EP1']
    assert 'EP1 缺少德语字幕' in status.inner_text()
    select.select_option('en')
    page.evaluate("current.draft.rows[0].clips[0].episode='2';changed()")
    assert 'EP2 缺少英语字幕' in status.inner_text()
    page.locator('#originalsOpen').click()
    assert page.get_by_label('内嵌字幕视频（13 集）').is_checked()
    assert page.locator('[data-original-pick]').count() == 13
    page.get_by_label('无字幕视频+SRT（30 集）').check()
    assert page.locator('[data-original-pick]').count() == 30
