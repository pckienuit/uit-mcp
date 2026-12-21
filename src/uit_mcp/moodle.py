"""Moodle AJAX, course parsing, safe downloads and explicit-confirm file submission."""
import asyncio
import hashlib
import io
import json
import mimetypes
import os
import re
import stat
import tempfile
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlparse, parse_qs, unquote

from .platform import courses_dir, check_no_link_chain, is_link
from .auth import MOODLE, AuthError, TTLCache, parse_html

TZ = timezone(timedelta(hours=7))
MOD_RE = re.compile(r'/mod/([a-z_]+)/view\.php\?id=(\d+)')
KEYWORDS = re.compile(r'thông báo|báo cáo|thuyết trình|nghỉ|dời|hủy|deadline|hạn chót|phòng|nhóm', re.I)
MONTHS = {name.lower(): i for i, name in enumerate(('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'), 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
DATE_RE = re.compile(r'\d{1,2}\s+tháng\s+\d{1,2}(?:\s+\d{4})?(?:,?\s+\d{1,2}:\d{2}(?:\s*[AP]M)?)?|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)(?:\s+\d{4})?(?:,?\s+\d{1,2}:\d{2}(?:\s*[AP]M)?)?|\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2})?', re.I)


def positive_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError('ID must be a positive integer')
    return value


def parse_date(text, now=None):
    now = now or datetime.now(TZ)
    found = DATE_RE.search(text or '')
    result = {'raw': text, 'iso': None, 'date_anomaly': False}
    if not found:
        return result
    value = found[0]
    try:
        vi = re.match(r'(\d+)\s+tháng\s+(\d+)(?:\s+(\d{4}))?', value, re.I)
        en = re.match(r'(\d+)\s+([A-Za-z]+)(?:\s+(\d{4}))?', value)
        if vi:
            day, month = int(vi[1]), int(vi[2])
            year = int(vi[3]) if vi[3] else now.year
        elif en:
            day, month = int(en[1]), MONTHS[en[2].lower()]
            year = int(en[3]) if en[3] else now.year
        else:
            year, month, day = map(int, value[:10].split('-'))
        clock = re.search(r'(\d{1,2}):(\d{2})\s*([AP]M)?', value, re.I)
        hour, minute = (int(clock[1]), int(clock[2])) if clock else (0, 0)
        if clock and clock[3]:
            if not 1 <= hour <= 12:
                raise ValueError('Invalid 12-hour clock')
            hour = hour % 12 + (12 if clock[3].upper() == 'PM' else 0)
        parsed = datetime(year, month, day, hour, minute, tzinfo=TZ)
        result.update(iso=parsed.isoformat(), date_anomaly=not now.year-1 <= year <= now.year+1)
    except (ValueError, KeyError):
        result['date_anomaly'] = True
    return result


def sibling_section(title, registered):
    reg_upper = [r.upper() for r in registered]
    for code in re.findall(r'\b[A-Z]{2,4}\d{3}\.[A-Z]\d+\.\d+\b', title, re.I):
        root = code.rsplit('.', 1)[0].upper()
        own = [r for r in reg_upper if r.startswith(root+'.')]
        if own and code.upper() not in own:
            return True
    course_roots = re.findall(r'\b[A-Z]{2,4}\d{3}\.[A-Z]\d+\b', title, re.I)
    for suffix in re.findall(r'(?<![A-Z0-9.])([A-Z]\d+\.\d+)\b', title, re.I):
        s_up = suffix.upper()
        base_class = s_up.split('.')[0]
        if course_roots:
            own = [r for r in reg_upper if any(r.startswith(cr.upper()+'.') for cr in course_roots)]
        else:
            own = [r for r in reg_upper if '.'+base_class+'.' in r]
        if own and not any(r.endswith('.'+s_up) for r in own):
            return True
    return False


def scan_notices(text, course_id, registered=(), course_name=''):
    parsed = parse_html(text)
    blocks = [' '.join(' '.join(b['text']).split()) for b in parsed.blocks]
    return [{'course_id': course_id, 'text': block, 'source': 'moodle', 'sibling_section': sibling_section(course_name+' '+block, registered)} for block in dict.fromkeys(blocks) if KEYWORDS.search(block)]


def validate_binary(data, filename):
    if not data or data.lstrip()[:100].lower().startswith((b'<', b'<!doctype', b'<?xml')):
        raise ValueError('Empty file or HTML login page received instead of binary')
    suffix = Path(filename).suffix.lower()
    magic = {'.pdf': b'%PDF-', '.zip': b'PK\x03\x04', '.xlsx': b'PK\x03\x04', '.pptx': b'PK\x03\x04', '.docx': b'PK\x03\x04'}
    if suffix in magic and not data.startswith(magic[suffix]):
        raise ValueError(f'Invalid magic bytes for {suffix}')
    if suffix in ('.zip', '.xlsx', '.pptx', '.docx') and not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError('Invalid ZIP container')


def extract_zip(data, directory):
    validate_binary(data, 'folder.zip')
    directory = Path(directory)
    check_no_link_chain(directory)
    directory.mkdir(parents=True, exist_ok=True)
    root = directory.resolve()
    entries = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        if len(infos) > 10000 or sum(i.file_size for i in infos) > 2*1024**3:
            raise ValueError('ZIP extraction size limit exceeded')
        for info in infos:
            name = info.filename.replace('\\', '/')
            part = PurePosixPath(name)
            target = root/name
            invalid_windows = any(':' in segment or segment.endswith(('.', ' ')) or PurePosixPath(segment).stem.upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))} for segment in part.parts)
            if part.is_absolute() or '..' in part.parts or invalid_windows or not target.resolve().is_relative_to(root) or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError('Unsafe ZIP member path or symlink')
            entries.append((info, target, name))
        for info, target, name in entries:
            current = root
            for component in PurePosixPath(name).parts[:-1 if not info.is_dir() else None]:
                current = current/component
                if is_link(current):
                    raise ValueError('Unsafe ZIP member path or symlink')
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                body = archive.read(info)
                validate_binary(body, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    raise ValueError('Unsafe ZIP member path or symlink')
                fd, temp = tempfile.mkstemp(prefix='.extract-', dir=target.parent)
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(body)
                    if target.is_symlink():
                        raise ValueError('Unsafe ZIP member path or symlink')
                    os.replace(temp, target)
                finally:
                    if os.path.exists(temp):
                        os.unlink(temp)
    return [name for info, _, name in entries if not info.is_dir()]


def safe_name(value):
    name = re.sub(r'[^\w.() -]', '_', unquote(value)).strip(' .')[:180]
    return name or 'download.bin'


def atomic_bytes(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.download-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


class Moodle:
    def __init__(self, auth):
        self.auth, self.cache = auth, TTLCache()
        self.semaphore = asyncio.Semaphore(6)
        self.submit_lock = asyncio.Lock()

    async def page(self, path, **kwargs):
        for attempt in range(2):
            await self.auth.moodle_login()
            try:
                async with self.semaphore:
                    response = await self.auth.request('GET', urljoin(MOODLE, path), **kwargs)
            except AuthError:
                if attempt == 0:
                    self.auth.sesskey = self.auth.userid = None
                    continue
                raise
            if '/login/' in str(response.url) or any('password' in f['types'].values() for f in parse_html(response.text).forms):
                self.auth.sesskey = self.auth.userid = None
                if attempt == 0:
                    continue
                raise ValueError('Moodle session expired')
            return response
        raise ValueError('Moodle session expired')

    async def ajax(self, method, args):
        for attempt in range(2):
            key, _ = await self.auth.moodle_login()
            try:
                response = await self.auth.request('POST', MOODLE+'/lib/ajax/service.php', params={'sesskey': key, 'info': method}, json=[{'index': 0, 'methodname': method, 'args': args}])
                if 'application/json' not in response.headers.get('content-type', ''):
                    raise ValueError('Moodle AJAX returned non-JSON')
                payload = response.json()
            except (AuthError, ValueError, json.JSONDecodeError):
                if attempt == 0:
                    self.auth.sesskey = self.auth.userid = None
                    continue
                raise
            if isinstance(payload, list) and payload and not payload[0].get('error'):
                return payload[0]['data']
            err = payload[0].get('exception', {}) if isinstance(payload, list) and payload else {}
            if attempt == 0 and err.get('errorcode') in ('servicerequireslogin', 'invalidsesskey'):
                self.auth.sesskey = self.auth.userid = None
                continue
            raise ValueError('Moodle AJAX request failed')
        raise ValueError('Moodle AJAX request failed')

    async def courses(self, refresh=False):
        async def load():
            data = await self.ajax('core_course_get_enrolled_courses_by_timeline_classification', {'offset': 0, 'limit': 0, 'classification': 'inprogress', 'sort': 'fullname'})
            return data.get('courses', [])
        return await self.cache.get('courses', load, refresh)

    async def notifications(self, limit=20, refresh=False):
        if not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        async def load():
            _, user = await self.auth.moodle_login()
            data = await self.ajax('message_popup_get_popup_notifications', {'useridto': int(user), 'limit': limit, 'offset': 0})
            raw = data.get('notifications', [])
            return [
                {
                    'id': n.get('id'),
                    'subject': n.get('subject'),
                    'smallmessage': (n.get('smallmessage') or '')[:300],
                    'contexturl': n.get('contexturl'),
                    'timecreated': n.get('timecreated'),
                    'timecreatedpretty': n.get('timecreatedpretty'),
                    'read': n.get('read'),
                }
                for n in raw
            ]
        return await self.cache.get(('notifications', limit), load, refresh)

    async def deadlines(self, course_id=None, include_submitted=False, refresh=False, registered=()):
        if course_id is not None:
            positive_id(course_id)
        async def load():
            courses = await self.courses(refresh)
            chosen = [c for c in courses if course_id is None or int(c['id']) == course_id]
            if course_id is not None and not chosen:
                chosen = [{'id': course_id, 'fullname': ''}]
            async def course_rows(course):
                result = []
                async def activity(kind):
                    page = await self.page(f'/mod/{kind}/index.php?id={course["id"]}')
                    for row in parse_html(page.text).rows:
                        link = next(((u, t) for u, t in row['links'] if 'view.php' in u), None)
                        if not link:
                            continue
                        text = ' | '.join(row['cells'])
                        lowered = text.lower()
                        last_cell = row['cells'][-1].strip() if row['cells'] else ''
                        quiz_graded = kind == 'quiz' and (bool(re.fullmatch(r'\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?', last_cell)) or 'chưa được chấm' in lowered)
                        negative = any(s in lowered for s in ('không có bài nộp', 'chưa có lượt', 'no submissions', 'not submitted', 'not attempted', 'chưa làm', 'chưa nộp', 'chưa thực hiện', 'chưa có lần'))
                        submitted = quiz_graded or (not negative and any(s in lowered for s in ('đã nộp', 'submitted for grading', 'đã hoàn thành', 'finished', 'completed', 'đã kết thúc')))
                        url = urljoin(str(page.url), link[0])
                        ids = parse_qs(urlparse(url).query).get('id', [])
                        if not ids:
                            continue
                        due = next((parse_date(cell) for cell in row['cells'] if DATE_RE.search(cell)), parse_date(''))
                        result.append({'course_id': course['id'], 'course_name': course.get('fullname', ''), 'cmid': int(ids[0]), 'type': kind, 'title': link[1], 'url': url, 'due': due, 'date_anomaly': due['date_anomaly'], 'submitted': submitted, 'status': text, 'sibling_section': sibling_section(course.get('fullname', '')+' '+link[1], registered)})
                await asyncio.gather(activity('assign'), activity('quiz'))
                return result
            groups = await asyncio.gather(*(course_rows(c) for c in chosen))
            return [row for group in groups for row in group]
        rows = await self.cache.get(('deadlines', course_id, tuple(registered)), load, refresh)
        return [r for r in rows if include_submitted or not r['submitted']]

    async def course_page(self, course_id):
        positive_id(course_id)
        response = await self.page(f'/course/view.php?id={course_id}')
        parsed = parse_html(response.text)
        activities, seen = [], set()
        for href, title in parsed.links:
            url = urljoin(MOODLE, href)
            match = MOD_RE.search(url)
            if match and url not in seen and urlparse(url).hostname == urlparse(MOODLE).hostname:
                seen.add(url)
                activities.append({'type': match[1], 'cmid': int(match[2]), 'title': title, 'url': url})
        return response.text, activities

    async def notices(self, course_id=None, limit=20, refresh=False, registered=()):
        if not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        if course_id is not None:
            positive_id(course_id)
        async def load():
            courses = await self.courses(refresh)
            chosen = [c for c in courses if course_id is None or int(c['id']) == course_id]
            if course_id is not None and not chosen:
                chosen = [{'id': course_id, 'fullname': ''}]
            async def scan(course):
                cid, name = course['id'], course.get('fullname', '')
                text, activities = await self.course_page(cid)
                result = scan_notices(text, cid, registered, name)
                for activity in activities:
                    if activity['type'] != 'forum':
                        continue
                    page = await self.page(activity['url'])
                    result.extend(scan_notices(page.text, cid, registered, name))
                    discussions = dict.fromkeys(urljoin(MOODLE, u) for u, _ in parse_html(page.text).links if '/mod/forum/discuss.php?' in u)
                    # ponytail: latest 20 threads per forum; increase if notice history matters.
                    for url in list(discussions)[:20]:
                        thread = await self.page(url)
                        result.extend(scan_notices(thread.text, cid, registered, name))
                return result
            groups = await asyncio.gather(*(scan(c) for c in chosen))
            deduped, seen = [], set()
            for group in groups:
                for item in group:
                    sig = (item['course_id'], item['text'][:120])
                    if sig not in seen:
                        seen.add(sig)
                        deduped.append(item)
            return deduped
        return (await self.cache.get(('notices', course_id, tuple(registered)), load, refresh))[:limit]

    async def _assignment(self, cmid):
        positive_id(cmid)
        view, edit = await asyncio.gather(self.page(f'/mod/assign/view.php?id={cmid}'), self.page(f'/mod/assign/view.php?id={cmid}&action=editsubmission'))
        parsed, form_page = parse_html(view.text), parse_html(edit.text)
        form = next((f for f in form_page.forms if 'files_filemanager' in f['inputs'] or any('onlinetext' in n for n in f['inputs'])), {'inputs': {}, 'types': {}, 'action': ''})
        fields = form['inputs']
        file_form = 'files_filemanager' in fields
        text_form = any('onlinetext' in n for n in fields)
        due = next((parse_date(' '.join(r['cells'][1:])) for r in parsed.rows if r['cells'] and re.search(r'due date|hạn (?:chót|nộp)', r['cells'][0], re.I)), parse_date(''))
        intro_match = re.search(r'<(?:div|section)\b[^>]*class=[\"\'][^\"\']*(?:activity-description|intro|no-overflow)[^\"\']*[\"\'][^>]*>(.*?)</(?:div|section)>', view.text, re.S | re.I)
        description = ' '.join(parse_html(intro_match[1]).text).strip() if intro_match else ''
        description_dates = [parse_date(m[0]) for m in DATE_RE.finditer(description)]
        title_match = re.search(r'<h[12]\b[^>]*>(.*?)</h[12]>', view.text, re.S | re.I)
        title = ' '.join(parse_html(title_match[1]).text).strip() if title_match else f'Assignment {cmid}'
        links = [{'url': urljoin(MOODLE, u), 'name': t or unquote(urlparse(u).path.rsplit('/', 1)[-1])} for u, t in parsed.links]
        submission_files = [a for a in links if '/assignsubmission_file/submission_files/' in a['url']]
        existing_online_text = any(
            'onlinetext' in k.lower()
            and (form['types'].get(k) == 'textarea' or k.lower().endswith('[text]') or k.lower() == 'onlinetext')
            and bool(' '.join(parse_html(v).text).strip())
            for k, v in fields.items()
        )
        has_existing_submission = bool(submission_files or re.search(r'đã nộp để chấm điểm|submitted for grading', ' '.join(parsed.text), re.I))
        sensitive = re.compile(r'sesskey|token|password|csrf|secret|auth', re.I)
        detail = {'cmid': cmid, 'title': title, 'due': due, 'description': description, 'description_dates': description_dates, 'description_date_discrepancy': any(d['iso'] and due['iso'] and d['iso'] != due['iso'] for d in description_dates), 'attachments': [a for a in links if '/mod_assign/introattachment/' in a['url']], 'submission_files': submission_files, 'has_existing_submission': has_existing_submission, 'existing_online_text': existing_online_text, 'form_type': 'both' if file_form and text_form else 'file' if file_form else 'onlinetext' if text_form else 'none', 'form_inputs': {k: v for k, v in fields.items() if not sensitive.search(k)}}
        return detail, form, edit.text

    async def assignment_detail(self, cmid, refresh=False):
        positive_id(cmid)
        async def load():
            return (await self._assignment(cmid))[0]
        return await self.cache.get(('assignment', cmid), load, refresh)

    async def crawl_course(self, course_id, out_dir=None, download_gdrive=False):
        positive_id(course_id)
        courses = await self.courses()
        course = next((c for c in courses if int(c['id']) == course_id), None)
        if course is None:
            raise ValueError('Course not in enrolled courses')
        code = re.search(r'\b[A-Z]{2,4}\d{3}\b', course.get('shortname', '')+' '+course.get('fullname', ''))
        root = Path(out_dir).expanduser() if out_dir else courses_dir()/(code[0] if code else str(course_id))
        check_no_link_chain(root)
        root.mkdir(parents=True, exist_ok=True)
        check_no_link_chain(root)
        _, activities = await self.course_page(course_id)
        manifest = {'course_id': course_id, 'course_name': course.get('fullname'), 'files': [], 'links': [], 'warnings': []}
        async def download(url, fallback, subdir=''):
            response = await self.auth.request('GET', url)
            filename = unquote(urlparse(str(response.url)).path.rsplit('/', 1)[-1])
            disposition = re.search(r'filename\*?=(?:UTF-8\x27\x27)?[\"\x27]?([^\"\x27;]+)', response.headers.get('content-disposition', ''), re.I)
            filename = safe_name(disposition[1] if disposition else filename if '.' in filename else fallback)
            validate_binary(response.content, filename)
            path = root/subdir/filename
            check_no_link_chain(path)
            if path.exists() and hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(response.content).digest():
                path = path.with_name(hashlib.sha256(url.encode()).hexdigest()[:8]+'-'+filename)
            atomic_bytes(path, response.content)
            manifest['files'].append({'url': url, 'path': str(path.relative_to(root)), 'bytes': len(response.content), 'sha256': hashlib.sha256(response.content).hexdigest()})
            return response.content
        for activity in activities:
            kind, cmid, url = activity['type'], activity['cmid'], activity['url']
            if kind == 'url':
                response = await self.auth.request('GET', url, follow=False)
                external = [urljoin(url, response.headers['location'])] if response.is_redirect else [urljoin(url, u) for u, _ in parse_html(response.text).links if urlparse(urljoin(url, u)).hostname != 'courses.uit.edu.vn']
                for target in external:
                    if urlparse(target).scheme not in ('https', 'http'):
                        continue
                    manifest['links'].append({'title': activity['title'], 'url': target})
                    if download_gdrive and urlparse(target).hostname == 'drive.google.com':
                        args = ['uvx', 'gdown', target, '-O', str(root/f'drive-{cmid}')+'/', '--continue', '--retries', '3']
                        if '/folders/' in target:
                            args.insert(2, '--folder')
                        process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                        try:
                            await asyncio.wait_for(process.communicate(), 120)
                        except TimeoutError:
                            process.kill()
                            await process.communicate()
                            raise ValueError('gdown timed out after 120 seconds') from None
                        if process.returncode:
                            raise ValueError('gdown failed; no external output logged')
            elif kind == 'resource':
                await download(url, activity['title'])
            elif kind == 'assign':
                for attachment in (await self.assignment_detail(cmid))['attachments']:
                    await download(attachment['url'], attachment['name'], f'assign-{cmid}')
            elif kind == 'folder':
                page = await self.page(url)
                parsed = parse_html(page.text)
                folder_form = next((f for f in parsed.forms if 'download_folder.php' in f['action']), None)
                if folder_form:
                    response = await self.auth.request('POST', urljoin(url, folder_form['action']), data=folder_form['inputs'])
                else:
                    target = next((urljoin(url, u) for u, _ in parsed.links if 'download_folder.php' in u), MOODLE+f'/mod/folder/download_folder.php?id={cmid}')
                    response = await self.auth.request('GET', target)
                names = extract_zip(response.content, root/f'folder-{cmid}')
                for name in names:
                    p = root/f'folder-{cmid}'/name
                    manifest['files'].append({'url': url, 'path': str(p.relative_to(root)), 'bytes': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()})
        atomic_bytes(root/'manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        atomic_bytes(root/'links.md', ('# External course links\n\n'+'\n'.join(f'- {link["title"]}: {link["url"]}' for link in manifest['links'])+'\n').encode())
        return {'course_id': course_id, 'out_dir': str(root), 'downloaded': len(manifest['files']), 'links': manifest['links'], 'warnings': manifest['warnings']}

    async def submit_assignment(self, cmid, files, confirm=False, replace_existing=False):
        positive_id(cmid)
        if not files or len(files) > 50:
            raise ValueError('Provide between 1 and 50 files')
        paths = [Path(p).expanduser().resolve(strict=True) for p in files]
        if any(not p.is_file() or p.stat().st_size > 200*1024**2 for p in paths):
            raise ValueError('Each upload must be a regular file no larger than 200 MiB')
        if len({p.name for p in paths}) != len(paths):
            raise ValueError('Duplicate filenames not allowed')
        contents = [p.read_bytes() for p in paths]
        preview_files = [{'path': str(p), 'name': p.name, 'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()} for p, body in zip(paths, contents)]
        async with self.submit_lock:
            detail, form, edit_text = await self._assignment(cmid)
            warnings = []
            if detail['submission_files'] or detail['has_existing_submission'] or detail['existing_online_text']:
                warnings.append('Existing submission content requires replace_existing=True')
            if detail['description_date_discrepancy']:
                warnings.append('Description dates differ from Moodle Due date')
            if detail['due']['date_anomaly']:
                warnings.append('Due date has anomalous year')
            preview = {'dry_run': not confirm, 'assignment': detail, 'files': preview_files, 'replace_existing': replace_existing, 'warnings': warnings}
            if not confirm:
                return preview
            if detail['form_type'] not in ('file', 'both'):
                raise ValueError('Assignment form does not accept files')
            if (detail['submission_files'] or detail['has_existing_submission'] or detail['existing_online_text']) and not replace_existing:
                raise ValueError('Existing submission requires replace_existing=True')
            key, _ = await self.auth.moodle_login()
            fields = dict(form['inputs'])
            itemid = fields.get('files_filemanager')
            context = fields.get('contextid') or next(iter(re.findall(r'[\"\x27]?contextid[\"\x27]?\s*:\s*(\d+)', edit_text)), None)
            repo = fields.get('repo_id')
            if not repo:
                match = re.search(r'[\"\x27]id[\"\x27]\s*:\s*(\d+)[^{}]*[\"\x27]type[\"\x27]\s*:\s*[\"\x27]upload[\"\x27]|[\"\x27]type[\"\x27]\s*:\s*[\"\x27]upload[\"\x27][^{}]*[\"\x27]id[\"\x27]\s*:\s*(\d+)', edit_text)
                repo = (match[1] or match[2]) if match else None
            client = re.search(r'[\"\x27]client_id[\"\x27]\s*:\s*[\"\x27]([^\"\x27]+)', edit_text)
            if not itemid or not context or not repo:
                raise ValueError('Moodle upload metadata incomplete; refused mutation')
            base = {'sesskey': key, 'itemid': itemid, 'filepath': '/'}
            draft = await self.auth.request('POST', MOODLE+'/repository/draftfiles_ajax.php', params={'action': 'list'}, data=base)
            draft_data = draft.json()
            if not isinstance(draft_data, dict) or 'list' not in draft_data:
                raise ValueError('Cannot inspect draft files; refused mutation')
            draft_files = draft_data['list']
            if draft_files and not replace_existing:
                raise ValueError('Existing draft files require replace_existing=True')
            # Any error after first mutation invalidates read caches too.
            try:
                for existing in draft_files:
                    if existing.get('type') == 'folder':
                        raise ValueError('Draft folders require manual removal')
                    deleted = await self.auth.request('POST', MOODLE+'/repository/draftfiles_ajax.php', params={'action': 'delete'}, data={**base, 'filename': existing['filename'], 'filepath': existing.get('filepath', '/')})
                    if deleted.json() is False or isinstance(deleted.json(), dict) and deleted.json().get('error'):
                        raise ValueError('Failed to delete existing draft file')
                for path, body in zip(paths, contents):
                    uploaded = await self.auth.request('POST', MOODLE+'/repository/repository_ajax.php', params={'action': 'upload'}, data={**base, 'repo_id': repo, 'ctx_id': context, 'savepath': '/', 'title': path.name, 'client_id': client[1] if client else '', 'accepted_types[]': '*', 'overwrite': '0'}, files={'repo_upload_file': (path.name, body, mimetypes.guess_type(path.name)[0] or 'application/octet-stream')})
                    upload_data = uploaded.json()
                    if not isinstance(upload_data, dict) or upload_data.get('error') or upload_data.get('event') == 'fileexists' or str(upload_data.get('itemid', itemid)) != str(itemid):
                        raise ValueError('Moodle upload failed')
                payload = {k: v for k, v in fields.items() if form['types'].get(k) not in ('submit', 'button')}
                payload.update(id=str(cmid), action='savesubmission', sesskey=key, submitbutton='Save changes')
                saved = await self.auth.request('POST', MOODLE+'/mod/assign/view.php', data=payload)
                if re.search(r'alert-danger|errorcode|invalidsesskey', saved.text, re.I):
                    raise ValueError('Moodle save reported an error')
                returned = (await self._assignment(cmid))[0]['submission_files']
                by_name = {unquote(urlparse(f['url']).path.rsplit('/', 1)[-1]): f for f in returned}
                if set(by_name) != {p.name for p in paths} or len(returned) != len(paths):
                    raise ValueError('SHA-256 readback failed: submitted file set differs; server may already have saved changes')
                for expected in preview_files:
                    response = await self.auth.request('GET', by_name[expected['name']]['url'])
                    if hashlib.sha256(response.content).hexdigest() != expected['sha256']:
                        raise ValueError('SHA-256 readback mismatch; server may already have saved changes')
                return {**preview, 'verified': True, 'dry_run': False}
            finally:
                self.cache.clear()
