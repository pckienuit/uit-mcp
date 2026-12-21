"""Zero-UI reader for Zalo's plaintext local search index. Never writes Zalo files."""
import asyncio
import json
import os
import re
import sqlite3
import shutil
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .moodle import TZ
from .platform import zalo_data_dir, desktop_notify, check_no_link_chain, is_link

from .zalo_graph import fold_vi


class ZaloLocalDB:
    def __init__(self, zalo_dir: Path | str | None = None):
        self.zalo_dir = Path(zalo_dir) if zalo_dir is not None else zalo_data_dir()

    @staticmethod
    def _check(path, directory=False):
        check_no_link_chain(path)
        if not directory and any(is_link(Path(str(path)+suffix)) for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError('Zalo sidecar must not be a symlink')
        if not (path.is_dir() if directory else path.is_file()):
            raise FileNotFoundError(path)
        if not directory:
            for suffix in ('-wal', '-shm', '-journal'):
                if Path(str(path)+suffix).is_symlink():
                    raise ValueError('Zalo sidecar must not be a symlink')

    def _open(self, path):
        self._check(path)
        wal = Path(str(path)+'-wal')
        temp = None
        if wal.exists():
            temp = tempfile.TemporaryDirectory(prefix='uit-zalo-ro-')
            tmp_db = Path(temp.name)/path.name
            shutil.copy2(path, tmp_db)
            shutil.copy2(wal, Path(str(tmp_db)+'-wal'))
            shm = Path(str(path)+'-shm')
            if shm.exists():
                shutil.copy2(shm, Path(str(tmp_db)+'-shm'))
            uri = tmp_db.as_uri()+'?mode=ro'
        else:
            uri = path.absolute().as_uri()+'?mode=ro&immutable=1'
        class ReadOnlyConnection(sqlite3.Connection):
            def close(connection):
                try:
                    super(ReadOnlyConnection, connection).close()
                finally:
                    if temp is not None:
                        temp.cleanup()
        db = sqlite3.connect(uri, uri=True, timeout=5.0, factory=ReadOnlyConnection)
        db.row_factory = sqlite3.Row
        return db

    def _paths(self):
        self._check(self.zalo_dir, directory=True)
        candidates = []
        for path in sorted(self.zalo_dir.glob('ftsm_*.db')):
            try:
                self._check(path)
                candidates.append(path)
            except (OSError, ValueError):
                continue
        for fts in sorted(candidates, key=lambda p: (p.stat().st_size, p.stat().st_mtime_ns), reverse=True):
            uid = fts.stem.removeprefix('ftsm_')
            index = self.zalo_dir/'Database/_production'/uid/'Core/Index.db'
            try:
                with closing(self._open(fts)) as db:
                    db.execute('SELECT msgId,content,msgKey,msgType,ts,fromUid FROM searchIndex LIMIT 0')
                with closing(self._open(index)) as db:
                    for table in ('friends_info', 'friend', 'group'):
                        db.execute(f'SELECT userId,displayName FROM "{table}" LIMIT 0')
                return fts, index, uid
            except (OSError, ValueError, sqlite3.Error):
                continue
        raise FileNotFoundError('Readable Zalo search and directory databases not found')

    def available(self) -> bool:
        try:
            self._paths()
            return True
        except (OSError, ValueError, sqlite3.Error):
            return False

    def load_directory(self) -> tuple[dict[str, str], dict[str, dict]]:
        _, index, uid = self._paths()
        names, conversations = {}, {}
        with closing(self._open(index)) as db:
            for table in ('friends_info', 'friend'):
                for row in db.execute(f'SELECT userId,displayName,zaloName FROM "{table}"'):
                    name = row['displayName'] or row['zaloName']
                    if name:
                        names[str(row['userId'])] = name
            for row in db.execute('SELECT userId,displayName,topMember FROM "group"'):
                id = str(row['userId'])
                conversations[id] = {'kind': 'group', 'title': row['displayName'] or id}
                try:
                    members = json.loads(row['topMember'] or '[]')
                except (ValueError, TypeError):
                    members = []
                if isinstance(members, list):
                    for member in members:
                        if isinstance(member, dict) and member.get('id') and member.get('dName'):
                            names.setdefault(str(member['id']), member['dName'])
        names.update({'0': 'Bạn', uid: 'Bạn'})
        for id, name in names.items():
            conversations.setdefault(id, {'kind': 'dm', 'title': name})
        return names, conversations

    @staticmethod
    def _result(**payload):
        return {'zalo_available': True, 'backend': 'local_sqlite', **payload, 'marked_read_side_effect': False}

    @staticmethod
    def _conversations(db, directory):
        return [dict(row) | directory.get(str(row['id']), {'kind': 'group' if str(row['id']).startswith('g') else 'dm', 'title': str(row['id'])})
                for row in db.execute('SELECT msgKey AS id, MAX(CAST(ts AS INTEGER)) AS last_ts, COUNT(*) AS msg_count FROM searchIndex GROUP BY msgKey ORDER BY last_ts DESC,msgKey')]

    def list_groups(self, query: str | None = None) -> dict:
        fts, _, _ = self._paths()
        _, directory = self.load_directory()
        with closing(self._open(fts)) as db:
            groups = self._conversations(db, directory)
        if query is not None:
            needle = fold_vi(query)
            groups = [g for g in groups if needle in fold_vi(g['title']) or needle in fold_vi(g['id'])]
            seen = {g['id'] for g in groups}
            groups += [{'id': id, **info, 'last_ts': 0, 'msg_count': 0} for id, info in directory.items()
                       if id not in seen and (needle in fold_vi(info['title']) or needle in fold_vi(id))]
        return self._result(groups=groups)

    @staticmethod
    def _message(row, names, directory):
        conv, sender = str(row['msgKey']), str(row['fromUid'])
        return {'msgId': str(row['msgId']), 'message': row['content'] or '', 'msgType': row['msgType'],
                'sendDttm': datetime.fromtimestamp(int(row['ts'])/1000, TZ).isoformat(),
                'dName': names.get(sender, sender), 'fromUid': sender, 'toUid': conv, 'msgKey': conv,
                'contact': directory.get(conv, {}).get('title', conv), 'image_urls': []}

    def search_messages(self, query: str, limit: int = 30, contact_filter: str | None = None) -> dict:
        if not isinstance(query, str) or not 1 <= limit <= 1000:
            raise ValueError('query must be text; limit must be between 1 and 1000')
        tokens = re.findall(r'\w+', fold_vi(query))
        if not tokens:
            return self._result(query=query, results=[])
        fts, _, _ = self._paths()
        names, directory = self.load_directory()
        with closing(self._open(fts)) as db:
            # MATCH is literal, content-only: metadata must not create text matches.
            sql = 'SELECT * FROM searchIndex WHERE content MATCH ? ORDER BY CAST(ts AS INTEGER) DESC'
            params = [' AND '.join('"'+t+'"' for t in tokens)]
            if not contact_filter:
                sql += ' LIMIT ?'
                params.append(limit)
            try:
                rows = db.execute(sql, params)
            except sqlite3.OperationalError:
                clauses = ' AND '.join("content LIKE ? ESCAPE '\\'" for _ in tokens)
                params = ['%'+t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')+'%' for t in tokens]
                rows = db.execute(f'SELECT * FROM searchIndex WHERE {clauses} ORDER BY CAST(ts AS INTEGER) DESC', params)
            results = []
            needle = fold_vi(contact_filter) if contact_filter else None
            for row in rows:
                message = self._message(row, names, directory)
                if needle and not any(needle in fold_vi(message[k]) for k in ('contact', 'dName', 'msgKey', 'fromUid')):
                    continue
                results.append(message)
                if len(results) >= limit:
                    break
        return self._result(query=query, results=results)

    @staticmethod
    def _canonical(id):
        return str(id).removeprefix('friend-item-').removeprefix('group-item-')

    @staticmethod
    def _course_match(title, codes):
        return any(re.search(r'(?<![a-z0-9])'+re.escape(fold_vi(code.split('.')[0]))+r'(?![a-z0-9])', fold_vi(title)) for code in codes or [])

    @staticmethod
    def _milliseconds(value):
        stamp = float(value or 0)
        return int(stamp*1000 if 0 < stamp < 10**11 else stamp)

    @staticmethod
    def _all_targets(groups, directory):
        seen = {g['id'] for g in groups}
        return groups + [{'id': id, **info, 'last_ts': 0, 'msg_count': 0} for id, info in directory.items() if id not in seen]

    def get_messages(self, group_id=None, contact_query=None, match_courses=True, course_codes=None,
                     limit=50, since_date=None, keyword=None) -> dict:
        if not 1 <= limit <= 10000:
            raise ValueError('limit must be between 1 and 10000')
        after = None
        if since_date:
            after = datetime.fromisoformat(since_date.replace('Z', '+00:00'))
            after = after.replace(tzinfo=TZ) if after.tzinfo is None else after
            after = int(after.timestamp()*1000)
        fts, _, _ = self._paths()
        names, directory = self.load_directory()
        with closing(self._open(fts)) as db:
            groups = self._conversations(db, directory)
            candidates = self._all_targets(groups, directory)
            if group_id is not None:
                id = self._canonical(group_id)
                targets = [g for g in candidates if g['id'] == id]
                if not targets:
                    targets = [{'id': id, 'title': id, 'kind': 'group' if id.startswith('g') else 'dm'}]
            elif contact_query is not None:
                needle = fold_vi(contact_query)
                matches = [g for g in candidates if needle and (needle in fold_vi(g['title']) or needle == g['id'])]
                targets = sorted(matches, key=lambda g: (fold_vi(g['title']) != needle, len(g['title']), -g['last_ts']))[:1]
            elif match_courses:
                targets = [g for g in candidates if self._course_match(g['title'], course_codes)]
            else:
                targets = groups
            output = []
            for group in targets:
                sql, params = 'SELECT * FROM searchIndex WHERE msgKey=?', [group['id']]
                if after is not None:
                    sql += ' AND CAST(ts AS INTEGER)>=?'
                    params.append(after)
                rows = db.execute(sql+' ORDER BY CAST(ts AS INTEGER) ASC', params)
                messages = [self._message(row, names, directory) for row in rows]
                if keyword:
                    hits = [i for i, m in enumerate(messages) if fold_vi(keyword) in fold_vi(m['message'])]
                    keep = {j for i in hits for j in range(max(0, i-2), min(len(messages), i+3))}
                    messages = [m for i, m in enumerate(messages) if i in keep]
                output.append(group | {'messages': messages[-limit:]})
        return self._result(groups=output)

    def collect_for_sync(self, contacts=None, sync_course_groups=True, course_codes=None,
                         sync_recent=20, last_msg_ts=None) -> dict:
        if not isinstance(sync_recent, int) or sync_recent < 0:
            raise ValueError('sync_recent must be a non-negative integer')
        if os.getenv('UIT_MCP_NO_NOTIFY') != '1':
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                loop.create_task(desktop_notify('UIT MCP', 'Đang đồng bộ ChatGraph Zalo ngầm (SQLite)...'))
        fts, _, _ = self._paths()
        names, directory = self.load_directory()
        stamps = {}
        for id, value in (last_msg_ts or {}).items():
            id = self._canonical(id)
            stamps[id] = max(stamps.get(id, 0), self._milliseconds(value))
        with closing(self._open(fts)) as db:
            groups = self._conversations(db, directory)
            selected = {g['id'] for g in groups[:sync_recent]}
            if sync_recent == 0 and not contacts:
                selected.update(g['id'] for g in groups[:200])
            for group in groups:
                if sync_course_groups and self._course_match(group['title'], course_codes):
                    selected.add(group['id'])
                if any(fold_vi(contact) in fold_vi(group['title']) for contact in contacts or [] if fold_vi(contact)):
                    selected.add(group['id'])
            output = []
            for group in groups:
                if group['id'] not in selected:
                    continue
                sql = 'SELECT * FROM searchIndex WHERE msgKey=? AND CAST(ts AS INTEGER)>?'
                params = (group['id'], stamps.get(group['id'], 0))
                try:
                    rows = db.execute(sql+' AND msgKey MATCH ? ORDER BY CAST(ts AS INTEGER) ASC',
                                      (*params, '"'+group['id'].replace('"', '""')+'"'))
                except sqlite3.OperationalError:
                    rows = db.execute(sql+' ORDER BY CAST(ts AS INTEGER) ASC', params)
                output.append(group | {'messages': [self._message(row, names, directory) for row in rows]})
        return self._result(groups=output)
