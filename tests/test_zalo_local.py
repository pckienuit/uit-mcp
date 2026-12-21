import os
import json
import sqlite3
from pathlib import Path
from contextlib import closing
from datetime import datetime

import pytest

from uit_mcp.zalo_graph import fold_vi


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv('UIT_MCP_NO_NOTIFY', '1')
    root = tmp_path/'ZaloData'
    index = root/'Database/_production/999/Core/Index.db'
    index.parent.mkdir(parents=True)
    with closing(sqlite3.connect(index)) as db, db:
        db.executescript('''
            CREATE TABLE friends_info(userId TEXT, displayName TEXT, zaloName TEXT);
            CREATE TABLE friend(userId TEXT, displayName TEXT, zaloName TEXT);
            CREATE TABLE "group"(userId TEXT, displayName TEXT, topMember TEXT);
            CREATE TABLE conversation(userId TEXT, isGroup INTEGER, numMsg INTEGER);
        ''')
        db.executemany('INSERT INTO friends_info VALUES(?,?,?)', [('123', 'Tên cũ', ''), ('456', 'Lê Văn Cường', ''), ('789', 'Liên hệ chưa nhắn', '')])
        db.execute('INSERT INTO friend VALUES(?,?,?)', ('123', 'Nguyễn Văn An', ''))
        db.execute('INSERT INTO "group" VALUES(?,?,?)', ('g1', 'CS101 Các thiết bị', json.dumps([{'id': '777', 'dName': 'Thầy Bình'}])))
        db.execute('INSERT INTO "group" VALUES(?,?,?)', ('g2', 'SE104 Nhúng', '[]'))
    stamp = int(datetime.fromisoformat('2026-12-20T10:00:00+07:00').timestamp()*1000)
    rows = [
        ('q0', 'Chào Nguyễn Văn An', '123', '0'),
        ('q1', 'Yêu cầu thầy Bình thế nào', '123', '0'),
        ('q2', 'Thầy yêu cầu báo cáo CS101 giấy A4', '123', '123'),
        ('q3', 'Cảm ơn', '123', '0'),
        ('q4', 'OK', '123', '123'),
        ('q5', 'Tin xa', '123', '123'),
        ('c1', 'Lab 04 cần báo cáo CS101', 'g1', '123'),
        ('m1', 'Xin chào', '456', '456'),
    ]
    with closing(sqlite3.connect(root/'ftsm_999.db')) as db, db:
        db.execute('CREATE VIRTUAL TABLE searchIndex USING fts5(msgId,content,msgKey,msgType,ts,fromUid)')
        db.executemany('INSERT INTO searchIndex VALUES(?,?,?,?,?,?)', [(id, fold_vi(text), conv, '1', str(stamp+i*60000), sender) for i, (id, text, conv, sender) in enumerate(rows)])
    from uit_mcp.zalo_local import ZaloLocalDB
    return ZaloLocalDB(root), stamp


def test_available_readonly_directory(local):
    backend, _ = local
    assert backend.available()
    names, conversations = backend.load_directory()
    assert names['123'] == 'Nguyễn Văn An'
    assert names['777'] == 'Thầy Bình'
    assert names['0'] == names['999'] == 'Bạn'
    assert conversations['g1'] == {'kind': 'group', 'title': 'CS101 Các thiết bị'}
    assert conversations['123']['kind'] == 'dm'
    before = {p: p.read_bytes() for p in backend.zalo_dir.rglob('*.db')}
    backend.load_directory()
    assert all(p.read_bytes() == data for p, data in before.items())


@pytest.mark.parametrize('target', ['root', 'fts', 'index', 'parent', 'sidecar'])
@pytest.mark.skipif(os.name != 'posix', reason='POSIX permissions or symlink privileges')
def test_symlinks_refused(local, tmp_path, target):
    backend, _ = local
    from uit_mcp.zalo_local import ZaloLocalDB
    root = backend.zalo_dir
    if target == 'root':
        link = tmp_path/'linked'
        link.symlink_to(root)
        backend = ZaloLocalDB(link)
    elif target == 'sidecar':
        (root/'ftsm_999.db-wal').symlink_to(root/'ftsm_999.db')
    else:
        path = root/'ftsm_999.db' if target == 'fts' else root/'Database/_production/999/Core/Index.db'
        if target == 'parent':
            path = path.parent
        real = path.with_name(path.name+'.real')
        path.rename(real)
        path.symlink_to(real)
    assert not backend.available()
    with pytest.raises((ValueError, FileNotFoundError)):
        backend.load_directory()


