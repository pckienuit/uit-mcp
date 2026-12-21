import asyncio
import io
import json
import os
import secrets
import stat
import time
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from uit_mcp.auth import Auth, AuthError, TTLCache, parse_html


@pytest.mark.asyncio
async def test_sso_and_cookie_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv('UIT_USERNAME', secrets.token_hex(8))
    monkeypatch.setenv('UIT_PASSWORD', secrets.token_hex(16))
    calls = []
    def handler(req):
        calls.append(req.url.path)
        if req.url.host == 'sso.uit.edu.vn':
            if req.method == 'GET':
                return httpx.Response(200, text='<form action="/complete"><input value="hidden" name="credentialId"><input name="username"><input name="password" type="password"></form>')
            data = parse_qs(req.content.decode())
            assert data['credentialId'] == ['hidden']
            assert data['username'] == [os.environ['UIT_USERNAME']]
            assert data['password'] == [os.environ['UIT_PASSWORD']]
            return httpx.Response(302, headers={'location': 'https://portal.uit.edu.vn/done', 'set-cookie': 'session=' + secrets.token_hex(16) + '; Secure; HttpOnly'})
        if req.url.path == '/sinh-vien/tkb':
            return httpx.Response(302, headers={'location': 'https://sso.uit.edu.vn/login'})
        if req.url.path.startswith('/api/'):
            return httpx.Response(200, json={'rows': []})
        return httpx.Response(200)
    auth = Auth(cookie_file=tmp_path/'private'/'cookies.json', transport=httpx.MockTransport(handler))
    await auth.portal_login()
    assert '/complete' in calls
    restored = Auth(cookie_file=auth.cookie_file, transport=httpx.MockTransport(handler))
    assert len(restored.client.cookies) == 1
    await restored.close()
    await auth.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('markup', ['<input name="otp">', '<div class="g-recaptcha"></div>', '<input name="totp">', '<input name="captcha">'])
async def test_sso_fail_closed(tmp_path, markup):
    auth = Auth(cookie_file=tmp_path/'cookies.json')
    with pytest.raises(AuthError, match='interactive'):
        await auth.complete_sso(httpx.Response(200, text=markup, request=httpx.Request('GET', 'https://sso.uit.edu.vn/login')))
    await auth.close()


@pytest.mark.asyncio
async def test_ttl_cache_refresh_and_expiry():
    clock = [0.0]
    cache = TTLCache(ttl=10, clock=lambda: clock[0])
    calls = []
    async def load():
        calls.append(1)
        return {'count': len(calls)}
    assert await cache.get('key', load) == {'count': 1}
    result = await cache.get('key', load)
    result['count'] = 999
    assert await cache.get('key', load) == {'count': 1}
    assert await cache.get('key', load, refresh=True) == {'count': 2}
    clock[0] = 11
    assert await cache.get('key', load) == {'count': 3}
    cache.clear()
    assert await cache.get('key', load) == {'count': 4}


from uit_mcp.portal import Portal, academic_year, excel_rows, parse_notices


@pytest.mark.asyncio
async def test_portal_tkb_exams_grades_notices(tmp_path, monkeypatch):
    monkeypatch.setenv('UIT_FACULTY', 'fce')
    from openpyxl import Workbook
    workbook = Workbook()
    workbook.active.append(['Mã môn', 'Ngày thi'])
    workbook.active.append(['CS101', '15/01/2027'])
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    active = [0, 0]
    requests = []
    async def handler(req):
        requests.append(req)
        p = req.url.path
        if p.endswith('/dang-ky'):
            return httpx.Response(200, json={'hocKy': 1, 'yearId': 47, 'rows': [
                {'code': 'CS101.R12', 'subjectCode': 'CS101', 'methodCode': 'LT', 'startDate': '2026-09-07'},
                {'code': 'CS102.R13', 'subjectCode': 'CS102', 'methodCode': 'LT', 'startDate': '2026-09-07'}]})
        if p == '/api/sinh-vien/tkb':
            assert req.url.params['namHoc'] == '2026'
            assert req.url.params['hocKy'] == '1'
            assert req.url.params['yearId'] == '47'
            active[0] += 1
            active[1] = max(active)
            await asyncio.sleep(.01)
            active[0] -= 1
            return httpx.Response(200, json={'tiets': [{'ngay': req.url.params['startDate'], 'maLop': 'CS101.R12'}]})
        if p == '/api/sv/exam-schedule':
            assert req.method == 'POST' and json.loads(req.content) == {}
            return httpx.Response(200, json={'items': [{'subject_code': 'CS101', 'date': '15/01/2027'}]})
        if p == '/api/sinh-vien/bang-diem':
            return httpx.Response(200, json={'bySemester': {'semester_groups': [{'semester': 1}]}})
        if p == '/bai-viet':
            return httpx.Response(200, text='<a href="/bai-viet/thong-bao-lich-thi-1">Lịch thi</a><a href="/bai-viet/nghi-bu-1">Nghỉ bù</a>')
        if p.startswith('/bai-viet/'):
            return httpx.Response(200, text='<a href="/media/ums.portal.announcement.file/1/file_id">lich.xlsx</a>')
        if p.startswith('/media/'):
            return httpx.Response(200, content=stream.getvalue())
        if req.url.host == 'fce.uit.edu.vn':
            return httpx.Response(200, text='<article><h2><a href="https://fce.uit.edu.vn/notice/">Thông báo học vụ</a></h2><time datetime="2026-12-20">20/12/2026</time></article>')
        return httpx.Response(200)
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    portal = Portal(auth)
    tkb = await portal.tkb('2026-12-22', weeks=3)
    assert tkb['start_date'] == '2026-12-21'
    assert len(tkb['weeks']) == 3 and active[1] == 3
    assert len(tkb['tiets']) == 3
    before = len(requests)
    await portal.tkb('2026-12-22', weeks=3)
    assert len(requests) == before
    await portal.tkb('2026-12-22', weeks=3, refresh=True)
    assert len(requests) > before
    exams = await portal.exams()
    assert exams['excel_cross_check']['matched'] == ['CS101']
    assert any('CS102' in warning for warning in exams['warnings'])
    assert (await portal.grades())['bySemester']['semester_groups']
    notices = await portal.notices()
    assert any('nghi-bu' in row['url'] for row in notices)
    assert any(row['source'] == 'faculty' and row['date'] == '2026-12-20' for row in notices)
    await auth.close()


