import os
import stat

import pytest

from uit_mcp.auth import AuthError


def test_private_database_and_fold(tmp_path):
    from uit_mcp.zalo_graph import ZaloGraph, fold_vi
    graph = ZaloGraph(tmp_path/'private'/'index.db')
    assert fold_vi('  ĐỒ Án  điện tử\n') == 'do an dien tu'
    assert fold_vi('đ Đ Bình') == 'd d binh'
    assert graph.stats()['messages'] == 0


@pytest.mark.parametrize('parent', [False, True])
@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
def test_reject_symlinks(tmp_path, parent):
    from uit_mcp.zalo_graph import ZaloGraph
    real = tmp_path/'real'
    real.mkdir()
    victim = real/'index.db'
    victim.write_text('untouched')
    link = tmp_path/'link'
    link.symlink_to(real if parent else victim)
    with pytest.raises(ValueError, match='(?i)symlink'):
        ZaloGraph(link/'index.db' if parent else link)
    assert victim.read_text() == 'untouched'


ROWS = [
    {'subjectCode': 'CS101', 'subjectName': 'Các thiết bị và mạch điện tử', 'code': 'CS101.R12', 'lecturer': 'TS. Trần Văn Bình', 'slots': [{'room': 'B1.01'}]},
    {'subjectCode': 'SE104', 'subjectName': 'Thiết kế hệ thống nhúng', 'code': 'SE104.R13', 'lecturer': 'ThS. Lê Văn Cường', 'slots': [{'room': 'B1.02'}]},
    {'subjectCode': 'CS103', 'subjectName': 'Điện toán đám mây', 'code': 'CS103.R11', 'lecturer': '', 'slots': []},
]


def msg(id, text, stamp='2026-11-23T10:00:00+07:00', sender='Nguyễn Văn An'):
    return {'msgId': id, 'dName': sender, 'sendDttm': stamp, 'message': text}


@pytest.fixture
def graph(tmp_path):
    from uit_mcp.zalo_graph import ZaloGraph
    result = ZaloGraph(tmp_path/'graph'/'index.db')
    result.seed_from_portal(ROWS)
    return result


def test_portal_nodes_aliases_edges(graph):
    import json
    with graph._db() as db:
        nodes = {r['id']: dict(r) for r in db.execute('SELECT * FROM nodes')}
        edges = {tuple(r) for r in db.execute('SELECT src,dst,rel FROM edges')}
    assert {'course:CS101', 'course:SE104', 'course:CS103', 'lecturer:tran-van-binh', 'room:B1.01'} <= nodes.keys()
    assert {'thiet bi', 'mach dien tu'} <= set(json.loads(nodes['course:CS101']['aliases']))
    assert 'nhung' in json.loads(nodes['course:SE104']['aliases'])
    assert 'cloud' in json.loads(nodes['course:CS103']['aliases'])
    assert {'tran van binh', 'binh', 'thay binh', 'co binh'} <= set(json.loads(nodes['lecturer:tran-van-binh']['aliases']))
    assert ('lecturer:tran-van-binh', 'course:CS101', 'teaches') in edges
    assert ('course:CS101', 'room:B1.01', 'meets_in') in edges
    graph.seed_from_portal(ROWS)
    assert graph.stats()['nodes'] == len(nodes)


def test_episode_chunking_and_idempotency(graph):
    from datetime import datetime, timedelta
    base = datetime.fromisoformat('2026-11-23T10:00:00+07:00')
    messages = [msg(str(i), {'text': 'CS101_BaoCao.zip', 'title': 'báo cáo', 'description': 'lab 04'}, (base+timedelta(seconds=i)).isoformat()) for i in range(26)]
    messages += [msg('late', 'nhúng phòng B1.01 deadline giấy a4', (base+timedelta(minutes=30)).isoformat())]
    assert graph.ingest_conversation('g', 'các thiết bị', list(reversed(messages)))['new_messages'] == 27
    assert graph.stats()['episodes'] == 3
    with graph._db() as db:
        rows = db.execute('SELECT * FROM episodes ORDER BY start_ts,id').fetchall()
        assert [r['msg_count'] for r in rows] == [25, 1, 1]
        assert 'CS101' in rows[0]['course_codes'] and 'SE104' in rows[-1]['course_codes']
        assert all(s in rows[-1]['entities'] for s in ('B1.01', 'deadline', 'giay a4'))
        conv = db.execute('SELECT * FROM conversations').fetchone()
        assert conv['last_msg_id'] == 'late' and conv['msg_count'] == 27
        assert db.execute('SELECT count(*) FROM episodes_fts').fetchone()[0] == 3
    assert graph.ingest_conversation('g', 'các thiết bị', messages)['new_messages'] == 0
    assert graph.stats()['messages'] == 27 and graph.stats()['episodes'] == 3
    assert graph.last_msg_ids() == {'g': 'late'}


