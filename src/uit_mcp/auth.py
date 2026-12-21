"""Shared HTTP authentication, parsers, private persistence and short-lived cache."""
import asyncio
import copy
import json
import os
import re
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from .platform import cache_dir, chmod_private_dir, chmod_private_file, fchmod_private, check_no_link_chain

PORTAL = 'https://portal.uit.edu.vn'
MOODLE = 'https://courses.uit.edu.vn'
TRUSTED = {'portal.uit.edu.vn', 'courses.uit.edu.vn', 'sso.uit.edu.vn'}


class AuthError(RuntimeError):
    pass


class HTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.links, self.rows, self.blocks, self.text = [], [], [], [], []
        self.form = self.link = self.row = self.cell = self.textarea = None
        self.stack = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in ('input', 'img', 'br', 'hr', 'meta', 'link', 'source', 'area', 'base', 'col', 'embed', 'param', 'track', 'wbr'):
            self.stack.append((tag, a))
        if tag == 'form':
            self.form = {'action': a.get('action', ''), 'inputs': {}, 'types': {}}
            self.forms.append(self.form)
        elif tag in ('input', 'textarea') and self.form is not None and a.get('name'):
            name = a['name']
            self.form['inputs'][name] = a.get('value', '')
            self.form['types'][name] = a.get('type', tag)
            if tag == 'textarea':
                self.textarea = name
        if tag == 'a' and a.get('href'):
            self.link = [a['href'], []]
        if tag == 'tr':
            self.row = {'cells': [], 'links': []}
        if tag in ('td', 'th') and self.row is not None:
            self.cell = []
        if any(s in a.get('class', '').split() for s in ('modtype_label', 'activity-label', 'label', 'forumpost')):
            self.blocks.append({'text': [], 'depth': len(self.stack)})

    def handle_data(self, data):
        self.text.append(data)
        if self.link is not None:
            self.link[1].append(data)
        if self.cell is not None:
            self.cell.append(data)
        if self.textarea is not None and self.form is not None:
            self.form['inputs'][self.textarea] += data
        for block in self.blocks:
            if not block.get('closed'):
                block['text'].append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.link:
            item = (self.link[0], ' '.join(' '.join(self.link[1]).split()))
            self.links.append(item)
            if self.row is not None:
                self.row['links'].append(item)
            self.link = None
        if tag in ('td', 'th') and self.cell is not None and self.row is not None:
            self.row['cells'].append(' '.join(' '.join(self.cell).split()))
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == 'form':
            self.form = None
        if tag == 'textarea':
            self.textarea = None
        # HTML void elements do not need closing tags.
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                for block in self.blocks:
                    if block['depth'] >= i+1:
                        block['closed'] = True
                del self.stack[i:]
                break


def parse_html(text):
    parser = HTML()
    parser.feed(text)
    return parser


class TTLCache:
    def __init__(self, ttl=300, clock=time.monotonic):
        self.ttl, self.clock, self.values = ttl, clock, {}
        self.locks = {}

    async def get(self, key, load, refresh=False):
        async with self.locks.setdefault(key, asyncio.Lock()):
            stored = self.values.get(key)
            if not refresh and stored and self.clock()-stored[0] < self.ttl:
                return copy.deepcopy(stored[1])
            value = await load()
            self.values[key] = (self.clock(), copy.deepcopy(value))
            return value

    def clear(self):
        self.values.clear()