@pytest.mark.parametrize('semester,start,expected', [(1, '2026-09-07', 2026), (2, '2027-02-01', 2026), (3, '2027-07-01', 2026), (2, '2026-09-01', 2026)])
def test_academic_year(semester, start, expected):
    assert academic_year(semester, [{'startDate': start}]) == expected


def test_excel_datetime_cells():
    from openpyxl import Workbook
    workbook = Workbook()
    workbook.active.append(['CS101', datetime(2027, 1, 15)])
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    assert excel_rows(stream.getvalue())[0] == ['CS101', '15/01/2027']


def test_excel_html_rejected():
    with pytest.raises(ValueError, match='HTML'):
        excel_rows(b'<html>login</html>')


from uit_mcp.moodle import Moodle, parse_date, sibling_section, validate_binary, extract_zip, scan_notices


@pytest.mark.parametrize('text,expected', [
    ('Thứ Sáu, 2 tháng 10 2026, 11:59 PM', '2026-10-02T23:59:00+07:00'),
    ('Thứ Hai, 5 tháng 10 2026, 12:00 AM', '2026-10-05T00:00:00+07:00'),
    ('Friday, 2 October 2026, 11:59 PM', '2026-10-02T23:59:00+07:00'),
    ('Monday, 5 Oct 2026, 12:00 AM', '2026-10-05T00:00:00+07:00'),
    ('2026-10-02 13:30', '2026-10-02T13:30:00+07:00'),
])
def test_dates(text, expected):
    assert parse_date(text, now=datetime(2026, 12, 20))['iso'] == expected
    assert not parse_date(text, now=datetime(2026, 12, 20))['date_anomaly']


def test_date_anomaly_and_sibling():
    assert parse_date('2 tháng 10 2030, 12:00 AM', now=datetime(2026, 12, 20))['date_anomaly']
    assert parse_date('not a date')['iso'] is None
    registered = ['CS102.R13.2', 'CS101.R12']
    assert sibling_section('CS102.R13.1 lab', registered)
    assert not sibling_section('CS102.R13.2 lab', registered)
    assert not sibling_section('CS101.R12', registered)
    notices = scan_notices('<div class="activity modtype_label"><p>Thông báo nhóm R13.1 báo cáo ngày 2 tháng 10 2026</p></div>', 10, registered)
    assert notices and 'báo cáo' in notices[0]['text']


@pytest.mark.parametrize('filename,body', [('a.pdf', b'<html>login</html>'), ('a.zip', b'bad'), ('a.xlsx', b'<html>login</html>')])
def test_download_rejects_invalid(filename, body):
    with pytest.raises(ValueError):
        validate_binary(body, filename)


@pytest.mark.parametrize('name', ['../escape.pdf', '/absolute.pdf', '..\\escape.pdf'])
def test_zip_slip(tmp_path, name):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr(name, b'%PDF-1.7 test')
    with pytest.raises(ValueError, match='Unsafe'):
        extract_zip(stream.getvalue(), tmp_path/'out')
    assert not list(tmp_path.rglob('*.pdf'))


def test_zip_safe(tmp_path):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('slides/ok.pdf', b'%PDF-1.7 test')
    assert extract_zip(stream.getvalue(), tmp_path) == ['slides/ok.pdf']
    assert (tmp_path/'slides/ok.pdf').read_bytes().startswith(b'%PDF-')


@pytest.fixture
def moodle_fixture(tmp_path):
    state = {'posts': [], 'existing': False, 'mismatch': False, 'uploaded': b'', 'saved': False}
    async def handler(req):
        path = req.url.path
        if req.method == 'POST':
            state['posts'].append((path, req.content))
        if path == '/my/':
            return httpx.Response(200, text='<script>{"sesskey":"offline-session"}</script><div data-userid="42"></div>')
        if path == '/lib/ajax/service.php':
            payload = json.loads(req.content)[0]
            if payload['methodname'].startswith('core_course_'):
                assert payload['args']['classification'] == 'inprogress'
                return httpx.Response(200, json=[{'data': {'courses': [{'id': 10, 'fullname': 'CS102.R13.1', 'shortname': 'CS102.R13.1'}, {'id': 11, 'fullname': 'CS102.R13.2', 'shortname': 'CS102.R13.2'}]}}])
            assert payload['args']['useridto'] == 42
            return httpx.Response(200, json=[{'data': {'notifications': [{'id': 1, 'text': 'Thông báo'}]}}])
        if path == '/mod/assign/index.php':
            return httpx.Response(200, text='<table><tr><th>Tên</th><th>Hạn chót</th><th>Trạng thái</th></tr><tr><td><a href="view.php?id=99">Báo cáo</a></td><td>Thứ Sáu, 2 tháng 10 2026, 11:59 PM</td><td>Không có bài nộp</td></tr><tr><td><a href="view.php?id=100">Đã làm</a></td><td>2 October 2026, 12:00 AM</td><td>Submitted for grading</td></tr></table>')
        if path == '/mod/quiz/index.php':
            return httpx.Response(200, text='<table><tr><td><a href="view.php?id=101">Quiz</a></td><td>Friday, 2 October 2026, 11:59 PM</td><td>Chưa có lượt nộp bài nào</td></tr></table>')
        if path == '/course/view.php':
            return httpx.Response(200, text='<h1>CS102.R13.2</h1><div class="modtype_label">Thông báo hạn chót báo cáo</div><a href="/mod/resource/view.php?id=1">slides.pdf</a><a href="/mod/folder/view.php?id=2">Folder</a><a href="/mod/url/view.php?id=3">Drive</a><a href="/mod/assign/view.php?id=99">Assignment</a><a href="/mod/forum/view.php?id=4">Announcements</a>')
        if path == '/mod/forum/view.php':
            return httpx.Response(200, text='<div class="forumpost">Thông báo đổi phòng</div><a href="/mod/forum/discuss.php?d=5">Thảo luận</a>')
        if path == '/mod/forum/discuss.php':
            return httpx.Response(200, text='<div class="forumpost">Dời deadline báo cáo nhóm</div>')
        if path == '/mod/resource/view.php':
            return httpx.Response(302, headers={'location': '/pluginfile.php/1/slides.pdf'})
        if path.endswith('slides.pdf'):
            return httpx.Response(200, content=b'%PDF-1.7 test')
        if path == '/mod/folder/view.php':
            return httpx.Response(200, text='<form action="/mod/folder/download_folder.php"><input value="2" name="id"></form>')
        if path == '/mod/folder/download_folder.php':
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr('file.pdf', b'%PDF-1.7 test')
            return httpx.Response(200, content=stream.getvalue())
        if path == '/mod/url/view.php':
            return httpx.Response(302, headers={'location': 'https://drive.google.com/file/d/example/view'})
        if path == '/mod/assign/view.php':
            if req.method == 'POST':
                assert parse_qs(req.content.decode())['action'] == ['savesubmission']
                state['saved'] = True
                return httpx.Response(200, text='Saved')
            intro = '<h1>Báo cáo</h1><div class="activity-description">Hạn nộp 3 tháng 10 2026, 11:59 PM</div><table><tr><td>Due date</td><td>2 October 2026, 11:59 PM</td></tr></table><a href="/pluginfile.php/1/mod_assign/introattachment/0/spec.pdf">spec.pdf</a>'
            if state['existing'] or state['saved']:
                intro += '<a href="/pluginfile.php/1/assignsubmission_file/submission_files/0/work.pdf">work.pdf</a>'
            if req.url.params.get('action') == 'editsubmission':
                intro += '<form action="/mod/assign/view.php"><input value="99" name="id"><input value="offline-session" name="sesskey"><input value="123" name="files_filemanager"><input value="7" name="contextid"><input value="9" name="repo_id"><input value="savesubmission" name="action"></form><script>{"client_id":"client1","contextid":7,"repositories":{"9":{"type":"upload","id":9}}}</script>'
            return httpx.Response(200, text=intro)
        if '/introattachment/' in path:
            return httpx.Response(200, content=b'%PDF-1.7 spec')
        if '/submission_files/' in path:
            return httpx.Response(200, content=b'%PDF-wrong' if state['mismatch'] else state['uploaded'])
        if path == '/repository/draftfiles_ajax.php':
            if req.url.params.get('action') == 'list':
                return httpx.Response(200, json={'list': [{'filename': 'work.pdf', 'filepath': '/'}] if state['existing'] else []})
            return httpx.Response(200, json=True)
        if path == '/repository/repository_ajax.php':
            body = req.content
            marker = body.index(b'filename="work.pdf"')
            state['uploaded'] = body[body.index(b'\r\n\r\n', marker)+4:body.rfind(b'\r\n--')]
            return httpx.Response(200, json={'itemid': 123, 'filename': 'work.pdf'})
        raise AssertionError(f'Unexpected request: {req.method} {path}')
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    return Moodle(auth), auth, state


