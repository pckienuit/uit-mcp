"""Optional local Zalo Desktop CDP adapter. UI reads can mark chats read."""
import asyncio
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .moodle import TZ
from .platform import cache_dir, ffmpeg_path, chmod_private_dir, chmod_private_file, desktop_notify


class _NoRedirectConnect(connect):
    def process_redirect(self, exc):
        return exc

GROUPS_JS = r"""(() => Array.from(document.querySelectorAll('#conversationListId [anim-data-id]')).map(el => ({id: el.getAttribute('anim-data-id'), title: ((el.querySelector('.conv-item-title__name') || el.querySelector('.conv-item-title') || el.querySelector('.conv-item-name') || el.querySelector('.truncate'))?.textContent || (el.innerText || '').split('\n')[0] || '').replace(/\s+/g, ' ').trim()})))()"""
MESSAGES_JS = r"""(() => {
 const el = document.querySelector('#messageViewScroll');
 if (!el) return [];
 const key = Object.keys(el).find(k => k.startsWith('__reactInternalInstance$') || k.startsWith('__reactFiber$'));
 let fiber = key ? el[key] : null;
 for (let n = 0; fiber && n < 100; n++, fiber = fiber.return) {
  if (!fiber.memoizedProps || !fiber.memoizedProps.messages) continue;
  const source = fiber.memoizedProps.messages;
  const messages = Array.isArray(source) ? source : Object.values(source);
  return JSON.parse(JSON.stringify(messages.map(m => {
   const images = new Set();
   const seen = new WeakSet();
   function scan(v, depth) {
    if (depth > 6 || v == null) return;
    if (typeof v === 'string') {
     if (/^https?:\/\//i.test(v) && /\.(jxl|png|jpe?g|webp)(?:[?/#]|$)/i.test(v)) images.add(v);
     else if (v.startsWith('{')) { try { scan(JSON.parse(v), depth+1); } catch (_) {} }
    } else if (typeof v === 'object' && !seen.has(v)) {
     seen.add(v); Object.values(v).forEach(x => scan(x, depth+1));
    }
   }
   scan(m, 0);
   return {msgId:m.msgId, dName:m.dName, sendDttm:m.sendDttm, msgType:m.msgType, originMsgType:m.originMsgType, message:m.message, imageUrls:Array.from(images)};
  }), (_,v) => typeof v === 'bigint' ? v.toString() : v));
 }
 return [];
})()"""


def match_group(title, course_codes):
    return any(re.search(r'(?<![A-Z0-9])'+re.escape(code)+r'(?![A-Z0-9])', title, re.I) for code in course_codes)


def normalize_messages(messages, limit):
    result = []
    for message in messages[-limit:]:
        stamp = message.get('sendDttm')
        try:
            if isinstance(stamp, (int, float)) or isinstance(stamp, str) and stamp.isdigit():
                value = float(stamp)
                stamp = datetime.fromtimestamp(value/1000 if value > 10**11 else value, TZ).isoformat()
            elif stamp:
                parsed = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
                stamp = (parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)).isoformat()
        except (ValueError, OSError, OverflowError):
            stamp = None
        result.append({k: message.get(k) for k in ('msgId', 'dName', 'msgType', 'originMsgType', 'message')} | {'sendDttm': stamp, 'image_urls': message.get('imageUrls', message.get('image_urls', []))})
    return result