def private_write(path, content):
    path = Path(path)
    try:
        check_no_link_chain(path)
    except ValueError:
        raise AuthError('Private cache path must not contain symlinks') from None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        check_no_link_chain(path)
    except ValueError:
        raise AuthError('Private cache path must not contain symlinks') from None
    chmod_private_dir(path.parent)
    fd, name = tempfile.mkstemp(prefix='.private-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fchmod_private(stream.fileno())
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class Auth:
    def __init__(self, cookie_file=None, transport=None):
        self.cookie_file = Path(cookie_file or cache_dir()/'cookies.json')
        try:
            check_no_link_chain(self.cookie_file)
        except ValueError:
            raise AuthError('Cookie path must not contain symlinks') from None
        self.transport = transport
        self.client = httpx.AsyncClient(transport=transport, timeout=45, follow_redirects=False, headers={'User-Agent': 'uit-mcp/0.1'})
        self.lock = asyncio.Lock()
        self.portal_ready = False
        self.sesskey = self.userid = None
        if self.cookie_file.exists():
            chmod_private_file(self.cookie_file)
            chmod_private_dir(self.cookie_file.parent)
            try:
                for c in json.loads(self.cookie_file.read_text(encoding='utf-8')):
                    from http.cookiejar import Cookie
                    self.client.cookies.jar.set_cookie(Cookie(**c))
            except (ValueError, TypeError, KeyError):
                raise AuthError('Invalid cookie file') from None

    def save(self):
        fields = ('version', 'name', 'value', 'port', 'port_specified', 'domain', 'domain_specified', 'domain_initial_dot', 'path', 'path_specified', 'secure', 'expires', 'discard', 'comment', 'comment_url', 'rfc2109')
        records = []
        for c in self.client.cookies.jar:
            if c.domain.lstrip('.') in TRUSTED or c.domain.lstrip('.') == 'uit.edu.vn':
                records.append({**{k: getattr(c, k) for k in fields}, 'rest': c._rest})
        private_write(self.cookie_file, json.dumps(records))

    async def request(self, method, url, *, follow=True, **kwargs):
        for _ in range(15):
            parsed = urlparse(str(url))
            if parsed.scheme != 'https' or parsed.hostname not in TRUSTED or parsed.username or parsed.password:
                raise AuthError('Untrusted authenticated HTTP destination')
            try:
                response = await self.client.request(method, url, follow_redirects=False, **kwargs)
            except httpx.HTTPError:
                raise AuthError('UIT HTTP request failed; details withheld to protect session tokens') from None
            if follow and response.is_redirect:
                url = urljoin(str(response.url), response.headers['location'])
                if method.upper() != 'GET' and response.status_code in (307, 308) and urlparse(url).netloc != response.url.netloc.decode():
                    raise AuthError('Refused cross-origin credential/body redirect')
                if response.status_code == 303 or response.status_code in (301, 302) and method.upper() == 'POST':
                    method, kwargs = 'GET', {}
                continue
            if response.is_error:
                if response.status_code in (401, 403):
                    self.portal_ready = False
                    self.sesskey = self.userid = None
                raise AuthError(f'UIT HTTP request failed with status {response.status_code}')
            return response
        raise AuthError('Too many authentication redirects')

    async def complete_sso(self, response):
        for _ in range(2):
            text = response.text
            parsed = parse_html(text)
            challenge = re.compile(r'(?:totp|otp|captcha|webauthn|one-time-code)', re.I)
            attribute_challenge = re.compile(r'(?:name|id|class|autocomplete)\s*=\s*(?:[\"\'][^\"\']*(?:totp|otp|captcha|webauthn|one-time-code)[^\"\']*[\"\']|[^\s>]*?(?:totp|otp|captcha|webauthn|one-time-code)[^\s>]*)', re.I)
            if any(challenge.search(value) for form_data in parsed.forms for key, value in form_data['inputs'].items() for value in (key, value)) or any(challenge.search(v) for form_data in parsed.forms for v in form_data['types'].values()) or attribute_challenge.search(text) or re.search(r'one.time.password|two.factor', text, re.I):
                raise AuthError('SSO requires interactive 2FA/CAPTCHA; refused')
            form = next((f for f in parsed.forms if 'password' in f['types'].values()), None)
            if form is None:
                return response
            if urlparse(str(response.url)).hostname != 'sso.uit.edu.vn' or not {'username', 'password'} <= form['inputs'].keys():
                raise AuthError('Unrecognized SSO login form')
            action = urljoin(str(response.url), form['action'])
            if urlparse(action).hostname != 'sso.uit.edu.vn' or urlparse(action).scheme != 'https':
                raise AuthError('Untrusted SSO action')
            username, password = os.environ.get('UIT_USERNAME'), os.environ.get('UIT_PASSWORD')
            if not username or not password:
                raise AuthError('Set UIT_USERNAME and UIT_PASSWORD in process environment')
            payload = {k: v for k, v in form['inputs'].items() if form['types'].get(k) not in ('submit', 'button', 'checkbox')}
            payload.update(username=username, password=password)
            response = await self.request('POST', action, data=payload)
        raise AuthError('SSO login failed; interactive authentication may be required')

    async def portal_login(self):
        async with self.lock:
            if self.portal_ready:
                return
            response = await self.request('GET', PORTAL+'/sinh-vien/tkb')
            await self.complete_sso(response)
            check = await self.request('GET', PORTAL+'/api/sinh-vien/tkb/dang-ky')
            if 'application/json' not in check.headers.get('content-type', ''):
                raise AuthError('Portal authentication not verified')
            check.json()
            self.portal_ready = True
            self.save()

    async def moodle_login(self):
        async with self.lock:
            if self.sesskey and self.userid:
                return self.sesskey, self.userid
            response = await self.request('GET', MOODLE+'/my/')
            if not re.search(r'"sesskey"\s*:\s*"([^\"]+)"', response.text) or '/login' in str(response.url):
                login = await self.request('GET', MOODLE+'/login/index.php')
                oauth = next((url for url, _ in parse_html(login.text).links if 'auth/oauth2/login.php' in url), None)
                if not oauth:
                    raise AuthError('Moodle SSO link not found')
                await self.complete_sso(await self.request('GET', urljoin(str(login.url), oauth)))
                response = await self.request('GET', MOODLE+'/my/')
            key = re.search(r'"sesskey"\s*:\s*"([^\"]+)"', response.text)
            user = re.search(r'data-userid=[\"\'](\d+)|user/profile\.php\?id=(\d+)', response.text)
            if not key or not user or '/login' in str(response.url):
                raise AuthError('Moodle authentication not verified')
            self.sesskey, self.userid = key[1], int(user[1] or user[2])
            self.save()
            return self.sesskey, self.userid

    async def close(self):
        await self.client.aclose()