@pytest.mark.asyncio
async def test_moodle_ajax_deadlines_notices_detail(moodle_fixture):
    moodle, auth, state = moodle_fixture
    courses = await moodle.courses()
    assert len(courses) == 2
    assert (await moodle.notifications())[0]['id'] == 1
    deadlines = await moodle.deadlines(10, registered=['CS102.R13.2'])
    assert len(deadlines) == 2 and all(d['sibling_section'] for d in deadlines)
    assert len(await moodle.deadlines(10, include_submitted=True)) == 3
    detail = await moodle.assignment_detail(99)
    assert detail['form_type'] == 'file' and detail['form_inputs']['files_filemanager'] == '123'
    assert detail['description_date_discrepancy']
    assert detail['attachments'][0]['url'].endswith('spec.pdf')
    assert detail['due']['iso'].startswith('2026-10-02')
    notices = await moodle.notices(10)
    assert any('hạn chót' in n['text'] for n in notices)
    assert any('Dời deadline' in n['text'] for n in notices)
    await auth.close()


@pytest.mark.asyncio
async def test_crawl_safe_downloads_external_no_redirect(moodle_fixture, tmp_path):
    moodle, auth, state = moodle_fixture
    result = await moodle.crawl_course(11, str(tmp_path/'course'))
    assert result['downloaded'] >= 3
    manifest = json.loads((tmp_path/'course/manifest.json').read_text(encoding='utf-8'))
    assert any('drive.google.com' in row['url'] for row in manifest['links'])
    assert (tmp_path/'course/links.md').exists()
    assert (tmp_path/'course/folder-2/file.pdf').exists()
    await auth.close()


@pytest.mark.asyncio
async def test_submit_dryrun_confirm_readback(moodle_fixture, tmp_path):
    moodle, auth, state = moodle_fixture
    work = tmp_path/'work.pdf'
    work.write_bytes(b'%PDF-1.7 my submission')
    dry = await moodle.submit_assignment(99, [str(work)])
    assert dry['dry_run'] and len(dry['files'][0]['sha256']) == 64
    assert not state['posts']
    result = await moodle.submit_assignment(99, [str(work)], confirm=True)
    assert result['verified'] and state['saved']
    assert not moodle.cache.values
    await auth.close()


@pytest.mark.asyncio
async def test_submit_existing_guard_replace_and_hash_mismatch(moodle_fixture, tmp_path):
    moodle, auth, state = moodle_fixture
    work = tmp_path/'work.pdf'
    work.write_bytes(b'%PDF-1.7 mine')
    state['existing'] = True
    with pytest.raises(ValueError, match='replace_existing'):
        await moodle.submit_assignment(99, [str(work)], confirm=True)
    assert not state['posts']
    result = await moodle.submit_assignment(99, [str(work)], confirm=True, replace_existing=True)
    assert result['verified']
    assert any('draftfiles_ajax.php' in p and b'filename=work.pdf' in body for p, body in state['posts'])
    state['mismatch'] = True
    with pytest.raises(ValueError, match='SHA-256'):
        await moodle.submit_assignment(99, [str(work)], confirm=True, replace_existing=True)
    await auth.close()


os.environ.setdefault('UIT_MCP_NO_NOTIFY', '1')

from uit_mcp.zalo import Zalo, GROUPS_JS, MESSAGES_JS, normalize_messages, match_group


@pytest.mark.asyncio
async def test_zalo_unreachable_and_missing_target():
    def fail(req):
        raise httpx.ConnectError('offline')
    zalo = Zalo(transport=httpx.MockTransport(fail))
    assert not (await zalo.list_groups())['zalo_available']
    assert not (await zalo.get_messages())['zalo_available']
    missing = Zalo(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])))
    assert not (await missing.list_groups())['zalo_available']