def test_attachment_code_boundaries_and_graph_refresh(graph):
    import json
    graph.ingest_conversation('other', 'SE104', [msg('other', 'nhúng', sender='Nguyễn Văn An')])
    graph.ingest_conversation('g', 'G', [msg('file', 'CS101_BaoCao.zip CS1010')])
    with graph._db() as db:
        assert json.loads(db.execute("SELECT course_codes FROM episodes WHERE conv_id='g'").fetchone()[0]) == ['CS101']
        assert db.execute("SELECT 1 FROM edges WHERE src='person:nguyen-van-an' AND dst='course:CS101' AND rel='discusses_course'").fetchone()
    graph.ingest_conversation('g', 'G', [msg('file', 'changed')])
    with graph._db() as db:
        assert not db.execute("SELECT 1 FROM edges WHERE src='person:nguyen-van-an' AND dst='course:CS101' AND rel='discusses_course'").fetchone()
        assert db.execute("SELECT 1 FROM edges WHERE src='person:nguyen-van-an' AND dst='course:SE104' AND rel='discusses_course'").fetchone()
    assert not graph.query('CS101_BaoCao.zip')['results']


def test_private_sidecars_and_connection_settings(graph):
    import sqlite3
    with graph._db() as db:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        db.execute("INSERT INTO meta VALUES('test', 'private')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO edges(src,dst,rel) VALUES('missing','missing','test')")


@pytest.mark.parametrize('suffix', ['-wal', '-shm', '-journal'])
@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
def test_reject_symlink_sidecar(tmp_path, suffix):
    from uit_mcp.zalo_graph import ZaloGraph
    target = tmp_path/'victim'
    target.write_text('untouched')
    (tmp_path/('index.db'+suffix)).symlink_to(target)
    with pytest.raises(ValueError, match='(?i)symlink'):
        ZaloGraph(tmp_path/'index.db')
    assert target.read_text() == 'untouched'


def test_ingest_atomic_on_invalid_message(graph):
    graph.ingest_conversation('g', 'CS101', [msg('ok', 'before')])
    before = graph.stats()
    with pytest.raises(ValueError):
        graph.ingest_conversation('g', 'CS101', [msg('new', 'valid'), msg('bad', 'invalid', 'not-a-date')])
    assert graph.stats() == before


@pytest.fixture
def scenario(graph):
    graph.ingest_conversation('g', 'các thiết bị', [msg('g1', 'Lab 04 cần báo cáo')], kind='group')
    graph.ingest_conversation('DM_An', 'Nguyễn Văn An', [
        msg('d1', 'Đồ Án lý thuyết cần tờ giấy A4', '2026-11-16T10:00:00+07:00'),
        msg('d2', 'thầy đưa ra yêu cầu báo cáo phòng B1.01, thầy sẽ hỏi sâu', '2026-11-23T10:00:00+07:00'),
        msg('d3', 'môn nhúng có thi cuối kì kh', '2026-12-18T10:00:00+07:00'),
        msg('d4', 'chưa biết', '2026-12-18T10:01:00+07:00', 'Lê Văn Dũng'),
    ], kind='dm')
    return graph


def test_two_hop_retrieval_without_lecturer_in_dm(scenario):
    import time
    q = 'hôm trước tôi hỏi Nguyễn Văn An về yêu cầu của thầy Bình, cậu ấy đã trả lời gì'
    start = time.perf_counter()
    result = scenario.query(q)
    assert time.perf_counter()-start < 0.1
    top = result['results'][0]
    assert top['conv_id'] == 'DM_An'
    assert top['start_iso'][:10] in ('2026-11-16', '2026-11-23')
    assert any('CS101' in reason for reason in top['why_matched'])
    assert any('teaches' in path and 'CS101' in path for path in result['graph_expansions'])
    assert {'lecturer', 'person'} <= {n['kind'] for n in result['matched_nodes']}
    assert top['messages'][0]['msgId'] in ('d1', 'd2')
    assert result['index_stats']['messages'] == 5