def test_groups_and_folded_directory_search(local):
    backend, _ = local
    result = backend.list_groups()
    assert result['backend'] == 'local_sqlite' and result['marked_read_side_effect'] is False
    assert [g['id'] for g in result['groups']] == ['456', 'g1', '123']
    assert result['groups'][-1]['msg_count'] == 6
    assert [g['title'] for g in backend.list_groups('nguyen van an')['groups']] == ['Nguyễn Văn An']
    assert [g['id'] for g in backend.list_groups('cac thiet bi')['groups']] == ['g1']
    assert [g['id'] for g in backend.list_groups('nhung')['groups']] == ['g2']
    assert backend.list_groups('chua nhan')['groups'][0]['msg_count'] == 0


def test_fts_search_safe_and_contact_filter(local):
    backend, _ = local
    result = backend.search_messages('THẦY yêu cầu')
    assert result['backend'] == 'local_sqlite' and result['marked_read_side_effect'] is False
    assert [m['msgId'] for m in result['results']] == ['q2', 'q1']
    assert result['results'][0]['contact'] == result['results'][0]['dName'] == 'Nguyễn Văn An'
    assert backend.search_messages('bao cao', contact_filter='cac thiet bi')['results'][0]['msgId'] == 'c1'
    assert backend.search_messages('bao cao', contact_filter='123')['results']
    assert backend.search_messages('bao cao', contact_filter='nobody')['results'] == []
    for query in ['" OR * : ( ) --', "'; DROP TABLE searchIndex; --", '*', '']:
        assert isinstance(backend.search_messages(query)['results'], list)
    assert backend.available()
    assert len(backend.search_messages('bao cao', limit=1)['results']) == 1


def test_messages_resolution_dates_context_and_limits(local):
    backend, _ = local
    result = backend.get_messages(contact_query='nguyen van an')
    assert result['backend'] == 'local_sqlite' and result['marked_read_side_effect'] is False
    assert result['groups'][0]['id'] == '123'
    messages = result['groups'][0]['messages']
    assert [m['msgId'] for m in messages] == ['q0', 'q1', 'q2', 'q3', 'q4', 'q5']
    assert messages[0]['dName'] == 'Bạn' and messages[0]['sendDttm'].endswith('+07:00')
    for id in ['123', 'friend-item-123']:
        group = backend.get_messages(group_id=id, keyword='giấy A4')['groups'][0]
        assert [m['msgId'] for m in group['messages']] == ['q0', 'q1', 'q2', 'q3', 'q4']
    assert backend.get_messages(group_id='group-item-g1')['groups'][0]['id'] == 'g1'
    assert len(backend.get_messages(group_id='123', limit=2)['groups'][0]['messages']) == 2
    assert backend.get_messages(group_id='123', since_date='2026-12-21')['groups'][0]['messages'] == []
    assert len(backend.get_messages(group_id='123', since_date='2026-12-20T10:03:00+07:00')['groups'][0]['messages']) == 3
    assert backend.get_messages(contact_query='no such person')['groups'] == []
    assert [g['id'] for g in backend.get_messages(course_codes=['CS101'])['groups']] == ['g1']
    assert {g['id'] for g in backend.get_messages(match_courses=False)['groups']} == {'123', 'g1', '456'}
    with pytest.raises(ValueError):
        backend.get_messages(limit=0)


async def test_sync_incremental_selection_and_no_cdp(local, monkeypatch):
    from uit_mcp.zalo import Zalo
    backend, stamp = local
    async def forbidden(*args, **kwargs):
        raise AssertionError('CDP must never run')
    monkeypatch.setattr(Zalo, 'target', forbidden)
    monkeypatch.setattr(Zalo, '_hide_window', forbidden)
    result = backend.collect_for_sync(contacts=['NGUYEN VAN AN'], sync_course_groups=True, course_codes=['CS101'], sync_recent=1,
                                      last_msg_ts={'friend-item-123': (stamp+120000)/1000, 'g1': stamp+360000})
    assert result['backend'] == 'local_sqlite' and result['marked_read_side_effect'] is False
    groups = {g['id']: g for g in result['groups']}
    assert set(groups) == {'123', '456', 'g1'}
    assert [m['msgId'] for m in groups['123']['messages']] == ['q3', 'q4', 'q5']
    assert groups['g1']['messages'] == []
    assert {g['id'] for g in backend.collect_for_sync(sync_recent=0, sync_course_groups=False)['groups']} == {'123', 'g1', '456'}
    assert [g['id'] for g in backend.collect_for_sync(contacts=['nguyen van an'], sync_recent=0, sync_course_groups=False)['groups']] == ['123']