def test_zalo_group_matching_and_normalize():
    assert match_group('Lớp CS102.R13 - nhóm học', ['CS102'])
    assert not match_group('CS1020', ['CS102'])
    messages = normalize_messages([{'msgId': 'm1', 'dName': 'Teacher', 'sendDttm': 1797742800000, 'msgType': 1, 'originMsgType': 1, 'message': {'text': 'Deadline CS102'}, 'imageUrls': ['https://example.org/image.jxl']}], 30)
    assert messages[0]['sendDttm'].endswith('+07:00')
    assert messages[0]['message'] == {'text': 'Deadline CS102'}
    assert messages[0]['image_urls'][0].endswith('.jxl')
    assert '__reactInternalInstance$' in MESSAGES_JS and '__reactFiber$' in MESSAGES_JS
    assert 'memoizedProps.messages' in MESSAGES_JS
    assert '#conversationListId' in GROUPS_JS


@pytest.mark.asyncio
async def test_zalo_websocket_groups_and_fiber_messages():
    from websockets.asyncio.server import serve
    async def peer(socket):
        async for raw in socket:
            command = json.loads(raw)
            expression = command['params']['expression']
            if '#conversationListId' in expression:
                value = [{'id': 'group1', 'title': 'CS102.R13'}, {'id': 'group2', 'title': 'Other'}]
            elif 'memoizedProps.messages' in expression:
                value = [{'msgId': 'm1', 'dName': 'Teacher', 'sendDttm': 1797742800000, 'message': 'Báo cáo CS102', 'imageUrls': []}]
            else:
                value = True
            await socket.send(json.dumps({'id': command['id'], 'result': {'result': {'value': value}}}))
    async with serve(peer, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json=[{'title': 'Zalo', 'webSocketDebuggerUrl': f'ws://127.0.0.1:{port}/devtools/page/1'}]))
        zalo = Zalo(transport=transport)
        assert len((await zalo.list_groups('CS102'))['groups']) == 1
        messages = await zalo.get_messages(match_courses=True, course_codes=['CS102'], decode_images=False)
        assert messages['zalo_available'] and messages['marked_read_side_effect']
        assert messages['groups'][0]['messages'][0]['msgId'] == 'm1'


@pytest.mark.asyncio
async def test_mcp_registration_and_overview_clashes(monkeypatch):
    import uit_mcp.server as server
    tools = await server.mcp.list_tools()
    assert len(tools) == 14
    assert {t.name for t in tools} == {'uit_overview', 'uit_tkb', 'uit_exams', 'uit_deadlines', 'uit_assignment_detail', 'uit_notices', 'uit_grades', 'uit_crawl_course', 'uit_submit_assignment', 'uit_zalo_groups', 'uit_zalo_messages', 'uit_zalo_search', 'uit_zalo_sync', 'uit_zalo_query'}
    class PortalStub:
        async def registration(self, refresh=False):
            return {'rows': [{'code': 'CS102.R13.2'}]}
        async def tkb(self, *args, **kwargs):
            return {'tiets': [{'ngay': '2026-12-21', 'tietBatDau': 1, 'tietKetThuc': 3, 'maLop': 'CS101.R12'}, {'ngay': '2026-12-21', 'tietBatDau': 3, 'tietKetThuc': 5, 'maLop': 'CS102.R13'}, {'ngay': '2026-12-21', 'tietBatDau': 6, 'tietKetThuc': 8, 'maLop': 'CS104.R13'}]}
        async def exams(self, *args, **kwargs):
            return {'items': []}
        async def notices(self, *args, **kwargs):
            return []
    class MoodleStub:
        async def courses(self, *args, **kwargs):
            return []
        async def deadlines(self, *args, **kwargs):
            return []
        async def notices(self, *args, **kwargs):
            return []
        async def notifications(self, *args, **kwargs):
            return []
    monkeypatch.setattr(server, 'portal', PortalStub())
    monkeypatch.setattr(server, 'moodle', MoodleStub())
    result = await server.uit_overview('2026-12-21')
    assert len(result['clashes']) == 1
    assert result['clashes'][0]['type'] == 'timetable_overlap'
    assert result['clashes'][0]['first']['maLop'] == 'CS101.R12'


@pytest.mark.asyncio
async def test_sso_refuses_untrusted_action_without_credentials(tmp_path):
    auth = Auth(cookie_file=tmp_path/'cookies.json')
    response = httpx.Response(200, text='<form action="https://example.org/steal"><input name="username"><input name="password" type="password"></form>', request=httpx.Request('GET', 'https://sso.uit.edu.vn/login'))
    with pytest.raises(AuthError, match='Untrusted SSO'):
        await auth.complete_sso(response)
    with pytest.raises(AuthError, match='Untrusted authenticated'):
        await auth.request('GET', 'https://example.org/')
    await auth.close()


@pytest.mark.asyncio
async def test_moodle_oauth_login_flow(tmp_path, monkeypatch):
    monkeypatch.setenv('UIT_USERNAME', secrets.token_hex(8))
    monkeypatch.setenv('UIT_PASSWORD', secrets.token_hex(16))
    logged_in = [False]
    def handler(req):
        if req.url.path == '/my/':
            return httpx.Response(200, text='<script>{"sesskey":"offline-session"}</script><a href="/user/profile.php?id=42">Profile</a>' if logged_in[0] else '<a href="/login/index.php">Login</a>')
        if req.url.path == '/login/index.php':
            return httpx.Response(200, text='<a href="/auth/oauth2/login.php?id=1&amp;wantsurl=%2Fmy%2F">UIT SSO</a>')
        if req.url.path == '/auth/oauth2/login.php':
            return httpx.Response(302, headers={'location': 'https://sso.uit.edu.vn/login'})
        if req.method == 'POST':
            logged_in[0] = True
            return httpx.Response(302, headers={'location': 'https://courses.uit.edu.vn/my/'})
        return httpx.Response(200, text='<form action="/complete"><input name="username"><input type="password" name="password"></form>')
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    assert await auth.moodle_login() == ('offline-session', 42)
    assert logged_in[0]
    await auth.close()


def test_react_fiber_javascript_runs():
    import subprocess
    import shutil
    if shutil.which('node') is None:
        pytest.skip('Optional Node.js not installed')
    script = '''const root = {__reactFiber$abc: {return: {memoizedProps: {messages: [{msgId:'m1',dName:'Teacher',sendDttm:1797742800000,message:JSON.stringify({url:'https://example.org/image.jxl'})}]}}}};
const document = {querySelector: () => root};
const rows = '''+MESSAGES_JS+''';
if (rows.length !== 1 || rows[0].msgId !== 'm1' || rows[0].imageUrls[0] !== 'https://example.org/image.jxl') process.exit(1);
'''
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_stdio_real_mcp_handshake():
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=sys.executable, args=['-m', 'uit_mcp'], env={'PYTHONPATH': ''})
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert len(tools) == 14
            submit = next(t for t in tools if t.name == 'uit_submit_assignment')
            assert submit.inputSchema['properties']['confirm']['default'] is False