def test_safe_fts_and_filters(scenario):
    assert isinstance(scenario.query('B1.01: (test) OR * "quote" -foo')['results'], list)
    result = scenario.query('Nguyễn Văn An', conv_filter='nGuYeN vAn An', since_date='2026-12-01')
    assert len(result['results']) == 1
    assert result['results'][0]['start_iso'].startswith('2026-12-18')
    assert scenario.query('Nguyễn Văn An', conv_filter='nonexistent')['results'] == []
    assert scenario.query('Nguyễn Văn An', since_date='2027-01-01')['results'] == []
    assert scenario.query('tôi giúp với')['results'] == []
    assert scenario.query('nhúng')['results'][0]['messages'][0]['msgId'] == 'd3'
    with pytest.raises(ValueError): scenario.query('Nguyễn Văn An', limit=0)
    with pytest.raises(ValueError): scenario.query('Nguyễn Văn An', since_date='not-a-date')


def test_graph_candidate_without_fts_match(scenario):
    scenario.ingest_conversation('indirect', 'CS101', [msg('ind', 'được rồi', sender='An')])
    result = scenario.query('thầy Bình')
    assert any(r['conv_id'] == 'indirect' for r in result['results'])


@pytest.fixture
def fake_zalo(monkeypatch):
    import uit_mcp.zalo as module
    events = []
    class SocketContext:
        async def __aenter__(self): events.append('connect'); return object()
        async def __aexit__(self, *args): events.append('disconnect')
    monkeypatch.setattr(module, '_NoRedirectConnect', lambda *a, **kw: SocketContext())
    async def no_sleep(_): pass
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    zalo = module.Zalo()
    async def target(): return 'ws://127.0.0.1:1/'
    async def notify(text): events.append(text)
    active_chat = ['dm']
    async def evaluate(socket, expression):
        if expression == 'document.hasFocus()':
            return False
        if expression == module.GROUPS_JS:
            return [{'id': 'dm', 'title': 'Nguyễn Văn An'}, {'id': 'g', 'title': 'CS101'}]
        if expression == module.MESSAGES_JS:
            events.append('read')
            cid = active_chat[0]
            return [msg(f'{cid}-old', 'before'), msg(f'{cid}-new', 'after', '2026-11-23T10:01:00+07:00')]
        if 'scrollTop=0' in expression: events.append('scroll')
        if '$zwindow?.hide()' in expression: events.append('hide')
        if 'STR_CLOSE' in expression: events.append('clear')
        if 'item.click()' in expression:
            for candidate in ('buried', 'dm', 'g'):
                if f'"{candidate}"' in expression:
                    active_chat[0] = candidate
                    break
            events.append('click')
        if '[id^=friend-item-]' in expression:
            return [{'id': 'buried', 'title': 'Lê Văn Cường'}]
        return True
    zalo.target, zalo.evaluate, zalo._notify = target, evaluate, notify
    return zalo, events


async def test_incremental_get_stops_before_scroll(fake_zalo):
    zalo, events = fake_zalo
    result = await zalo.get_messages(group_id='dm', scroll_pages=12, stop_at_msg_id='dm-old', decode_images=False)
    assert result['zalo_available']
    assert events.count('read') == 1 and 'scroll' not in events


async def test_batch_sync_one_session_toast_hide_and_cleanup(fake_zalo):
    zalo, events = fake_zalo
    result = await zalo.collect_for_sync(contacts=['Lê Văn Cường'], sync_course_groups=True, course_codes=['CS101'], sync_recent=1, last_msg_ids={'dm': 'dm-old', 'g': 'g-old', 'buried': 'buried-old'})
    assert result['zalo_available'] and result['marked_read_side_effect']
    assert {g['id'] for g in result['groups']} == {'dm', 'g', 'buried'}
    assert events.count('connect') == events.count('hide') == events.count('Đang đồng bộ ChatGraph Zalo...') == 1
    assert events.count('clear') == 2
    assert events.count('read') == 3 and 'scroll' not in events
    assert events[-2:] == ['clear', 'disconnect']


