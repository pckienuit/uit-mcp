"""Private, local-only Zalo episode and entity index; no network or stdout."""
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .moodle import TZ
from .platform import cache_dir, chmod_private_dir, fchmod_private, check_no_link_chain, is_link


def fold_vi(text: str) -> str:
    text = text.replace('đ', 'd').replace('Đ', 'D')
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD', text) if not unicodedata.combining(c)).lower().split())


def slug(text):
    return '-'.join(re.findall(r'\w+', fold_vi(text)))


def contains(text, phrase):
    # Underscores delimit course codes in attachment filenames too.
    return bool(phrase and re.search(r'(?<![^\W_])'+re.escape(phrase)+r'(?![^\W_])', text))


def message_text(payload):
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        return '\n'.join(dict.fromkeys(message_text(payload[k]) for k in ('text', 'title', 'description', 'message') if payload.get(k)))
    return ''


SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(conv_id TEXT PRIMARY KEY, title TEXT, title_ascii TEXT, kind TEXT, course_codes TEXT, last_synced_ts INTEGER, last_msg_id TEXT, msg_count INTEGER);
CREATE TABLE IF NOT EXISTS episodes(id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT NOT NULL REFERENCES conversations(conv_id), start_ts INTEGER, end_ts INTEGER, start_iso TEXT, end_iso TEXT, senders TEXT, msg_count INTEGER, text TEXT, text_ascii TEXT, course_codes TEXT, entities TEXT);
CREATE TABLE IF NOT EXISTS messages(msg_id TEXT PRIMARY KEY, conv_id TEXT NOT NULL REFERENCES conversations(conv_id), sender TEXT, sender_ascii TEXT, send_ts INTEGER, send_iso TEXT, text TEXT, text_ascii TEXT, msg_type TEXT, image_urls TEXT, episode_id INTEGER REFERENCES episodes(id) ON DELETE SET NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(text, text_ascii, senders, entities, conv_title, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, label_ascii TEXT NOT NULL, aliases TEXT);
CREATE TABLE IF NOT EXISTS edges(src TEXT NOT NULL REFERENCES nodes(id), dst TEXT NOT NULL REFERENCES nodes(id), rel TEXT NOT NULL, weight REAL DEFAULT 1.0, evidence TEXT, PRIMARY KEY(src,dst,rel));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS messages_conv_time ON messages(conv_id,send_ts,msg_id);
CREATE INDEX IF NOT EXISTS messages_episode ON messages(episode_id,send_ts,msg_id);
CREATE INDEX IF NOT EXISTS episodes_conv ON episodes(conv_id);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
"""


class ZaloGraph:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else cache_dir()/'zalo_index.db'
        self._check_paths()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_paths()
        chmod_private_dir(self.path.parent)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            fchmod_private(fd)
        finally:
            os.close(fd)
        with self._db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    def _check_paths(self):
        check_no_link_chain(self.path)
        for suffix in ('-wal', '-shm', '-journal'):
            if is_link(Path(str(self.path)+suffix)):
                raise ValueError('ChatGraph sidecar must not be a symlink')

    @contextmanager
    def _db(self):
        self._check_paths()
        db = sqlite3.connect(self.path.absolute().as_uri()+'?mode=rw', uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _node(db, id, kind, label, aliases=()):
        aliases = sorted({fold_vi(str(a)) for a in (label, *aliases) if a})
        db.execute('INSERT INTO nodes VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET label=excluded.label,label_ascii=excluded.label_ascii,aliases=excluded.aliases', (id, kind, label, fold_vi(label), json.dumps(aliases, ensure_ascii=False)))

    @staticmethod
    def _edge(db, src, dst, rel, weight=1, evidence=None):
        db.execute('INSERT INTO edges VALUES(?,?,?,?,?) ON CONFLICT(src,dst,rel) DO UPDATE SET weight=excluded.weight,evidence=excluded.evidence', (src, dst, rel, weight, evidence))

    def seed_from_portal(self, registration_rows: list[dict]):
        with self._db() as db:
            for row in registration_rows:
                code = str(row.get('subjectCode') or '').strip().upper()
                if not code:
                    continue
                name = str(row.get('subjectName') or code)
                folded = fold_vi(name)
                keywords = ('thiet bi', 'mach dien tu', 'nhung', 'dam may', 'web', 'giao dien', 'tam ly')
                aliases = [code, row.get('code'), name, *(a for a in keywords if a in folded)]
                if 'dam may' in folded: aliases += ['cloud']
                if 'giao dien' in folded: aliases += ['ux', 'ui']
                self._node(db, 'course:'+code, 'course', name, aliases)
                lecturer = str(row.get('lecturer') or '').strip()
                if lecturer:
                    bare = re.sub(r'^(?:(?:PGS|ThS|TS|GS)\.?\s*)+', '', lecturer, flags=re.I).strip()
                    last = bare.split()[-1] if bare else lecturer
                    id = 'lecturer:'+slug(bare)
                    self._node(db, id, 'lecturer', lecturer, [bare, last, 'thay '+last, 'co '+last])
                    self._edge(db, id, 'course:'+code, 'teaches')
                for slot in row.get('slots') or []:
                    room = str(slot.get('room') or '').strip().upper() if isinstance(slot, dict) else ''
                    if room:
                        self._node(db, 'room:'+room, 'room', room)
                        self._edge(db, 'course:'+code, 'room:'+room, 'meets_in')

    def last_msg_ids(self):
        with self._db() as db:
            return {r['conv_id']: r['last_msg_id'] for r in db.execute('SELECT conv_id,last_msg_id FROM conversations')}

    @staticmethod
    def _canonical_id(conv_id):
        return conv_id.removeprefix('friend-item-').removeprefix('group-item-')

    def last_timestamps(self):
        """Canonical conversation IDs mapped to latest message epoch milliseconds."""
        with self._db() as db:
            rows = db.execute('SELECT m.conv_id,m.send_iso FROM messages m JOIN (SELECT conv_id,MAX(send_ts) AS ts FROM messages GROUP BY conv_id) latest ON m.conv_id=latest.conv_id AND m.send_ts=latest.ts')
            stamps = {}
            for row in rows:
                id = self._canonical_id(row['conv_id'])
                stamp = round(datetime.fromisoformat(row['send_iso']).timestamp()*1000)
                stamps[id] = max(stamps.get(id, 0), stamp)
            return stamps

    @staticmethod
    def _courses(db, text):
        folded = fold_vi(text)
        return sorted(r['id'].split(':', 1)[1] for r in db.execute("SELECT id,aliases FROM nodes WHERE kind='course'") if any(contains(folded, a) for a in json.loads(r['aliases'])))

    def ingest_conversation(self, conv_id: str, title: str, messages: list[dict], kind: str = 'unknown') -> dict:
        if not conv_id or not isinstance(conv_id, str) or not isinstance(title, str):
            raise ValueError('conv_id and title must be strings; conv_id must not be empty')
        conv_id = self._canonical_id(conv_id)
        if not conv_id:
            raise ValueError('conv_id must not be empty')
        now = datetime.now(TZ)
        with self._db() as db:
            db.execute('INSERT INTO conversations(conv_id,title,title_ascii,kind) VALUES(?,?,?,?) ON CONFLICT(conv_id) DO UPDATE SET title=excluded.title,title_ascii=excluded.title_ascii,kind=excluded.kind', (conv_id, title, fold_vi(title), kind))
            migrated = False
            for legacy in ('friend-item-'+conv_id, 'group-item-'+conv_id):
                if db.execute('SELECT 1 FROM conversations WHERE conv_id=?', (legacy,)).fetchone():
                    migrated = True
                db.execute('DELETE FROM episodes_fts WHERE rowid IN (SELECT id FROM episodes WHERE conv_id=?)', (legacy,))
                db.execute('DELETE FROM episodes WHERE conv_id=?', (legacy,))
                db.execute('UPDATE messages SET conv_id=? WHERE conv_id=?', (conv_id, legacy))
                db.execute('DELETE FROM edges WHERE evidence=? OR src=? OR dst=?', (legacy, 'conv:'+legacy, 'conv:'+legacy))
                db.execute('DELETE FROM nodes WHERE id=?', ('conv:'+legacy,))
                db.execute('DELETE FROM conversations WHERE conv_id=?', (legacy,))
            if not messages and not migrated:
                ep_cnt = db.execute('SELECT count(*) FROM episodes WHERE conv_id=?', (conv_id,)).fetchone()[0]
                msg_cnt = db.execute('SELECT count(*) FROM messages WHERE conv_id=?', (conv_id,)).fetchone()[0]
                if ep_cnt > 0 or msg_cnt == 0:
                    db.execute('UPDATE conversations SET last_synced_ts=? WHERE conv_id=?', (int(now.timestamp()), conv_id))
                    db.execute("INSERT INTO meta VALUES('last_synced_iso',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now.isoformat(),))
                    return {'conv_id': conv_id, 'new_messages': 0, 'messages': msg_cnt, 'episodes': ep_cnt}
            new = 0
            for m in messages:
                if m.get('msgId') is None:
                    raise ValueError('Message requires msgId')
                id = str(m['msgId'])
                prior = db.execute('SELECT conv_id FROM messages WHERE msg_id=?', (id,)).fetchone()
                if prior and prior[0] != conv_id:
                    raise ValueError('msgId already belongs to another conversation')
                new += not bool(prior)
                stamp = m.get('sendDttm')
                if stamp is None:
                    parsed = datetime.fromtimestamp(0, TZ)
                elif isinstance(stamp, (int, float)) or str(stamp).isdigit():
                    value = float(stamp)
                    parsed = datetime.fromtimestamp(value/1000 if value > 10**11 else value, TZ)
                else:
                    parsed = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
                    parsed = parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
                text = message_text(m.get('message'))
                sender = str(m.get('dName') or '')
                db.execute('INSERT INTO messages(msg_id,conv_id,sender,sender_ascii,send_ts,send_iso,text,text_ascii,msg_type,image_urls) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(msg_id) DO UPDATE SET sender=excluded.sender,sender_ascii=excluded.sender_ascii,send_ts=excluded.send_ts,send_iso=excluded.send_iso,text=excluded.text,text_ascii=excluded.text_ascii,msg_type=excluded.msg_type,image_urls=excluded.image_urls', (id, conv_id, sender, fold_vi(sender), int(parsed.timestamp()), parsed.isoformat(), text, fold_vi(text), str(m.get('msgType') or ''), json.dumps(m.get('image_urls', m.get('imageUrls', [])), ensure_ascii=False)))
            db.execute('DELETE FROM episodes_fts WHERE rowid IN (SELECT id FROM episodes WHERE conv_id=?)', (conv_id,))
            db.execute('DELETE FROM episodes WHERE conv_id=?', (conv_id,))
            ordered = db.execute('SELECT * FROM messages WHERE conv_id=? ORDER BY send_ts,msg_id', (conv_id,)).fetchall()
            chunks = []
            for m in ordered:
                if not chunks or len(chunks[-1]) >= 25 or m['send_ts']-chunks[-1][-1]['send_ts'] > 1200:
                    chunks.append([])
                chunks[-1].append(m)
            codes, rooms = set(self._courses(db, title)), set()
            for chunk in chunks:
                text = '\n'.join(m['text'] for m in chunk)
                ascii_text = fold_vi(text)
                course_codes = self._courses(db, title+' '+text)
                found_rooms = sorted(set(re.findall(r'\b[A-E]\d\.?\d{2}\b', title+' '+text, re.I)))
                found_rooms = [r.upper() for r in found_rooms]
                entities = sorted(set(course_codes + found_rooms + re.findall(r'\b(?:do an|bao cao|lab\s+\d+|thi cuoi ky|thi cuoi ki|deadline|giay a4)\b', ascii_text)))
                senders = sorted({m['sender'] for m in chunk if m['sender']})
                first, last = chunk[0], chunk[-1]
                id = db.execute('INSERT INTO episodes(conv_id,start_ts,end_ts,start_iso,end_iso,senders,msg_count,text,text_ascii,course_codes,entities) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (conv_id, first['send_ts'], last['send_ts'], first['send_iso'], last['send_iso'], json.dumps(senders, ensure_ascii=False), len(chunk), text, ascii_text, json.dumps(course_codes), json.dumps(entities, ensure_ascii=False))).lastrowid
                db.execute('INSERT INTO episodes_fts(rowid,text,text_ascii,senders,entities,conv_title) VALUES(?,?,?,?,?,?)', (id, text, ascii_text, fold_vi(' '.join(senders)), ' '.join(entities), fold_vi(title)))
                db.executemany('UPDATE messages SET episode_id=? WHERE msg_id=?', [(id, m['msg_id']) for m in chunk])
                codes.update(course_codes)
                rooms.update(found_rooms)
            db.execute('UPDATE conversations SET course_codes=?,last_synced_ts=?,last_msg_id=?,msg_count=? WHERE conv_id=?', (json.dumps(sorted(codes)), int(now.timestamp()), ordered[-1]['msg_id'] if ordered else None, len(ordered), conv_id))
            conv = 'conv:'+conv_id
            self._node(db, conv, 'conv', title, [title, fold_vi(title)])
            # Evidence scopes each derived edge, so refreshing one chat cannot erase another.
            db.execute('DELETE FROM edges WHERE evidence=? OR src=? OR dst=?', (conv_id, conv, conv))
            counts = {}
            for m in ordered:
                if m['sender']: counts[m['sender']] = counts.get(m['sender'], 0)+1
            for sender, count in counts.items():
                person = 'person:'+slug(sender)
                self._node(db, person, 'person', sender, [sender.split()[-1]])
                self._edge(db, person, conv, 'participates_in', count, conv_id)
            for code in codes:
                self._edge(db, conv, 'course:'+code, 'about_course', evidence=conv_id)
            for room in rooms:
                self._node(db, 'room:'+room, 'room', room)
                self._edge(db, conv, 'room:'+room, 'mentions_room', evidence=conv_id)
            dm_people = [s for s in counts if fold_vi(s) == fold_vi(title) or fold_vi(s.split()[-1]) == fold_vi(title)]
            if kind == 'dm' or len(counts) == 2 or dm_people:
                for sender in dm_people or list(counts):
                    person = 'person:'+slug(sender)
                    self._edge(db, conv, person, 'dm_with', evidence=conv_id)
                    self._edge(db, person, conv, 'dm_with', evidence=conv_id)
            # Aggregate person/course edges across every stored chat, not only current batch.
            db.execute("DELETE FROM edges WHERE rel='discusses_course'")
            db.execute("INSERT INTO edges(src,dst,rel,weight) SELECT p.src,c.dst,'discusses_course',sum(p.weight) FROM edges p JOIN edges c ON p.dst=c.src WHERE p.rel='participates_in' AND c.rel='about_course' GROUP BY p.src,c.dst")
            db.execute("INSERT INTO meta VALUES('last_synced_iso',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now.isoformat(),))
        return {'conv_id': conv_id, 'new_messages': new, 'messages': len(ordered), 'episodes': len(chunks)}

    def query(self, q: str, limit: int = 8, conv_filter: str | None = None, since_date: str | None = None) -> dict:
        if not isinstance(q, str) or not 1 <= limit <= 100:
            raise ValueError('query must be a string and limit must be between 1 and 100')
        if since_date:
            from datetime import date
            if date.fromisoformat(since_date).isoformat() != since_date:
                raise ValueError('since_date must be YYYY-MM-DD')
        stopwords = set(fold_vi('tôi tao t m mày cậu ấy ông bạn hỏi trả lời gì về của có không kh ko chưa đã đang rồi xem check giúp hôm trước qua nay là thì mà với cho để cái này kia đó ở trên dưới trong vào ra nhé nha á ạ ừ đi').split())
        tokens = list(dict.fromkeys(t for t in re.findall(r'[^\W_]+', fold_vi(q)) if t not in stopwords))[:64]
        search_text = ' '.join(tokens)
        expansions, matches, paths = [], [], {}
        academic = ('thay', 'co', 'do an', 'yeu cau', 'bao cao', 'thi', 'lab')
        with self._db() as db:
            nodes = {r['id']: dict(r) for r in db.execute('SELECT * FROM nodes')}
            vn_surnames = {'nguyen', 'tran', 'le', 'pham', 'huynh', 'hoang', 'phan', 'vu', 'vo', 'dang', 'bui', 'do', 'ho', 'ngo', 'duong', 'ly'}
            raw_matches = []
            for node in nodes.values():
                aliases = json.loads(node['aliases'])
                hit_aliases = [a for a in aliases if contains(search_text, a)]
                if not hit_aliases:
                    continue
                # Avoid matching multi-word persons solely by a common Vietnamese surname
                if node['kind'] == 'person' and len(node['label_ascii'].split()) >= 2:
                    hit_aliases = [a for a in hit_aliases if not (len(a.split()) == 1 and a in vn_surnames)]
                    if not hit_aliases:
                        continue
                raw_matches.append((node | {'aliases': aliases}, hit_aliases))
            covered_lecturer_tokens = {
                tok
                for n, hits in raw_matches
                if n['kind'] == 'lecturer'
                for h in hits if len(h.split()) >= 2
                for tok in h.split()
            }
            for node, hit_aliases in raw_matches:
                if node['kind'] in ('person', 'conv') and all(len(a.split()) == 1 and a in covered_lecturer_tokens for a in hit_aliases):
                    continue
                matches.append(node)
            adjacency = {}
            for edge in db.execute('SELECT src,dst,rel FROM edges'):
                src, dst, rel = edge
                adjacency.setdefault(src, []).append((dst, rel))
                adjacency.setdefault(dst, []).append((src, 'reverse '+rel))
            lecturer_courses = set()
            for node in matches:
                root = node['id']
                frontier, seen = [(root, root)], {root}
                paths.setdefault(root, []).append(root)
                for depth in range(2):
                    next_frontier = []
                    for current, path in frontier:
                        for dst, rel in adjacency.get(current, []):
                            if dst in seen:
                                continue
                            seen.add(dst)
                            expanded = f'{path} --{rel}--> {dst}'
                            expansions.append(expanded)
                            paths.setdefault(dst, []).append(expanded)
                            next_frontier.append((dst, expanded))
                            if node['kind'] == 'lecturer' and dst.startswith('course:'):
                                lecturer_courses.add(dst.split(':', 1)[1])
                    frontier = next_frontier
            linked_convs = {id[5:] for id in paths if id.startswith('conv:')}
            linked_courses = {id[7:] for id in paths if id.startswith('course:')}
            person_aliases = {a for n in matches if n['kind'] in ('person', 'conv') for a in n['aliases']}
            lecturer_match = any(n['kind'] == 'lecturer' for n in matches)
            fts_terms = list(dict.fromkeys(tokens + (list(academic) if lecturer_match else [])))
            fts_scores = {}
            if fts_terms:
                # Only quoted literal phrases reach MATCH; punctuation never becomes FTS syntax.
                fts_query = ' OR '.join('"'+t.replace('"', '""')+'"' for t in fts_terms)
                fts_scores = {r[0]: -r[1] for r in db.execute('SELECT rowid,bm25(episodes_fts) FROM episodes_fts WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) LIMIT 256', (fts_query,))}
            ids = set(fts_scores)
            for conv_id in linked_convs:
                ids.update(r[0] for r in db.execute('SELECT id FROM episodes WHERE conv_id=? ORDER BY end_ts DESC LIMIT 80', (conv_id,)))
            # Precompute shared-participant conv sets once per lecturer course instead of per-episode SQL.
            shared_convs_by_course = {}
            for code in lecturer_courses:
                shared_convs_by_course[code] = {
                    r[0][5:]
                    for r in db.execute(
                        "SELECT DISTINCT p.dst FROM edges p JOIN edges d ON p.src=d.src WHERE p.rel='participates_in' AND d.rel='discusses_course' AND d.dst=?",
                        ('course:'+code,),
                    )
                    if r[0].startswith('conv:')
                }
            # Batch-fetch candidate episode rows in chunks (SQLite variable limit safe).
            id_list = list(ids)
            episode_rows = []
            for start in range(0, len(id_list), 400):
                chunk = id_list[start:start+400]
                placeholders = ','.join('?' for _ in chunk)
                episode_rows.extend(db.execute(
                    f'SELECT e.*,c.title AS conv_title,c.title_ascii AS conv_title_ascii FROM episodes e JOIN conversations c USING(conv_id) WHERE e.id IN ({placeholders})',
                    chunk,
                ).fetchall())
            candidates = []
            maximum = max(fts_scores.values(), default=1) or 1
            for row in episode_rows:
                id = row['id']
                if conv_filter and fold_vi(conv_filter) not in fold_vi(row['conv_id']) and fold_vi(conv_filter) not in row['conv_title_ascii']:
                    continue
                if since_date and row['end_iso'][:10] < since_date:
                    continue
                codes = set(json.loads(row['course_codes']))
                senders = json.loads(row['senders'])
                people_text = fold_vi(' '.join(senders)+' '+row['conv_title'])
                overlap = sum(contains(row['text_ascii'], t) for t in tokens)
                score, reasons = 3*fts_scores.get(id, 0)/maximum + 2*overlap, []
                if id in fts_scores: reasons.append('FTS5 literal match')
                if overlap: reasons.append(f'{overlap} direct content tokens')
                has_person_match = bool(person_aliases) and any(contains(people_text, alias) for alias in person_aliases)
                if has_person_match:
                    score += 8
                    reasons.append('Named person/conversation match: '+', '.join(senders))
                conv_paths = paths.get('conv:'+row['conv_id'], [])
                if conv_paths:
                    score += 2
                    reasons.extend(conv_paths)
                has_course_match = bool(codes & linked_courses)
                for code in sorted(codes & linked_courses):
                    score += 4
                    reasons.extend(paths.get('course:'+code, [f'course:{code}']))
                # A shared participant can carry course context into a DM without repeating its name.
                # Explicit other-course episodes must not inherit that inferred relevance.
                for code in sorted(lecturer_courses):
                    shared = row['conv_id'] in shared_convs_by_course.get(code, ())
                    if code in codes or (not codes and shared):
                        has_course_match = True
                        score += 6
                        reasons.extend(paths.get('course:'+code, [f'course:{code}']))
                        if not codes: reasons.append(f'course:{code} --discusses_course/shared participant--> conv:{row["conv_id"]} (inferred episode context)')
                    elif codes:
                        score -= 4
                if has_person_match and has_course_match:
                    score += 6
                    reasons.append('Joint person + course graph intersection')
                if lecturer_match:
                    boost = sum(contains(row['text_ascii'], term) for term in academic)
                    score += 1.5*boost
                    if boost: reasons.append('Implicit lecturer academic terms')
                candidates.append((score, row['end_ts'], id, dict(row), list(dict.fromkeys(reasons))))
            results = []
            for score, _, id, row, reasons in sorted(candidates, key=lambda x: (x[0], x[1], x[2]), reverse=True)[:limit]:
                messages = []
                for m in db.execute('SELECT * FROM messages WHERE episode_id=? ORDER BY send_ts,msg_id', (id,)):
                    messages.append(dict(m) | {'msgId': m['msg_id'], 'dName': m['sender'], 'sendDttm': m['send_iso'], 'message': m['text'], 'image_urls': json.loads(m['image_urls'])})
                results.append({k: row[k] for k in ('conv_id', 'conv_title', 'start_iso', 'end_iso')} | {'episode_id': id, 'score': round(score, 6), 'why_matched': reasons, 'course_codes': json.loads(row['course_codes']), 'entities': json.loads(row['entities']), 'messages': messages})
        return {'query': q, 'matched_nodes': matches, 'graph_expansions': expansions, 'graph_paths': expansions, 'results': results, 'index_stats': self.stats()}

    def stats(self):
        with self._db() as db:
            result = {name: db.execute(f'SELECT count(*) FROM {name}').fetchone()[0] for name in ('conversations', 'messages', 'episodes', 'nodes', 'edges')}
            row = db.execute("SELECT value FROM meta WHERE key='last_synced_iso'").fetchone()
            return result | {'last_synced_iso': row[0] if row else None}