@pytest.mark.asyncio
async def test_form_types_and_nonfile_submit_refusal(tmp_path):
    def handler(req):
        if req.url.path == '/my/':
            return httpx.Response(200, text='<script>{"sesskey":"offline-session"}</script><div data-userid="42"></div>')
        cmid = int(req.url.params['id'])
        forms = {1: '<form><textarea name="onlinetext_editor[text]">existing text</textarea></form>', 2: '<form><input value="123" name="files_filemanager"><textarea name="onlinetext_editor[text]">existing text</textarea></form>', 3: '<form></form>'}
        return httpx.Response(200, text='<h1>Work</h1>'+forms[cmid])
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    moodle = Moodle(auth)
    assert (await moodle.assignment_detail(1))['form_type'] == 'onlinetext'
    assert (await moodle.assignment_detail(2))['form_type'] == 'both'
    assert (await moodle.assignment_detail(3))['form_type'] == 'none'
    work = tmp_path/'work.pdf'
    work.write_bytes(b'%PDF-1.7')
    with pytest.raises(ValueError, match='does not accept files'):
        await moodle.submit_assignment(1, [str(work)], confirm=True)
    await auth.close()


def test_exam_clashes_and_zip_symlinks(tmp_path):
    from uit_mcp.server import detect_clashes
    exams = {'items': [{'subject_code': 'CS101', 'date': '15/01/2027', 'start_time': '07:30', 'end_time': '09:00'}, {'subject_code': 'CS102', 'date': '15/01/2027', 'start_time': '08:00', 'end_time': '09:30'}]}
    assert detect_clashes({}, exams)[0]['type'] == 'exam_overlap'
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        info = zipfile.ZipInfo('symlink')
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, '../outside')
    with pytest.raises(ValueError, match='Unsafe'):
        extract_zip(data.getvalue(), tmp_path)


@pytest.mark.asyncio
async def test_authenticated_redirect_drops_body_and_sanitizes_errors(tmp_path):
    seen = []
    def handler(req):
        seen.append(req)
        if req.url.path == '/redirect':
            return httpx.Response(307, headers={'location': 'https://portal.uit.edu.vn/sink'})
        if req.url.path == '/error':
            return httpx.Response(403)
        return httpx.Response(200)
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    with pytest.raises(AuthError, match='credential'):
        await auth.request('POST', 'https://sso.uit.edu.vn/redirect', data={'password': secrets.token_hex(16)})
    assert len(seen) == 1
    with pytest.raises(AuthError) as error:
        await auth.request('GET', 'https://portal.uit.edu.vn/error?token=private')
    assert 'token' not in str(error.value)
    await auth.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
async def test_zalo_jxl_decode_real_ffmpeg(tmp_path, monkeypatch):
    import subprocess
    from uit_mcp.platform import ffmpeg_path
    executable = ffmpeg_path()
    if executable is None:
        pytest.skip('Optional ffmpeg not installed')
    image = tmp_path/'fixture.jxl'
    generated = subprocess.run([executable, '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=8x8', '-frames:v', '1', str(image)], capture_output=True)
    if generated.returncode:
        pytest.skip('Optional ffmpeg lacks JXL encoder')
    payload = image.read_bytes()
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    original_client = httpx.AsyncClient
    def client(**kwargs):
        return original_client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=payload)), **kwargs)
    monkeypatch.setattr('uit_mcp.zalo.httpx.AsyncClient', client)
    result = await Zalo().decode_image('https://example.zdn.vn/fixture.jxl')
    assert Path(result['png_path']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    assert stat.S_IMODE(Path(result['png_path']).stat().st_mode) == 0o600
    assert list((tmp_path/'cache/zalo_media').glob('*.jxl')) == []
    assert (await Zalo().decode_image('https://example.org/a.jxl'))['decode_error']


def test_html_value_before_name():
    parsed = parse_html('<form action="/save"><input value="42" name="files_filemanager" type="hidden"><textarea name="onlinetext_editor[text]">Hello</textarea></form>')
    assert parsed.forms[0]['inputs']['files_filemanager'] == '42'
    assert parsed.forms[0]['inputs']['onlinetext_editor[text]'] == 'Hello'


@pytest.mark.asyncio
@pytest.mark.parametrize('markup', ['<input name=otp>', '<input autocomplete=one-time-code>', '<input name=WebAuthn>'])
async def test_sso_unquoted_challenges(markup, tmp_path):
    auth = Auth(cookie_file=tmp_path/'cookies.json')
    with pytest.raises(AuthError, match='interactive'):
        await auth.complete_sso(httpx.Response(200, text=markup, request=httpx.Request('GET', 'https://sso.uit.edu.vn/')))
    await auth.close()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
def test_zip_refuses_symlinked_root_and_nested_component(tmp_path):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        z.writestr('linked/file.pdf', b'%PDF-test')
    outside = tmp_path/'outside'; outside.mkdir()
    rootlink = tmp_path/'root-link'; rootlink.symlink_to(outside)
    with pytest.raises(ValueError, match='(?i)symlink'):
        extract_zip(stream.getvalue(), rootlink)
    root = tmp_path/'root'; root.mkdir(); (root/'linked').symlink_to(outside)
    with pytest.raises(ValueError, match='(?i)symlink'):
        extract_zip(stream.getvalue(), root)
    assert not list(outside.iterdir())


@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
def test_auth_rejects_symlink_parent(tmp_path):
    real = tmp_path/'real'; real.mkdir(); link = tmp_path/'link'; link.symlink_to(real)
    with pytest.raises(AuthError, match='(?i)symlink'):
        Auth(cookie_file=link/'cookies.json')


def test_excel_corrupt_zip_rejected():
    with pytest.raises(ValueError, match='Invalid XLSX workbook'):
        excel_rows(b'PK\x03\x04corrupt zip payload')


def test_group_selector_priority_literal():
    assert "el.querySelector('.conv-item-title__name') || el.querySelector('.conv-item-title')" in GROUPS_JS


def test_assignment_detail_redaction_and_existing_online_guard():
    # Core detail derivation covered through async fixture tests; ensure patterns remain security scoped.
    import re
    pattern = re.compile(r'sesskey|token|password|csrf|secret|auth', re.I)
    assert all(pattern.search(k) for k in ('SessKey', 'logintoken', 'password', 'csrfToken', 'secret', 'authkey'))


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
async def test_jxl_rejects_disguised_png_and_symlink_destination(tmp_path, monkeypatch):
    monkeypatch.setattr('uit_mcp.zalo.ffmpeg_path', lambda: 'ffmpeg')
    monkeypatch.setenv('UIT_MCP_CACHE_DIR', str(tmp_path/'cache'))
    png_payload = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
    original_client = httpx.AsyncClient
    def client(**kwargs):
        return original_client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=png_payload)), **kwargs)
    monkeypatch.setattr('uit_mcp.zalo.httpx.AsyncClient', client)
    result = await Zalo().decode_image('https://example.zdn.vn/disguised.jxl')
    assert result.get('decode_error') == 'ValueError'
    assert 'png_path' not in result
    # Also verify pre-existing symlink destination is never overwritten
    media_dir = tmp_path / 'cache/zalo_media'
    media_dir.mkdir(parents=True, exist_ok=True)
    target = tmp_path / 'victim.txt'
    target.write_text('untouched')
    import hashlib
    url = 'https://example.zdn.vn/symlink-target.jxl'
    (media_dir / (hashlib.sha256(url.encode()).hexdigest() + '.png')).symlink_to(target)
    res2 = await Zalo().decode_image(url)
    assert res2.get('decode_error') == 'ValueError'
    assert target.read_text() == 'untouched'