async def test_batch_search_overlay_does_not_block_recent(fake_zalo):
    zalo, events = fake_zalo
    original = zalo.evaluate
    searching = False
    async def evaluate(socket, expression):
        nonlocal searching
        if '#contact-search-input' in expression:
            searching = 'STR_CLOSE' not in expression
        if 'item.click()' in expression and searching and ('"dm"' in expression or '"g"' in expression):
            return False
        return await original(socket, expression)
    zalo.evaluate = evaluate
    result = await zalo.collect_for_sync(contacts=['Lê Văn Cường'], sync_recent=2, max_scroll_pages=0)
    assert {g['id'] for g in result['groups']} == {'dm', 'g', 'buried'}


async def test_batch_failure_cleanup_and_side_effect(fake_zalo):
    zalo, events = fake_zalo
    original = zalo.evaluate
    async def fail(socket, expression):
        if 'item.click()' in expression: raise OSError('disconnected')
        return await original(socket, expression)
    zalo.evaluate = fail
    result = await zalo.collect_for_sync(sync_recent=1)
    assert not result['zalo_available'] and result['marked_read_side_effect']
    assert 'clear' in events


async def test_batch_sync_skips_when_user_actively_focused(fake_zalo):
    zalo, events = fake_zalo
    original = zalo.evaluate
    async def focused(socket, expression):
        if expression == 'document.hasFocus()': return True
        return await original(socket, expression)
    zalo.evaluate = focused
    result = await zalo.collect_for_sync(sync_recent=2, respect_active_user=True)
    assert result['zalo_available'] and result.get('skipped_user_active') is True
    assert result['groups'] == [] and result['marked_read_side_effect'] is False
    assert 'hide' not in events and 'click' not in events


@pytest.mark.parametrize('portal_error', [ValueError, AuthError])
async def test_mcp_sync_query_tools(graph, monkeypatch, portal_error):
    import json
    import uit_mcp.server as server
    monkeypatch.setattr(server, '_graph', graph)
    from uit_mcp.zalo_local import ZaloLocalDB
    monkeypatch.setattr(server, 'local_zalo', lambda: ZaloLocalDB(graph.path.parent/'missing-zalo'))
    calls = []
    class PortalStub:
        error = False
        async def registration(self, refresh=False):
            if self.error: raise portal_error('no credentials')
            return {'rows': ROWS}
    class ZaloStub:
        available = True
        async def collect_for_sync(self, **kwargs):
            calls.append(kwargs)
            return {'zalo_available': self.available, 'groups': [{'id': 'dm', 'title': 'Nguyễn Văn An', 'messages': [msg('sync', 'CS101 báo cáo đồ án')]}] if self.available else [], 'marked_read_side_effect': self.available}
    portal, zalo = PortalStub(), ZaloStub()
    monkeypatch.setattr(server, 'clients', lambda: (portal, None))
    monkeypatch.setattr(server, 'zalo', zalo)
    raw = await server.mcp.call_tool('uit_zalo_sync', {'contacts': ['Nguyễn Văn An'], 'sync_recent': 1})
    result = json.loads(raw[0].text)
    assert result['zalo_available'] and result['portal_seeded']
    assert result['new_messages_total'] == 1 and len(result['synced_conversations']) == 1
    assert result['marked_read_side_effect']
    assert calls[-1]['last_msg_ids'] == {}
    assert calls[-1]['course_codes'] == ['CS101', 'CS103', 'SE104']
    raw = await server.mcp.call_tool('uit_zalo_query', {'query': 'Nguyễn Văn An'})
    assert json.loads(raw[0].text)['results'][0]['messages'][0]['msgId'] == 'sync'
    assert len(calls) == 1  # local query cannot reach CDP/Portal
    portal.error = True
    result = await server.uit_zalo_sync()
    assert not result['portal_seeded'] and result['zalo_available']
    assert result['new_messages_total'] == 0
    assert calls[-1]['last_msg_ids'] == {'dm': 'sync'}
    assert (await server.uit_zalo_query('Nguyễn Văn An', sync_first=True))['results']
    assert calls[-1]['max_scroll_pages'] == 3
    zalo.available = False
    result = await server.uit_zalo_sync()
    assert not result['zalo_available'] and result['new_messages_total'] == 0
    assert result['index_stats']['messages'] == 1

def test_reject_distant_ancestor_symlink(tmp_path):
    from uit_mcp.zalo_graph import ZaloGraph
    real = tmp_path/'real'; real.mkdir()
    link = tmp_path/'link'; link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match='refused'):
        ZaloGraph(link/'nested'/'index.db')