def test_local_to_graph_two_hop_and_incremental(local, tmp_path):
    import time
    from uit_mcp.zalo_graph import ZaloGraph
    backend, stamp = local
    graph = ZaloGraph(tmp_path/'graph/index.db')
    graph.seed_from_portal([{'subjectCode': 'CS101', 'subjectName': 'Các thiết bị và mạch điện tử', 'lecturer': 'TS. Trần Văn Bình'}])
    for group in backend.collect_for_sync(sync_recent=0)['groups']:
        graph.ingest_conversation(group['id'], group['title'], group['messages'], group['kind'])
    start = time.perf_counter()
    result = graph.query('Nguyễn Văn An trả lời gì về yêu cầu thầy Bình')
    assert time.perf_counter()-start < .1
    assert result['results'][0]['conv_id'] == '123'
    assert any(m['msgId'] == 'q2' for m in result['results'][0]['messages'])
    assert graph.last_timestamps()['123'] == stamp+300000
    assert all(not g['messages'] for g in backend.collect_for_sync(sync_recent=0, last_msg_ts=graph.last_timestamps())['groups'])


def test_graph_legacy_id_normalization_and_migration(tmp_path):
    from uit_mcp.zalo_graph import ZaloGraph
    graph = ZaloGraph(tmp_path/'graph/index.db')
    message = {'msgId': 'old', 'dName': 'Nguyễn Văn An', 'message': 'CS101', 'sendDttm': '2026-12-20T10:00:00.123+07:00'}
    graph.ingest_conversation('friend-item-123', 'Nguyễn Văn An', [message])
    assert graph.ingest_conversation('123', 'Nguyễn Văn An', [message])['new_messages'] == 0
    assert graph.last_timestamps() == {'123': 1797735600123}
    # Simulate on-disk database created before canonical IDs were introduced.
    with graph._db() as db:
        db.execute("INSERT INTO conversations(conv_id,title) VALUES('friend-item-123','Nguyễn Văn An')")
        db.execute("UPDATE messages SET conv_id='friend-item-123' WHERE conv_id='123'")
        db.execute("UPDATE episodes SET conv_id='friend-item-123' WHERE conv_id='123'")
        db.execute("DELETE FROM conversations WHERE conv_id='123'")
    assert graph.last_timestamps() == {'123': 1797735600123}
    graph.ingest_conversation('123', 'Nguyễn Văn An', [message])
    assert graph.stats()['conversations'] == 1 and graph.stats()['messages'] == 1
    assert graph.last_msg_ids() == {'123': 'old'}
    assert graph.query('Nguyễn Văn An')['results'][0]['conv_id'] == '123'
    with pytest.raises(ValueError, match='another conversation'):
        graph.ingest_conversation('456', 'Lê Văn Cường', [message])


async def test_server_local_primary_and_explicit_image_fallback(local, tmp_path, monkeypatch):
    import uit_mcp.server as server
    from uit_mcp.zalo_graph import ZaloGraph
    from uit_mcp.auth import AuthError
    backend, _ = local
    monkeypatch.setattr(server, 'local_zalo', lambda: backend)
    graph = ZaloGraph(tmp_path/'graph/index.db')
    monkeypatch.setattr(server, '_graph', graph)
    class Portal:
        async def registration(self, *args):
            return {'rows': [{'subjectCode': 'CS101', 'code': 'CS101.R12'}]}
        async def tkb(self, *args, **kwargs): return {}
        async def exams(self, *args): return {}
        async def notices(self, **kwargs): return []
    class Moodle:
        async def deadlines(self, **kwargs): return []
        async def notices(self, **kwargs): return []
        async def notifications(self, **kwargs): return []
    monkeypatch.setattr(server, 'clients', lambda: (Portal(), Moodle()))
    class NoUI:
        async def get_messages(self, **kwargs):
            assert kwargs['decode_images'] is True
            return {'explicit_image_fallback': True}
        def __getattr__(self, name):
            raise AssertionError(f'Unexpected Zalo UI call: {name}')
    monkeypatch.setattr(server, 'zalo', NoUI())
    assert (await server.uit_zalo_groups())['backend'] == 'local_sqlite'
    assert (await server.uit_zalo_search('bao cao'))['backend'] == 'local_sqlite'
    assert (await server.uit_zalo_messages(group_id='123'))['backend'] == 'local_sqlite'
    assert (await server.uit_zalo_messages())['groups'][0]['id'] == 'g1'
    assert (await server.uit_overview(include_zalo=True))['zalo']['backend'] == 'local_sqlite'
    result = await server.uit_zalo_sync()
    assert result['backend'] == 'local_sqlite' and result['marked_read_side_effect'] is False
    assert result['new_messages_total'] == 8
    assert (await server.uit_zalo_sync())['new_messages_total'] == 0
    assert (await server.uit_zalo_messages(group_id='123', decode_images=True))['explicit_image_fallback']
    async def unavailable(*args): raise AuthError('offline')
    monkeypatch.setattr(Portal, 'registration', unavailable)
    assert not (await server.uit_zalo_sync())['portal_seeded']


