"""UIT Portal schedule, exams, grades, public notices."""
import asyncio
import io
import re
from datetime import date, timedelta
from urllib.parse import urljoin

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
import xml.etree.ElementTree as ET
import zipfile

import httpx

from .platform import faculty_notice_url
from .auth import PORTAL, AuthError, TTLCache, parse_html


def academic_year(semester, rows):
    try:
        start = date.fromisoformat(rows[0]['startDate'][:10])
        return start.year if semester == 1 or start.month > 8 else start.year-1
    except (IndexError, KeyError, TypeError, ValueError):
        today = date.today()
        return today.year if today.month >= 9 else today.year-1


def excel_rows(data):
    if data.lstrip().startswith(b'<'):
        raise ValueError('HTML login page received instead of XLSX')
    if not data.startswith(b'PK\x03\x04'):
        raise ValueError('Invalid XLSX magic bytes')
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            return [[v.strftime('%d/%m/%Y') if isinstance(v, date) else str(v) if v is not None else '' for v in row] for sheet in workbook for row in sheet.iter_rows(values_only=True)]
        finally:
            workbook.close()
    except (zipfile.BadZipFile, InvalidFileException, KeyError, ET.ParseError, OSError, ValueError):
        raise ValueError('Invalid XLSX workbook') from None


def parse_notices(text, base=PORTAL, source='portal'):
    # ponytail: SSR listings only; no JavaScript pagination.
    articles = re.findall(r'<article\b[^>]*>(.*?)</article>', text, re.S | re.I) or [text]
    result, seen = [], set()
    for article in articles:
        parsed = parse_html(article)
        stamp = re.search(r'<time\b[^>]*datetime=[\"\']([^\"\']+)', article, re.I)
        for href, title in parsed.links:
            url = urljoin(base, href)
            if not title or url in seen or (source == 'portal' and '/bai-viet/' not in url):
                continue
            seen.add(url)
            result.append({'title': title, 'url': url, 'date': stamp[1][:10] if stamp else None, 'source': source})
    return result