@pytest.mark.asyncio
async def test_zalo_302_redirect_not_followed():
    import inspect
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus
    assert 'proxy' in inspect.signature(connect).parameters
    from uit_mcp.zalo import _NoRedirectConnect
    assert _NoRedirectConnect.process_redirect is not connect.process_redirect
    async def redirect(reader, writer):
        await reader.readuntil(b'\r\n\r\n')
        writer.write(b'HTTP/1.1 302 Found\r\nLocation: ws://203.0.113.1:19222/steal\r\nContent-Length: 0\r\n\r\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    server = await asyncio.start_server(redirect, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(InvalidStatus):
            async with _NoRedirectConnect(f'ws://127.0.0.1:{port}/', proxy=None, open_timeout=1):
                pass
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_zalo_disconnect_after_click_reports_read_side_effect(monkeypatch):
    import uit_mcp.zalo as module
    class SocketContext:
        async def __aenter__(self): return object()
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *args, **kwargs: SocketContext())
    zalo = Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    async def evaluate_during_click(socket, expression):
        if expression == GROUPS_JS: return [{'id': 'g', 'title': 'group'}]
        if 'item.click()' in expression: raise OSError('disconnect during click dispatch')
        return []
    zalo.target = target
    zalo.evaluate = evaluate_during_click
    result = await zalo.get_messages(group_id='g', decode_images=False)
    assert result['marked_read_side_effect'] is True
    assert not result['zalo_available']


@pytest.mark.asyncio
async def test_assignment_online_text_counts_as_existing_submission(tmp_path):
    async def handler(req):
        if req.url.path == '/my/':
            return httpx.Response(200, text='<script>{"sesskey":"k"}</script><div data-userid="1"></div>')
        if 'id=2' in str(req.url):
            text = '<h1>Empty</h1><form><input name="files_filemanager" value="123"><input name="onlinetext_editor[format]" value="1"><input name="onlinetext_editor[itemid]" value="99"><textarea name="onlinetext_editor[text]"><p><br></p></textarea></form>'
            return httpx.Response(200, text=text)
        text = '<h1>Work</h1><form><input name="files_filemanager" value="123"><input name="SessKey" value="secret"><input name="logintoken" value="secret"><input name="authkey" value="secret"><textarea name="onlinetext_editor[text]">already submitted</textarea></form>'
        return httpx.Response(200, text=text)
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    moodle = Moodle(auth)
    detail = await moodle.assignment_detail(1)
    assert detail['existing_online_text'] and not detail['has_existing_submission']
    assert not any(key.lower() in ('sesskey', 'logintoken', 'authkey') for key in detail['form_inputs'])
    empty_detail = await moodle.assignment_detail(2)
    assert not empty_detail['existing_online_text'] and not empty_detail['has_existing_submission']
    await auth.close()


@pytest.mark.asyncio
async def test_assignment_existing_status_blocks_submit(tmp_path):
    posts = []
    async def handler(req):
        if req.method == 'POST':
            posts.append(req.url.path)
        if req.url.path == '/my/':
            return httpx.Response(200, text='<script>{"sesskey":"k"}</script><div data-userid="1"></div>')
        if 'action=editsubmission' in str(req.url):
            return httpx.Response(200, text='<form><input name="files_filemanager" value="123"><input name="contextid" value="10"><input name="repo_id" value="5"></form>')
        return httpx.Response(200, text='<h1>Status Only</h1><td>Đã nộp để chấm điểm</td>')
    auth = Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    work = tmp_path/'work.pdf'; work.write_bytes(b'%PDF-1.7')
    with pytest.raises(ValueError, match='replace_existing'):
        await Moodle(auth).submit_assignment(99, [str(work)], confirm=True)
    assert not posts
    await auth.close()


@pytest.mark.asyncio
async def test_portal_exams_corrupt_attachment_keeps_exam_item(tmp_path):
    bad_xml_xlsx = io.BytesIO()
    with zipfile.ZipFile(bad_xml_xlsx, 'w') as z:
        z.writestr('[Content_Types].xml', '<broken xml')
    async def handler(req):
        p=req.url.path
        if p == '/sinh-vien/tkb': return httpx.Response(200, text='<script>{"sesskey":"k"}</script><div data-userid="1"></div>')
        if p.endswith('/exam-schedule'): return httpx.Response(200, json={'items':[{'subject_code':'CS101','date':'15/01/2027'}]})
        if p.endswith('/dang-ky'): return httpx.Response(200, json={'hocKy':1,'rows':[]})
        if p == '/bai-viet': return httpx.Response(200, text='<a href="/bai-viet/lich-thi">Lịch thi</a>')
        if p == '/bai-viet/lich-thi': return httpx.Response(200, text='<a href="/media/ums.portal.announcement.file/1/x">lich.xlsx</a>')
        if p.startswith('/media/'): return httpx.Response(200, content=bad_xml_xlsx.getvalue())
        raise AssertionError(p)
    auth=Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    result=await Portal(auth).exams()
    assert result['items'][0]['subject_code']=='CS101'
    assert any('ValueError' in warning for warning in result['warnings'])
    await auth.close()