async def test_server_cdp_fallback(tmp_path, monkeypatch):
    import uit_mcp.server as server
    from uit_mcp.zalo_local import ZaloLocalDB
    from uit_mcp.zalo_graph import ZaloGraph
    backend = ZaloLocalDB(tmp_path/'missing')
    monkeypatch.setattr(server, 'local_zalo', lambda: backend)
    monkeypatch.setattr(server, '_graph', ZaloGraph(tmp_path/'graph/index.db'))
    calls = []
    class CDP:
        async def list_groups(self, *args, **kwargs):
            calls.append('groups')
            return {'zalo_available': True, 'groups': []}
        async def search_messages(self, *args, **kwargs):
            calls.append('search')
            return {'zalo_available': True}
        async def get_messages(self, **kwargs):
            calls.append('messages')
            assert kwargs['decode_images'] is False
            return {'zalo_available': True}
        async def collect_for_sync(self, **kwargs):
            calls.append('sync')
            assert kwargs['last_msg_ids'] == {}
            return {'zalo_available': True, 'groups': []}
    class Portal:
        async def registration(self): return {'rows': []}
    monkeypatch.setattr(server, 'zalo', CDP())
    monkeypatch.setattr(server, 'clients', lambda: (Portal(), None))
    await server.uit_zalo_groups()
    await server.uit_zalo_search('hello')
    await server.uit_zalo_messages(group_id='123')
    await server.uit_zalo_sync()
    assert calls == ['groups', 'search', 'messages', 'sync']


def test_readonly_connections_and_valid_database_discovery(local, monkeypatch):
    backend, _ = local
    original = sqlite3.connect
    connections = []
    def connect(database, **kwargs):
        assert '?mode=ro' in database and kwargs.get('uri') is True and kwargs.get('timeout') == 5.0
        connections.append(database)
        return original(database, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', connect)
    (backend.zalo_dir/'ftsm_broken.db').write_bytes(b'x'*50000)
    assert backend.available()
    backend.get_messages(group_id='123')
    backend.collect_for_sync(sync_recent=1)
    assert connections
    with closing(backend._open(backend.zalo_dir/'ftsm_999.db')) as db:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute("DELETE FROM searchIndex")


def test_plain_table_search_fallback(local):
    backend, _ = local
    path = backend.zalo_dir/'ftsm_999.db'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE plain AS SELECT * FROM searchIndex')
        db.execute('DROP TABLE searchIndex')
        db.execute('ALTER TABLE plain RENAME TO searchIndex')
    assert backend.search_messages('bao cao')['results'][0]['msgId'] == 'c1'
    assert backend.search_messages('bao_cao')['results'] == []


def test_missing_database_unavailable(tmp_path):
    from uit_mcp.zalo_local import ZaloLocalDB
    assert not ZaloLocalDB(tmp_path/'missing').available()

def test_read_without_wal_creates_no_sidecars(tmp_path):
    from uit_mcp.zalo_local import ZaloLocalDB
    path = tmp_path/'plain.db'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE sample(value TEXT)')
        db.execute("INSERT INTO sample VALUES('ok')")
    before = set(tmp_path.iterdir())
    with closing(ZaloLocalDB(tmp_path)._open(path)) as db:
        assert db.execute('SELECT value FROM sample').fetchone()[0] == 'ok'
    assert set(tmp_path.iterdir()) == before


def test_read_wal_database_without_writing_original_directory(tmp_path):
    from uit_mcp.zalo_local import ZaloLocalDB
    path = tmp_path/'wal.db'
    source = sqlite3.connect(path)
    source.execute('PRAGMA journal_mode=WAL')
    source.execute('PRAGMA wal_autocheckpoint=0')
    source.execute('CREATE TABLE sample(value TEXT)')
    source.commit()
    source.execute("INSERT INTO sample VALUES('wal row')")
    source.commit()
    assert Path(str(path)+'-wal').exists()
    before = {p.name for p in tmp_path.iterdir()}
    with closing(ZaloLocalDB(tmp_path)._open(path)) as db:
        assert db.execute('SELECT value FROM sample').fetchone()[0] == 'wal row'
    assert {p.name for p in tmp_path.iterdir()} == before
    source.close()


def test_reject_ancestor_symlink(tmp_path):
    from uit_mcp.zalo_local import ZaloLocalDB
    real = tmp_path/'real'; real.mkdir()
    link = tmp_path/'link'; link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match='refused'):
        ZaloLocalDB(link/'zalo')._check(link/'zalo', directory=True)