class Portal:
    def __init__(self, auth):
        self.auth, self.cache = auth, TTLCache()

    async def api(self, path, method='GET', **kwargs):
        for attempt in range(2):
            await self.auth.portal_login()
            try:
                response = await self.auth.request(method, PORTAL+path, **kwargs)
            except AuthError:
                if attempt == 0 and not self.auth.portal_ready:
                    continue
                raise
            if 'application/json' not in response.headers.get('content-type', ''):
                self.auth.portal_ready = False
                if attempt == 0:
                    continue
                raise ValueError('Portal returned non-JSON; session may have expired')
            return response.json()
        raise ValueError('Portal returned non-JSON; session may have expired')

    async def registration(self, refresh=False):
        return await self.cache.get('registration', lambda: self.api('/api/sinh-vien/tkb/dang-ky'), refresh)

    async def tkb(self, start_date=None, weeks=1, refresh=False):
        if not 1 <= weeks <= 26:
            raise ValueError('weeks must be between 1 and 26')
        start = date.fromisoformat(start_date) if start_date else date.today()
        start -= timedelta(days=start.weekday())
        async def load():
            reg = await self.registration(refresh)
            semester, year_id = reg['hocKy'], reg['yearId']
            year = academic_year(semester, reg.get('rows', []))
            results = await asyncio.gather(*(self.api('/api/sinh-vien/tkb', params={'hocKy': semester, 'yearId': year_id, 'namHoc': year, 'startDate': (start+timedelta(weeks=i)).isoformat()}) for i in range(weeks)))
            return {'start_date': start.isoformat(), 'hocKy': semester, 'yearId': year_id, 'namHoc': year, 'weeks': results, 'tiets': [t for w in results for t in w.get('tiets', [])]}
        return await self.cache.get(('tkb', str(start), weeks), load, refresh)

    async def exams(self, refresh=False):
        async def load():
            data, reg = await asyncio.gather(self.api('/api/sv/exam-schedule', 'POST', json={}), self.registration(refresh))
            items = data.get('items', [])
            reg_codes = {r['code'].upper() for r in reg.get('rows', []) if r.get('code')}
            reg_subjects = {r['subjectCode'].upper() for r in reg.get('rows', []) if r.get('subjectCode')}
            current_items = [
                i for i in items
                if not reg_codes
                or ((i.get('section_class_code') or '').upper() in reg_codes)
                or (not i.get('section_class_code') and (i.get('subject_code') or '').upper() in reg_subjects)
            ]
            codes = {i['subject_code'] for i in current_items}
            theory = {r['subjectCode'] for r in reg.get('rows', []) if r.get('methodCode') == 'LT'}
            warnings = [f'Missing theory exam: {code}' for code in sorted(theory-codes)]
            checks, attachments = [], []
            try:
                year = academic_year(reg.get('hocKy', 1), reg.get('rows', []))
                year_slug = f'{year}-{year+1}'
                listing = await self.auth.request('GET', PORTAL+'/bai-viet', params={'q': 'lịch thi'})
                candidates = [a for a in parse_notices(listing.text) if 'lich-thi' in a['url']]
                filtered = [a for a in candidates if year_slug in a['url'] and not any(skip in a['url'] for skip in ('lien-thong', 'vb2'))]
                selected = (filtered or candidates)[:3]
                for article in selected:
                    page = await self.auth.request('GET', article['url'])
                    for href, name in parse_html(page.text).links:
                        if '/media/ums.portal.announcement.file/' not in href and not name.lower().endswith('.xlsx'):
                            continue
                        url = urljoin(PORTAL, href)
                        try:
                            raw_bytes = (await self.auth.request('GET', url)).content
                            if not raw_bytes.startswith(b'PK\x03\x04') and name.lower().endswith('.pdf'):
                                continue
                            rows = excel_rows(raw_bytes)
                            checks.extend(rows)
                            attachments.append(url)
                        except (AuthError, ValueError, OSError, httpx.HTTPError) as exc:
                            warnings.append(f'Excel cross-check unavailable: {type(exc).__name__}')
            except (AuthError, ValueError, OSError, httpx.HTTPError) as exc:
                warnings.append(f'Excel cross-check unavailable: {type(exc).__name__}')
            matched, differences = [], []
            for item in current_items:
                code = item['subject_code']
                sec = (item.get('section_class_code') or '').strip().upper()
                if sec:
                    rows = [r for r in checks if any(sec == c.strip().upper() for c in r)]
                else:
                    rows = [r for r in checks if any(code == c.strip() or code in c.split() for c in r)]
                if rows:
                    matched.append(sec or code)
                    exam_date = item.get('date', '')
                    if exam_date and not any(exam_date in ' '.join(r) for r in rows):
                        differences.append({'subject_code': code, 'section_class_code': sec, 'portal_date': exam_date, 'excel_rows': [[c for c in r if c][:12] for r in rows[:3]]})
            return {**data, 'current_items': current_items, 'warnings': warnings, 'excel_cross_check': {'matched': sorted(set(matched)), 'differences': differences, 'attachments': attachments, 'available': bool(checks)}}
        return await self.cache.get('exams', load, refresh)

    async def grades(self, refresh=False):
        return await self.cache.get('grades', lambda: self.api('/api/sinh-vien/bang-diem'), refresh)

    async def notices(self, limit=20, refresh=False):
        if not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        async def load():
            portal = await self.auth.request('GET', PORTAL+'/bai-viet', params={'category': 'thong-bao-nghi-bu'})
            # Public fetch deliberately carries no UIT session cookies.
            faculty_notices = []
            url = faculty_notice_url()
            if url:
                try:
                    async with httpx.AsyncClient(transport=self.auth.transport, timeout=20) as public:
                        response = await public.get(url)
                        response.raise_for_status()
                        faculty_notices = parse_notices(response.text, url, 'faculty')
                except (httpx.HTTPError, OSError):
                    pass
            return parse_notices(portal.text)+faculty_notices
        return (await self.cache.get('notices', load, refresh))[:limit]