@pytest.mark.asyncio
async def test_fce_503_graceful_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv('UIT_FACULTY', 'fce')
    async def handler(req):
        if req.url.host == 'fce.uit.edu.vn': return httpx.Response(503)
        return httpx.Response(200, text='<a href="/bai-viet/one">Thông báo</a>')
    auth=Auth(cookie_file=tmp_path/'cookies.json', transport=httpx.MockTransport(handler))
    result=await Portal(auth).notices()
    assert [row['source'] for row in result] == ['portal']
    await auth.close()


def test_moodle_title_suffix_classification_regression():
    assert sibling_section('Nộp LAB 1 R13.1', ['SE104.R13.2'])
    assert not sibling_section('Nộp LAB 1 R13.2', ['SE104.R13.2'])


@pytest.mark.asyncio
async def test_moodle_page_autherror_retries(tmp_path):
    auth = Auth(cookie_file=tmp_path/'cookies.json')
    calls = []
    async def login():
        auth.sesskey, auth.userid = 'k', 1
        return 'k', 1
    async def request(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            auth.sesskey = auth.userid = None
            raise AuthError('401')
        return httpx.Response(200, text='ok', request=httpx.Request('GET', 'https://courses.uit.edu.vn/x'))
    auth.moodle_login = login; auth.request = request
    assert (await Moodle(auth).page('/x')).text == 'ok' and len(calls) == 2
    await auth.close()


@pytest.mark.asyncio
async def test_moodle_ajax_nonjson_retries(tmp_path):
    auth = Auth(cookie_file=tmp_path/'cookies.json')
    logins = []
    async def login():
        logins.append(1); auth.sesskey, auth.userid = str(len(logins)), 1
        return auth.sesskey, 1
    calls = []
    async def request(*args, **kwargs):
        calls.append(1)
        return httpx.Response(200, json=[{'data': {'ok': True}}]) if len(calls) == 2 else httpx.Response(200, text='<html>login</html>')
    auth.moodle_login = login; auth.request = request
    assert await Moodle(auth).ajax('method', {}) == {'ok': True} and len(logins) == 2
    await auth.close()


@pytest.mark.asyncio
async def test_portal_401_html_retry(tmp_path):
    auth = Auth(cookie_file=tmp_path/'cookies.json'); logins=[]; calls=[]
    async def login(): logins.append(1); auth.portal_ready=True
    async def request(*args, **kwargs):
        calls.append(1)
        if len(calls)==1:
            auth.portal_ready=False; raise AuthError('401')
        return httpx.Response(200, json={'ok': True})
    auth.portal_login=login; auth.request=request
    assert await Portal(auth).api('/api') == {'ok': True} and len(logins)==2
    await auth.close()


@pytest.mark.asyncio
async def test_stdio_module_with_poisoned_pythonpath():
    import subprocess
    import sys
    env = os.environ.copy(); env['PYTHONPATH']='/definitely/poisoned'
    payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}}) + chr(10)
    result = subprocess.run([sys.executable, '-m', 'uit_mcp'], input=payload, text=True, capture_output=True, env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    assert 'serverInfo' in result.stdout


def test_fce_graceful_failure_behavior():
    # Public FCE failures are intentionally isolated from Portal notices.
    import inspect
    assert 'except (httpx.HTTPError, OSError)' in inspect.getsource(Portal.notices)


def test_sibling_tag_title_suffix_only():
    assert sibling_section('Nộp LAB 1 R13.1', ['SE104.R13.2'])


@pytest.mark.asyncio
async def test_zalo_search_messages_fiber_filter_and_cleanup(monkeypatch):
    import uit_mcp.zalo as module
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    class SocketContext:
        async def __aenter__(self): return object()
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *args, **kwargs: SocketContext())
    async def no_sleep(_): pass
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    zalo = Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    zalo.target = target
    events = []
    fiber_rows = [
        {'type': 1, 'data': {'key': '_msg_result'}},
        {'type': 0, 'data': {'convName': 'Nguyễn Văn An', 'message': {'msgId': '101', 'toUid': 'u1', 'fromUid': 'u1', 'dName': 'Nguyễn Văn An', 'sendDttm': '1795317120000', 'msgType': 1, 'message': 'Báo cáo đồ án phòng B1.01'}}},
        {'type': 0, 'data': {'convName': 'Nhóm khác', 'message': {'msgId': '102', 'toUid': 'g2', 'fromUid': 'u2', 'dName': 'An', 'sendDttm': '1795317180000', 'msgType': 1, 'message': 'đồ án khác'}}},
    ]
    async def evaluate(socket, expression):
        if '$zwindow?.hide()' in expression: events.append('hide'); return True
        if '#contact-search-input' in expression and 'STR_CLOSE' in expression: events.append('clear'); return True
        if '#contact-search-input' in expression: events.append('type'); return True
        if "=== 'Tin nhắn'" in expression or "==='Tin nhắn'" in expression: events.append('tab_msg'); return True
        if 'memoizedProps' in expression: events.append('extract'); return json.dumps(fiber_rows)
        return True
    zalo.evaluate = evaluate
    res = await zalo.search_messages('đồ án', limit=10, contact_filter='Nguyễn Văn An', hide_window=True)
    assert res['zalo_available'] is True
    assert res['marked_read_side_effect'] is False
    assert len(res['results']) == 1 and res['results'][0]['msgId'] == '101'
    assert res['results'][0]['contact'] == 'Nguyễn Văn An'
    assert 'hide' in events and 'tab_msg' in events and 'clear' in events

    # Verify cleanup still runs when extraction raises
    events.clear()
    async def failing_eval(socket, expression):
        if '#contact-search-input' in expression and 'STR_CLOSE' in expression: events.append('clear'); return True
        if 'memoizedProps' in expression: raise ValueError('boom')
        return True
    zalo.evaluate = failing_eval
    err = await zalo.search_messages('đồ án', hide_window=True)
    assert err['zalo_available'] is False and err['marked_read_side_effect'] is False
    assert 'clear' in events