class Zalo:
    def __init__(self, endpoint='http://127.0.0.1:19222', transport=None):
        self.endpoint, self.transport = endpoint, transport
        self.lock = asyncio.Lock()
        self.command_id = 0

    async def target(self):
        async with httpx.AsyncClient(transport=self.transport, timeout=3, trust_env=False) as client:
            response = await client.get(self.endpoint+'/json/list')
            response.raise_for_status()
            pages = response.json()
        target = next((p for p in pages if p.get('title') == 'Zalo' or 'pc-dist/index.html' in p.get('url', '')), None)
        if not target or not target.get('webSocketDebuggerUrl'):
            raise ValueError('Zalo CDP target not found')
        url = target['webSocketDebuggerUrl']
        if urlparse(url).hostname not in ('127.0.0.1', 'localhost', '::1') or urlparse(url).scheme != 'ws':
            raise ValueError('Zalo CDP websocket must be loopback')
        return url

    async def evaluate(self, socket, expression):
        self.command_id += 1
        command_id = self.command_id
        await socket.send(json.dumps({'id': command_id, 'method': 'Runtime.evaluate', 'params': {'expression': expression, 'returnByValue': True, 'awaitPromise': True}}))
        async with asyncio.timeout(10):
            async for raw in socket:
                payload = json.loads(raw)
                if payload.get('id') != command_id:
                    continue
                if payload.get('error') or payload.get('result', {}).get('exceptionDetails'):
                    raise ValueError('Zalo CDP evaluation failed')
                return payload.get('result', {}).get('result', {}).get('value')
        raise ValueError('Zalo CDP websocket closed')

    @staticmethod
    def unavailable(exc):
        return {'zalo_available': False, 'reason': f'Zalo CDP unavailable ({type(exc).__name__})'}

    async def _notify(self, message):
        await desktop_notify('UIT MCP', str(message))

    async def _user_active(self, socket):
        try:
            return bool(await self.evaluate(socket, 'document.hasFocus()'))
        except (ValueError, TimeoutError, WebSocketException):
            return False

    async def _hide_window(self, socket):
        try:
            await self.evaluate(socket, 'document.activeElement?.blur(); window.$zwindow?.hide(); true')
            await asyncio.sleep(0.15)
        except (ValueError, TimeoutError, WebSocketException):
            pass

    async def _clear_search(self, socket):
        await self.evaluate(socket, "(() => { const cs=document.querySelector('#contact-search'); const closeEl=document.querySelector('.global-search-close-btn, [data-translate-title=\\\"STR_CLOSE\\\"]') || (cs ? Array.from(cs.querySelectorAll('*')).find(x=>x.children.length===0&&(x.textContent||'').trim()==='Đóng') : null); closeEl?.click(); const i=document.querySelector('#contact-search-input'); if(i){const s=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set; s.call(i,''); i.dispatchEvent(new Event('input',{bubbles:true})); i.blur();} return true; })()")

    async def _search_input(self, socket, text, tab=None):
        ok = await self.evaluate(socket, "(() => { const i=document.querySelector('#contact-search-input'); if(!i) return false; const s=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set; s.call(i,"+json.dumps(text)+"); i.dispatchEvent(new Event('input',{bubbles:true})); return true; })()")
        if ok:
            await asyncio.sleep(0.8)
            if tab:
                await self.evaluate(socket, "(() => { const e=Array.from(document.querySelectorAll('#searchResultList *')).find(x=>x.children.length===0&&(x.textContent||'').trim()==="+json.dumps(tab)+"); e?.click(); return !!e; })()")
                await asyncio.sleep(0.5)
        return ok

    async def list_groups(self, query=None, search_all=True, hide_window=True):
        try:
            async with self.lock:
                async with _NoRedirectConnect(await self.target(), open_timeout=3, max_size=16*1024**2, proxy=None) as socket:
                    if hide_window: await self._hide_window(socket)
                    if query and search_all:
                        await self._notify(f'Đang tìm nhóm/liên hệ Zalo: {query}')
                    groups = await self.evaluate(socket, GROUPS_JS) or []
                    groups = [dict(g, source='recent') for g in groups]
                    if query and search_all:
                        try:
                            await self._search_input(socket, query, tab='Liên hệ')
                            found = await self.evaluate(socket, "(() => Array.from(document.querySelectorAll('[id^=friend-item-],[id^=group-item-],#searchResultList .conv-item')).map(e=>({id:e.id||e.getAttribute('anim-data-id'),title:(e.innerText||'').replace(/\\s+/g,' ').trim().split('\\n')[0]})).filter(x=>x.id&&x.title))()") or []
                            if isinstance(found, list): groups += [dict(g, source='search') for g in found]
                        finally:
                            try: await self._clear_search(socket)
                            except (ValueError, TimeoutError, WebSocketException): pass
            unique = {}
            for group in groups:
                if not query or query.casefold() in group.get('title','').casefold(): unique.setdefault(group['id'], group)
            return {'zalo_available': True, 'groups': list(unique.values())}
        except (httpx.HTTPError, OSError, ValueError, TimeoutError, WebSocketException) as exc:
            return self.unavailable(exc)

    async def search_messages(self, query, limit=30, contact_filter=None, hide_window=True):
        if not 1 <= limit <= 500: raise ValueError('limit must be between 1 and 500')
        try:
            async with self.lock:
                async with _NoRedirectConnect(await self.target(), open_timeout=3, max_size=16*1024**2, proxy=None) as socket:
                    try:
                        if hide_window: await self._hide_window(socket)
                        await self._notify(f'Đang tìm tin nhắn Zalo: {query}')
                        await self._search_input(socket, query)
                        await self.evaluate(socket, "(() => {const e=Array.from(document.querySelectorAll('#searchResultList *')).find(x=>x.children.length===0&&(x.textContent||'').trim()==='Tin nhắn');e?.click();return !!e})()")
                        await asyncio.sleep(1.0)
                        data = await self.evaluate(socket, """(() => {
                            const lists = document.querySelectorAll('#searchResultList');
                            const inner = lists[1] || lists[0];
                            if (!inner) return '[]';
                            const safe = (o, d=0) => {
                                if (o == null) return o;
                                if (typeof o === 'bigint') return o.toString();
                                if (typeof o !== 'object') return typeof o === 'function' ? undefined : o;
                                if (d > 3) return undefined;
                                if (Array.isArray(o)) return o.slice(0, 20).map(v => safe(v, d+1));
                                const out = {};
                                for (const k of Object.keys(o).slice(0, 30)) {
                                    if (k.startsWith('_')) continue;
                                    const val = safe(o[k], d+1);
                                    if (val !== undefined) out[k] = val;
                                }
                                return out;
                            };
                            for (const el of [inner, ...inner.querySelectorAll('div')]) {
                                const ck = Object.keys(el).find(x => x.startsWith('__reactFiber$') || x.startsWith('__reactInternalInstance$'));
                                let cf = ck ? el[ck] : null;
                                for (let j = 0; cf && j < 8; j++, cf = cf.return) {
                                    const cp = cf.memoizedProps;
                                    if (cp && Array.isArray(cp.data) && cp.data.length > 1) {
                                        return JSON.stringify(cp.data.map(x => safe(x)));
                                    }
                                }
                            }
                            return JSON.stringify(Array.from(inner.querySelectorAll('.conv-item')).map(e => ({type: 0, data: {message: {message: (e.innerText||'').replace(/\\s+/g,' ').trim()}, convName: (e.innerText||'').split('\\n')[0]}})));
                        })()""")
                        rows = json.loads(data) if isinstance(data, str) else (data or [])
                        results = []
                        for item in rows:
                            if not isinstance(item, dict) or item.get('type', 0) != 0:
                                continue
                            d = item.get('data') or item
                            msg = d.get('message') if isinstance(d.get('message'), dict) else d
                            if not isinstance(msg, dict) or msg.get('message') is None:
                                continue
                            contact = (d.get('convName') or d.get('displayName') or d.get('title') or d.get('name') or msg.get('dName') or '').strip()
                            haystack = f"{contact} {msg.get('dName') or ''} {msg.get('toUid') or ''} {msg.get('fromUid') or ''}"
                            if contact_filter and contact_filter.casefold() not in haystack.casefold():
                                continue
                            normalized = normalize_messages([msg], 1)[0]
                            results.append(normalized | {'toUid': msg.get('toUid') or d.get('toUid'), 'fromUid': msg.get('fromUid') or d.get('fromUid'), 'contact': contact})
                        return {'zalo_available': True, 'query': query, 'results': results[:limit], 'marked_read_side_effect': False}
                    finally:
                        try: await self._clear_search(socket)
                        except (ValueError, TimeoutError, WebSocketException): pass
        except (httpx.HTTPError, OSError, ValueError, TimeoutError, WebSocketException) as exc:
            return self.unavailable(exc) | {'marked_read_side_effect': False}

    async def decode_image(self, url):
        parsed = urlparse(url)
        host = parsed.hostname or ''
        if parsed.scheme != 'https' or not any(host == domain or host.endswith('.'+domain) for domain in ('zdn.vn', 'zaloapp.com', 'zalo.me', 'zmdcdn.me')):
            return {'url': url, 'decode_error': 'Image host not allowed'}
        executable = ffmpeg_path()
        if not executable:
            return {'url': url, 'decode_error': 'ffmpeg not found'}
        root = cache_dir()/'zalo_media'
        if root.is_symlink():
            return {'url': url, 'decode_error': 'ValueError'}
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        chmod_private_dir(root)
        digest = hashlib.sha256(url.encode()).hexdigest()
        source, destination = root/(digest+'.jxl'), root/(digest+'.png')
        if destination.is_symlink():
            return {'url': url, 'decode_error': 'ValueError'}
        tmp_png = None
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as public:
                async with public.stream('GET', url) as response:
                    response.raise_for_status()
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > 20*1024**2:
                            raise ValueError('Image exceeds 20 MiB')
                        chunks.append(chunk)
            payload = b''.join(chunks)
            if not (payload.startswith(b'\xff\x0a') or payload.startswith(b'\x00\x00\x00\x0cJXL \r\n\x87\n')):
                raise ValueError('Invalid JXL magic')
            from .moodle import atomic_bytes
            atomic_bytes(source, payload)
            chmod_private_file(source)
            fd, tmp_png = tempfile.mkstemp(suffix='.png', dir=root)
            os.close(fd)
            process = await asyncio.create_subprocess_exec(executable, '-v', 'error', '-y', '-i', str(source), '-frames:v', '1', tmp_png, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                await asyncio.wait_for(process.communicate(), 30)
            except TimeoutError:
                process.kill()
                await process.communicate()
                raise
            if process.returncode or not Path(tmp_png).is_file() or not Path(tmp_png).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('JXL decoding failed')
            chmod_private_file(Path(tmp_png))
            if destination.is_symlink():
                raise ValueError('PNG destination is a symlink')
            os.replace(tmp_png, destination)
            tmp_png = None
            return {'url': url, 'png_path': str(destination)}
        except (httpx.HTTPError, OSError, ValueError, TimeoutError) as exc:
            return {'url': url, 'decode_error': type(exc).__name__}
        finally:
            source.unlink(missing_ok=True)
            if tmp_png:
                Path(tmp_png).unlink(missing_ok=True)

    async def collect_for_sync(self, contacts=None, sync_course_groups=True, course_codes=None, sync_recent=8, max_scroll_pages=12, last_msg_ids=None, hide_window=True, respect_active_user=True):
        if not 0 <= sync_recent <= 100 or not 0 <= max_scroll_pages <= 25:
            raise ValueError('sync_recent must be 0..100 and max_scroll_pages must be 0..25')
        if contacts is not None and (not isinstance(contacts, list) or any(not isinstance(c, str) or not c.strip() for c in contacts)):
            raise ValueError('contacts must be a list of nonempty strings')
        last_msg_ids = last_msg_ids or {}
        output, opened_any = [], False
        try:
            async with self.lock:
                async with _NoRedirectConnect(await self.target(), open_timeout=3, max_size=16*1024**2, proxy=None) as socket:
                    if respect_active_user and await self._user_active(socket):
                        return {'zalo_available': True, 'skipped_user_active': True, 'reason': 'Zalo window is actively focused by user; skipped sync to avoid interrupting', 'groups': [], 'marked_read_side_effect': False}
                    try:
                        if hide_window: await self._hide_window(socket)
                        await self._notify('Đang đồng bộ ChatGraph Zalo...')
                        recent = await self.evaluate(socket, GROUPS_JS) or []
                        targets = {g['id']: g for g in recent[:sync_recent]}
                        if sync_course_groups:
                            targets.update({g['id']: g for g in recent if match_group(g['title'], course_codes or [])})
                        # Consume search targets while their DOM rows still exist; recent rows stay last.
                        pending = []
                        for contact in contacts or []:
                            await self._search_input(socket, contact, tab='Liên hệ')
                            found = await self.evaluate(socket, "(() => Array.from(document.querySelectorAll('[id^=friend-item-],[id^=group-item-],#searchResultList .conv-item')).map(e=>({id:e.id||e.getAttribute('anim-data-id'),title:(e.innerText||'').replace(/\\s+/g,' ').trim().split('\\n')[0]})).filter(x=>x.id))()") or []
                            from .zalo_graph import fold_vi
                            found = [g for g in found if fold_vi(contact) in fold_vi(g['title'])]
                            found.sort(key=lambda g: (fold_vi(g['title']) != fold_vi(contact), len(g['title'])))
                            if found:
                                pending.append(found[0])
                        searching = bool(contacts)
                        deduped, seen_keys = [], set()
                        for g in pending + list(targets.values()):
                            norm_id = re.sub(r'^(?:friend-item-|group-item-)', '', str(g['id']))
                            if norm_id in seen_keys or g['id'] in seen_keys:
                                continue
                            seen_keys.add(norm_id)
                            seen_keys.add(g['id'])
                            deduped.append(g)
                        prev_msg_ids = set()
                        for group in deduped:
                            if group in pending:
                                await self._search_input(socket, group['title'], tab='Liên hệ')
                                searching = True
                            elif searching:
                                await self._clear_search(socket)
                                await asyncio.sleep(0.35)
                                searching = False
                            was_open, opened_any = opened_any, True
                            clicked = await self.evaluate(socket, "(() => {const id="+json.dumps(group['id'])+";const el=Array.from(document.querySelectorAll('[anim-data-id]')).find(e=>e.getAttribute('anim-data-id')===id)||document.getElementById(id);const item=el?.querySelector('.conv-item')||el;if(!item)return false;item.click();return true})()")
                            if not clicked:
                                opened_any = was_open
                                continue
                            # Wait for React #messageViewScroll to switch away from previous conversation's messages
                            batch = []
                            for _ in range(8):
                                await asyncio.sleep(0.25)
                                batch = await self.evaluate(socket, MESSAGES_JS) or []
                                cur_ids = {str(m['msgId']) for m in batch if m.get('msgId') is not None}
                                if cur_ids and (not prev_msg_ids or cur_ids.isdisjoint(prev_msg_ids)):
                                    break
                            if prev_msg_ids and batch and {str(m['msgId']) for m in batch if m.get('msgId') is not None} <= prev_msg_ids:
                                continue
                            merged, stale = {}, 0
                            for page in range(max_scroll_pages+1):
                                if page > 0:
                                    batch = await self.evaluate(socket, MESSAGES_JS) or []
                                before = len(merged)
                                merged.update({str(m['msgId']): m for m in batch if m.get('msgId') is not None})
                                stop = last_msg_ids.get(group['id'])
                                if stop is not None and str(stop) in merged:
                                    break
                                stale = stale+1 if len(merged) == before else 0
                                if page == max_scroll_pages or stale >= 2:
                                    break
                                await self.evaluate(socket, "(() => {const e=document.querySelector('#messageViewScroll');const p=e?.parentElement;if(!p)return false;p.scrollTop=10;p.scrollTop=0;p.dispatchEvent(new Event('scroll',{bubbles:true}));return true})()")
                                await asyncio.sleep(.7)
                            if merged:
                                prev_msg_ids = set(merged.keys())
                            ordered = sorted(merged.values(), key=lambda m: str(m.get('sendDttm') or ''))
                            output.append(group | {'messages': normalize_messages(ordered, max(1, len(ordered)))})
                    finally:
                        try: await self._clear_search(socket)
                        except (ValueError, TimeoutError, WebSocketException): pass
            return {'zalo_available': True, 'groups': output, 'marked_read_side_effect': opened_any}
        except (httpx.HTTPError, OSError, ValueError, TimeoutError, WebSocketException) as exc:
            return self.unavailable(exc) | {'groups': output, 'marked_read_side_effect': opened_any}

    async def get_messages(self, group_id=None, match_courses=True, course_codes=None, limit=50, decode_images=True, contact_query=None, scroll_pages=0, since_date=None, keyword=None, hide_window=True, stop_at_msg_id: str | None = None):
        if not 1 <= limit <= 500: raise ValueError('limit must be between 1 and 500')
        if not 0 <= scroll_pages <= 25: raise ValueError('scroll_pages must be between 0 and 25')
        if scroll_pages == 0 and (since_date or keyword): scroll_pages = 10
        opened_any = False
        try:
            async with self.lock:
                async with _NoRedirectConnect(await self.target(), open_timeout=3, max_size=16*1024**2, proxy=None) as socket:
                    if hide_window: await self._hide_window(socket)
                    await self._notify(f'Đang đọc tin nhắn Zalo{": " + (contact_query or group_id) if (contact_query or group_id) else ""}')
                    groups = await self.evaluate(socket, GROUPS_JS) or []
                    used_search = False
                    try:
                        if contact_query or (group_id is not None and not any(g['id'] == group_id for g in groups)):
                            term = contact_query or group_id
                            used_search = True
                            await self._search_input(socket, term, tab='Liên hệ')
                            found = await self.evaluate(socket, "(() => Array.from(document.querySelectorAll('[id^=friend-item-],[id^=group-item-],#searchResultList .conv-item')).map(e=>({id:e.id||e.getAttribute('anim-data-id'),title:(e.innerText||'').replace(/\\s+/g,' ').trim().split('\\n')[0]})).filter(x=>x.id))()") or []
                            if contact_query:
                                found.sort(key=lambda g: (contact_query.casefold() not in g['title'].casefold(), abs(len(g['title'])-len(contact_query))))
                                groups = found[:1]
                            else:
                                groups = [g for g in found if g['id'] == group_id] or found[:1]
                        elif group_id is not None:
                            groups = [g for g in groups if g['id'] == group_id]
                        elif match_courses:
                            groups = [g for g in groups if match_group(g['title'], course_codes or [])]
                        else:
                            groups = [{'id': None, 'title': 'Current conversation'}]
                        output = []
                        for group in groups:
                            if group['id'] is not None:
                                was_open = opened_any
                                opened_any = True
                                clicked = await self.evaluate(socket, "(() => {const id="+json.dumps(group['id'])+";const el=Array.from(document.querySelectorAll('[anim-data-id]')).find(e=>e.getAttribute('anim-data-id')===id)||document.getElementById(id);const item=el?.querySelector('.conv-item')||el;if(!item)return false;item.click();return true})()")
                                if not clicked:
                                    opened_any = was_open
                                    continue
                                if hide_window:
                                    await self._hide_window(socket)
                                await asyncio.sleep(.6)
                            merged = {}
                            pages = scroll_pages if group['id'] is not None else 0
                            stale = 0
                            for page in range(pages+1):
                                batch = await self.evaluate(socket, MESSAGES_JS) or []
                                before = len(merged)
                                for item in batch:
                                    if item.get('msgId') is not None:
                                        merged[str(item['msgId'])] = item
                                if stop_at_msg_id is not None and str(stop_at_msg_id) in merged:
                                    break
                                if since_date and batch:
                                    oldest = normalize_messages(sorted(batch, key=lambda x: str(x.get('sendDttm') or '')), 1)[0].get('sendDttm')
                                    if oldest and oldest[:10] < since_date:
                                        break
                                if len(merged) == before:
                                    stale += 1
                                else:
                                    stale = 0
                                if page >= pages or stale >= 2:
                                    break
                                await self.evaluate(socket, "(() => {const e=document.querySelector('#messageViewScroll');const p=e?.parentElement;if(!p)return false;p.scrollTop=10;p.scrollTop=0;p.dispatchEvent(new Event('scroll',{bubbles:true}));return true})()")
                                await asyncio.sleep(.7)
                            ordered = sorted(merged.values(), key=lambda m: str(m.get('sendDttm') or ''))
                            messages = normalize_messages(ordered, max(1, len(ordered)))
                            if since_date:
                                messages = [m for m in messages if not m['sendDttm'] or m['sendDttm'][:10] >= since_date]
                            if keyword:
                                indexes = [i for i, m in enumerate(messages) if keyword.casefold() in json.dumps(m.get('message'), ensure_ascii=False).casefold()]
                                keep = {j for i in indexes for j in range(max(0, i-2), min(len(messages), i+3))}
                                messages = [m for i, m in enumerate(messages) if i in keep]
                            output.append({**group, 'messages': messages[-limit:]})
                    finally:
                        if used_search:
                            try: await self._clear_search(socket)
                            except (ValueError, TimeoutError, WebSocketException): pass
            if decode_images:
                for group in output:
                    for message in group['messages']:
                        images = [u for u in message['image_urls'] if re.search(r'\.jxl(?:[?#]|$)', u, re.I)]
                        message['decoded_images'] = [await self.decode_image(u) for u in images]
            return {'zalo_available': True, 'groups': output, 'marked_read_side_effect': opened_any}
        except (httpx.HTTPError,OSError,ValueError,TimeoutError,WebSocketException) as exc:
            return self.unavailable(exc) | {'marked_read_side_effect':opened_any}