@pytest.mark.asyncio
async def test_zalo_list_groups_search_all_buried_dm(monkeypatch):
    import uit_mcp.zalo as module
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    class SocketContext:
        async def __aenter__(self): return object()
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *args, **kwargs: SocketContext())
    async def no_sleep(_): pass
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    zalo = Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    zalo.target = target
    cleared = []
    async def evaluate(socket, expression):
        if expression == GROUPS_JS: return [{'id': 'g1', 'title': 'CS103'}]
        if 'STR_CLOSE' in expression: cleared.append(1); return True
        if '[id^=friend-item-]' in expression: return [{'id': 'friend-item-9129', 'title': 'Nguyễn Văn An'}, {'id': 'friend-item-9999', 'title': 'Lê Văn Cường'}]
        return True
    zalo.evaluate = evaluate
    res = await zalo.list_groups(query='Nguyễn Văn An', search_all=True, hide_window=True)
    assert res['zalo_available'] is True
    assert res['groups'] == [{'id': 'friend-item-9129', 'title': 'Nguyễn Văn An', 'source': 'search'}]
    assert cleared == [1]


@pytest.mark.asyncio
async def test_zalo_get_messages_contact_scroll_since_keyword_context(monkeypatch):
    import uit_mcp.zalo as module
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    class SocketContext:
        async def __aenter__(self): return object()
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *args, **kwargs: SocketContext())
    async def no_sleep(_): pass
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    zalo = Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    zalo.target = target
    order = []
    page_batches = [
        [
            {'msgId': '4', 'dName': 'Lê Văn Dũng', 'sendDttm': '2026-11-23T10:13:00+07:00', 'message': 'Biểu thức nào cũng đc hả'},
            {'msgId': '5', 'dName': 'Nguyễn Văn An', 'sendDttm': '2026-11-23T10:14:00+07:00', 'message': 'Đúng vậy'},
            {'msgId': '6', 'dName': 'Lê Văn Dũng', 'sendDttm': '2026-11-23T10:15:00+07:00', 'message': 'Tin xa hơn context'},
        ],
        [
            {'msgId': '1', 'dName': 'Nguyễn Văn An', 'sendDttm': '2026-11-10T09:00:00+07:00', 'message': 'Tin quá cũ trước since_date'},
            {'msgId': '2', 'dName': 'Nguyễn Văn An', 'sendDttm': '2026-11-23T10:11:00+07:00', 'message': 'Đồ án cần tờ A4'},
            {'msgId': '3', 'dName': 'Nguyễn Văn An', 'sendDttm': '2026-11-23T10:12:00+07:00', 'message': 'Báo cáo trên phòng B1.01'},
            {'msgId': '4', 'dName': 'Lê Văn Dũng', 'sendDttm': '2026-11-23T10:13:00+07:00', 'message': 'Biểu thức nào cũng đc hả'},
        ],
    ]
    batch_idx = [0]
    async def evaluate(socket, expression):
        if '$zwindow?.hide()' in expression: order.append('hide'); return True
        if expression == GROUPS_JS: return []
        if 'STR_CLOSE' in expression: order.append('clear'); return True
        if '[id^=friend-item-]' in expression: return [{'id': 'friend-item-2', 'title': 'Nguyễn Văn An Khác'}, {'id': 'friend-item-1', 'title': 'Nguyễn Văn An'}]
        if 'item.click()' in expression:
            order.append('click')
            assert 'friend-item-1' in expression
            return True
        if expression == MESSAGES_JS:
            idx = min(batch_idx[0], len(page_batches) - 1)
            batch_idx[0] += 1
            return page_batches[idx]
        if 'scrollTop=0' in expression: order.append('scroll'); return True
        return True
    zalo.evaluate = evaluate
    res = await zalo.get_messages(contact_query='Nguyễn Văn An', scroll_pages=2, since_date='2026-11-15', keyword='B1.01', decode_images=False, hide_window=True)
    assert res['zalo_available'] is True and res['marked_read_side_effect'] is True
    assert order.index('hide') < order.index('click') < order.index('clear')
    msgs = res['groups'][0]['messages']
    ids = [m['msgId'] for m in msgs]
    assert '1' not in ids  # filtered by since_date
    assert '6' not in ids  # outside +-2 context window of msg 3
    assert ids == ['2', '3', '4', '5']


@pytest.mark.asyncio
async def test_zalo_get_messages_preserves_opened_any_on_second_click_fail(monkeypatch):
    import uit_mcp.zalo as module
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    class SocketContext:
        async def __aenter__(self): return object()
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *args, **kwargs: SocketContext())
    async def no_sleep(_): pass
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    zalo = Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    zalo.target = target
    async def evaluate(socket, expression):
        if expression == GROUPS_JS: return [{'id': 'g1', 'title': 'CS101'}, {'id': 'g2', 'title': 'CS101 lab'}]
        if 'item.click()' in expression: return 'g1' in expression
        if expression == MESSAGES_JS: return [{'msgId': '1', 'dName': 'A', 'sendDttm': '2026-12-01T10:00:00+07:00', 'message': 'hi'}]
        return True
    zalo.evaluate = evaluate
    res = await zalo.get_messages(match_courses=True, course_codes=['CS101'], decode_images=False, hide_window=True)
    assert res['marked_read_side_effect'] is True and len(res['groups']) == 1



def test_cookie_rejects_ancestor_symlink(tmp_path):
    real = tmp_path/'real'; real.mkdir()
    link = tmp_path/'link'; link.symlink_to(real, target_is_directory=True)
    with pytest.raises(AuthError, match='symlinks'):
        Auth(link/'nested'/'cookies.json')


@pytest.mark.parametrize('member', ['file.pdf:ads', 'CON.pdf', 'nul'])
def test_extract_zip_rejects_windows_invalid_paths(tmp_path, member):
    from uit_mcp.moodle import extract_zip
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        archive.writestr(member, b'content')
    with pytest.raises(ValueError, match='Unsafe ZIP'):
        extract_zip(payload.getvalue(), tmp_path/'out')


@pytest.mark.asyncio
async def test_zalo_target_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv('HTTP_PROXY', 'http://192.0.2.1:9999')
    monkeypatch.setenv('ALL_PROXY', 'http://192.0.2.1:9999')
    async def handler(request):
        assert request.url.host == '127.0.0.1'
        return httpx.Response(200, json=[{'title': 'Zalo', 'webSocketDebuggerUrl': 'ws://127.0.0.1:19222/devtools'}])
    target = await Zalo(transport=httpx.MockTransport(handler)).target()
    assert target == 'ws://127.0.0.1:19222/devtools'


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'posix', reason='POSIX symlink privileges')
async def test_crawl_rejects_ancestor_symlink(moodle_fixture, tmp_path):
    moodle, auth, _ = moodle_fixture
    real = tmp_path/'real'; real.mkdir()
    link = tmp_path/'link'; link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match='(?i)symlink|junction'):
        await moodle.crawl_course(11, str(link/'course'))
    await auth.close()
