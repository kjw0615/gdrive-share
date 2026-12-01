"""Synology NAS file sharing: Flask WSGI application for Vercel and local development.

The NAS shared-folder link (NAS_SHARE_URL) is the only data source. Files are listed through the
public link's File Station API and streamed through this server, so the NAS itself never has to
be exposed beyond that one link.
"""
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import time
from collections import deque
from datetime import datetime, timezone, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener

from flask import Flask, Response, g, has_request_context, jsonify, redirect, request, send_from_directory, stream_with_context
from werkzeug.exceptions import HTTPException

from drive_cache import DriveCache


def load_config():
    if os.getenv('VERCEL'):
        return
    config = Path(__file__).with_name('.env')
    if config.exists():
        for line in config.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            name, value = name.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if name in ('NAS_SHARE_URL', 'PORT'):
                os.environ.setdefault(name, value)


def parse_share_url(value):
    """Return (base url, sharing id, shared folder name or '') for a Synology share link."""
    parsed = urlparse(value.strip())
    if parsed.hostname and parsed.hostname.endswith('gofile.me'):
        raise ValueError('gofile.me 짧은 주소는 지원하지 않습니다. 원래 주소(https://내주소:5001/sharing/… 또는 /fsdownload/…)를 입력하세요.')
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('NAS_SHARE_URL에는 NAS의 공유 링크 주소를 입력하세요.')
    match = re.fullmatch(r'/(?:fsdownload|sharing)/([A-Za-z0-9_-]{1,100})(?:/([^/]+))?/?', parsed.path)
    if not match:
        raise ValueError('NAS_SHARE_URL 형식이 올바르지 않습니다. (예: https://내주소:5001/sharing/AbCdEf)')
    return f'{parsed.scheme}://{parsed.netloc}', match.group(1), unquote(match.group(2) or '')


load_config()
SHARE_URL = os.getenv('NAS_SHARE_URL', '').strip()
if os.getenv('VERCEL') and not SHARE_URL:
    raise ValueError('Vercel에서 NAS_SHARE_URL 환경변수를 설정하세요.')
LIVE = bool(SHARE_URL)
BASE, SID, ROOT_NAME = parse_share_url(SHARE_URL) if LIVE else ('', '', '')

FOLDER = 'application/vnd.google-apps.folder'  # the front-end's folder marker
HIDDEN = {'desktop.ini', 'thumbs.db', '.ds_store'}
DEMO = {
    '': [dict(name='안내 자료', folder=True), dict(name='시작 안내.txt', size=120)],
    '안내 자료': [dict(name='폴더 탐색 예제.txt', size=80)],
}

DRIVE_CACHE = DriveCache()
JAR = CookieJar()
OPENER = build_opener(HTTPCookieProcessor(JAR))
CGI = BASE + '/fsdownload/webapi/entry.cgi'
CACHED_ENDPOINTS = ('files', 'search', 'share_files', 'share_tree', 'share_file')


# ---------------------------------------------------------------- NAS access

def login():
    """The share page hands out the sharing_sid cookie that every API call needs."""
    JAR.clear()
    with OPENER.open(Request(BASE + '/sharing/' + SID), timeout=10) as response:
        response.read(1)


def has_session():
    return any(cookie.name == 'sharing_sid' for cookie in JAR)


def nas_call(params):
    for attempt in (0, 1):
        if attempt or not has_session():
            login()
        body = urlencode(dict(params, _sharing_id=json.dumps(SID))).encode()
        with OPENER.open(Request(CGI, data=body, headers={'X-SYNO-SHARING': SID}), timeout=10) as response:
            data = json.load(response)
        if data.get('success'):
            return data['data']
    raise ValueError(f'NAS에서 목록을 가져오지 못했습니다. (코드 {data.get("error", {}).get("code", "?")}) 공유 링크가 유효한지 확인하세요.')


def fetch_children(rel):
    """Direct children of a path under the shared folder (hidden system entries removed)."""
    if not LIVE:
        return [dict(name=x['name'], isdir=x.get('folder', False), size=x.get('size')) for x in DEMO.get(rel, [])]
    folder = '/' + ROOT_NAME + ('/' + rel if rel else '')
    items, offset = [], 0
    while True:
        data = nas_call({
            'api': 'SYNO.FolderSharing.List', 'method': 'list', 'version': '2',
            'folder_path': json.dumps(folder, ensure_ascii=False), 'offset': offset, 'limit': 1000,
            'sort_by': '"name"', 'sort_direction': '"ASC"', 'action': '"enum"',
            'filetype': '"all"', 'additional': '["size"]'})
        files = data.get('files', [])
        for entry in files:
            name = entry['name']
            if name.lower() in HIDDEN or name.startswith('@') or name.lower().startswith('#recycle'):
                continue
            items.append(dict(name=name, isdir=bool(entry.get('isdir')),
                              size=None if entry.get('isdir') else entry.get('additional', {}).get('size')))
        offset += len(files)
        if not files or offset >= data.get('total', 0):
            return items


def raw_children(rel):
    if has_request_context() and request.endpoint in CACHED_ENDPOINTS:
        return DRIVE_CACHE.fetch((SHARE_URL, rel), lambda: fetch_children(rel), fresh=request.args.get('fresh') == '1')
    return fetch_children(rel)


def guess_mime(name):
    return mimetypes.guess_type(name)[0] or 'application/octet-stream'


def can_open(item):
    mime = item['mimeType']
    return (mime in ('application/pdf', 'text/plain', 'text/csv')
            or (mime.startswith(('image/', 'audio/', 'video/')) and mime != 'image/svg+xml'))


def list_children(rel):
    if has_request_context():
        cache = g.setdefault('folder_cache', {})
        if rel not in cache:
            cache[rel] = build_items(rel)
        return [dict(item) for item in cache[rel]]
    return build_items(rel)


def build_items(rel):
    items = []
    for entry in raw_children(rel):
        path = rel + '/' + entry['name'] if rel else entry['name']
        item = dict(id=path, path=path, name=entry['name'],
                    mimeType=FOLDER if entry['isdir'] else guess_mime(entry['name']), downloadFormat='')
        if not entry['isdir'] and entry['size'] is not None:
            item['size'] = str(entry['size'])
        item['canOpen'] = item['mimeType'] != FOLDER and can_open(item)
        items.append(item)
    items.sort(key=lambda x: (x['mimeType'] != FOLDER, x['name'].casefold()))
    return items


def clean_path(path):
    """A path relative to the shared folder, e.g. 'shi/응용1일차'. Empty means the root."""
    if not isinstance(path, str) or len(path) > 2000:
        raise ValueError('폴더 경로가 올바르지 않습니다.')
    if not path:
        return ''
    parts = path.split('/')
    if len(parts) > 100 or any(p in ('', '.', '..') or '\\' in p or re.search(r'[\x00-\x1f]', p) for p in parts):
        raise ValueError('폴더 경로가 올바르지 않습니다. 자료실 첫 화면에서 다시 열어 주세요.')
    return path


def lookup(path):
    """The item at a path, verified against its parent's listing (the root is a folder)."""
    path = clean_path(path)
    if not path:
        return dict(id='', path='', name=ROOT_NAME or '자료실', mimeType=FOLDER)
    parent, _, name = path.rpartition('/')
    for item in list_children(parent):
        if item['name'] == name:
            return item
    raise ValueError('공유 폴더에서 자료를 찾을 수 없습니다. 이동 또는 삭제 여부를 확인하세요.')


def breadcrumbs(path, base='', base_name='자료실'):
    """Crumbs from `base` down to `path`; `path` must be `base` or below it."""
    path = clean_path(path)
    if base and path != base and not path.startswith(base + '/'):
        raise ValueError('폴더 경로가 올바르지 않습니다.')
    trail = [dict(id=base, name=base_name, path=base)]
    current = base
    for part in (path[len(base):].strip('/').split('/') if path != base else []):
        current = current + '/' + part if current else part
        trail.append(dict(id=current, name=part, path=current))
    return trail


def folder_at(path, base='', base_name='자료실'):
    trail = breadcrumbs(path, base, base_name)
    item = lookup(path)
    if item['mimeType'] != FOLDER:
        raise ValueError('폴더가 아닙니다.')
    return trail, item


def file_at(path, base=''):
    path = clean_path(path)
    if not path or (base and not path.startswith(base + '/')):
        raise ValueError('파일 경로가 올바르지 않습니다.')
    item = lookup(path)
    if item['mimeType'] == FOLDER:
        raise ValueError('폴더를 선택하고 선택 다운로드를 사용하세요.')
    return item


def nas_download(path):
    name = path.rsplit('/', 1)[-1]
    target = '/' + ROOT_NAME + '/' + path
    for attempt in (0, 1):
        if attempt or not has_session():
            login()
        query = urlencode({'api': 'SYNO.FolderSharing.Download', 'version': '2', 'method': 'download', 'mode': 'download',
                           '_sharing_id': json.dumps(SID), 'path': json.dumps([target], ensure_ascii=False)})
        upstream = OPENER.open(Request(CGI + '/' + quote(name) + '?' + query, headers={'X-SYNO-SHARING': SID}), timeout=15)
        if upstream.headers.get_content_type() != 'application/json':
            return upstream
        upstream.close()
    raise ValueError('NAS에서 파일을 가져오지 못했습니다.')


def send_file(item, disposition):
    """Stream a file from the NAS to the browser."""
    if not LIVE:
        body = ('예시 파일: ' + item['name']).encode()
        upstream, length = None, str(len(body))
    else:
        upstream = nas_download(item['path'])
        length = upstream.headers.get('Content-Length')

    def chunks():
        if upstream is None:
            yield body
            return
        with upstream:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
    mime = item['mimeType'] if disposition == 'inline' else 'application/octet-stream'
    response = Response(stream_with_context(chunks()), mimetype=mime)
    if length:
        response.headers['Content-Length'] = length
    response.headers['Content-Disposition'] = disposition + '; filename="download"; filename*=UTF-8\'\'' + quote(item['name'])
    if disposition == 'inline':
        response.headers['Content-Security-Policy'] = 'sandbox'
    return response


# ---------------------------------------------------------------- pages and library

app = Flask(__name__, static_folder=None)
app.json.ensure_ascii = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


@app.after_request
def response_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    return response


def page(name):
    return Response(Path(__file__).with_name(name).read_bytes(), mimetype='text/html')


@app.get('/')
def index():
    return page('home.html')


@app.get('/hub')
def hub():
    return redirect('/', code=302)


# Keep the full library available without listing it on the home page.
@app.get('/library')
def library():
    return page('index.html')


@app.get('/api/files')
def files():
    trail, _ = folder_at(request.args.get('path', ''))
    return jsonify(files=list_children(trail[-1]['path']), breadcrumbs=trail, demo=not LIVE)


@app.get('/open')
def open_file():
    item = file_at(request.args.get('path') or request.args.get('id', ''))
    if not item['canOpen']:
        raise ValueError('이 파일 형식은 바로열기를 지원하지 않습니다.')
    return send_file(item, 'inline')


@app.get('/download')
def download():
    return send_file(file_at(request.args.get('path') or request.args.get('id', '')), 'attachment')


# Cursors are signed; clients cannot substitute a folder outside the checked tree.
SEARCH_SECRET = hashlib.sha256(('jw-share:' + (SHARE_URL or secrets.token_hex(32))).encode()).digest()


def encode_cursor(state):
    payload = base64.urlsafe_b64encode(json.dumps(state, ensure_ascii=False).encode()).decode()
    return payload + '.' + hmac.new(SEARCH_SECRET, payload.encode(), hashlib.sha256).hexdigest()


def decode_cursor(token):
    if not isinstance(token, str) or len(token) > 200000:
        raise ValueError('검색 경로가 너무 큽니다. 하위 폴더에서 검색해 주세요.')
    try:
        payload, signature = token.rsplit('.', 1)
        expected = hmac.new(SEARCH_SECRET, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        state = json.loads(base64.urlsafe_b64decode(payload))
        if time.time() - state['created'] > 900:
            raise ValueError()
        return state
    except Exception:
        raise ValueError('검색 정보가 만료되었거나 올바르지 않습니다. 다시 검색해 주세요.') from None


@app.post('/api/search')
def search():
    data = request.get_json(silent=True) or {}
    query = data.get('query', '')
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
        raise ValueError('검색어를 1~200자로 입력하세요.')
    query = query.strip().casefold()
    cursor = data.get('cursor')
    if cursor:
        state = decode_cursor(cursor)
        if state.get('kind') != 'search' or state.get('query') != query:
            raise ValueError('검색어가 변경되었습니다. 다시 검색해 주세요.')
    else:
        trail, _ = folder_at(data.get('path') or '')
        state = dict(kind='search', query=query, queue=[[trail[-1]['path'], ' / '.join(x['name'] for x in trail)]], created=time.time())
    queue = deque(state['queue'])
    matches = []
    for _ in range(4):
        if not queue:
            break
        path, label = queue.popleft()
        clean_path(path)
        for original in list_children(path):
            item = dict(original, location=label)
            if query in item['name'].casefold():
                matches.append(item)
            if item['mimeType'] == FOLDER:
                if len(item['path'].split('/')) >= 99:
                    raise ValueError('폴더가 너무 깊습니다. 하위 폴더에서 검색해 주세요.')
                queue.append([item['path'], label + ' / ' + item['name']])
    state['queue'] = list(queue)
    token = encode_cursor(state) if queue else None
    if token and len(token) > 200000:
        raise ValueError('검색 범위가 너무 큽니다. 하위 폴더에서 검색해 주세요.')
    return jsonify(files=matches, cursor=token, complete=not queue)


def zip_name(name):
    # Windows rejects trailing dots/spaces; leading dots (.claude, .git) are fine and kept.
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', name).strip().rstrip(' .')
    return name[:180] or 'untitled'


def archive_entry(item, zip_path):
    return dict(name=zip_path, size=item.get('size'), token=encode_cursor(dict(kind='archive-file', path=item['path'], created=time.time())))


@app.post('/api/archive/manifest')
def archive_manifest():
    data = request.get_json(silent=True) or {}
    cursor = data.get('cursor')
    entries = []
    if cursor:
        state = decode_cursor(cursor)
        if state.get('kind') != 'archive':
            raise ValueError('ZIP 요청이 올바르지 않습니다.')
    else:
        selection = data.get('items')
        if not isinstance(selection, list) or not 1 <= len(selection) <= 500:
            raise ValueError('파일 또는 폴더를 1~500개 선택하세요.')
        paths = []
        for chosen in selection:
            if not isinstance(chosen, dict) or not isinstance(chosen.get('path'), str):
                raise ValueError('선택 항목이 올바르지 않습니다.')
            if chosen['path'] not in paths:
                paths.append(chosen['path'])
        # A selected parent already includes its descendants.
        paths = [p for p in paths if not any(p.startswith(other + '/') for other in paths if other != p)]
        queue, used = [], set()
        filename = 'JWStudio_' + datetime.now(timezone(timedelta(hours=9))).strftime('%Y%m%d_%H%M%S') + '_' + secrets.token_hex(4) + '.zip'
        for path in paths:
            item = lookup(path)
            if not path:
                raise ValueError('선택 항목이 올바르지 않습니다.')
            name = zip_name(item['name'])
            if len(paths) == 1 and item['mimeType'] == FOLDER:
                filename = name + '.zip'
            unique, number = name, 2
            while unique in used:
                unique = name + ' (' + str(number) + ')'
                number += 1
            used.add(unique)
            if item['mimeType'] == FOLDER:
                entries.append(dict(name=unique + '/', directory=True))
                queue.append([path, unique])
            else:
                entries.append(archive_entry(item, unique))
        state = dict(kind='archive', filename=filename, queue=queue, created=time.time(), used=[])
    queue = deque(state['queue'])
    used = set(state.get('used', []))
    for _ in range(4):
        if not queue:
            break
        path, prefix = queue.popleft()
        clean_path(path)
        for item in list_children(path):
            name = prefix + '/' + zip_name(item['name'])
            unique, number = name, 2
            while unique in used:
                unique = name + ' (' + str(number) + ')'
                number += 1
            used.add(unique)
            if item['mimeType'] == FOLDER:
                if len(item['path'].split('/')) > 100:
                    raise ValueError('폴더가 너무 깊습니다.')
                entries.append(dict(name=unique + '/', directory=True))
                queue.append([item['path'], unique])
            else:
                entries.append(archive_entry(item, unique))
    state['queue'], state['used'] = list(queue), list(used)
    token = encode_cursor(state) if queue else None
    if token and len(token) > 200000:
        raise ValueError('폴더가 너무 큽니다. 하위 폴더별로 다운로드해 주세요.')
    return jsonify(entries=entries, filename=state['filename'], cursor=token)


@app.post('/api/archive/file')
def archive_file():
    state = decode_cursor((request.get_json(silent=True) or {}).get('token'))
    if state.get('kind') != 'archive-file':
        raise ValueError('파일 요청이 올바르지 않습니다.')
    return send_file(file_at(state['path']), 'attachment')


# ---------------------------------------------------------------- /<folder name> sharing

class ShareNotFound(Exception):
    pass


def share_folder(slug):
    """The direct subfolder of the shared folder whose name is the address, e.g. /shi."""
    if not isinstance(slug, str) or not 1 <= len(slug) <= 100:
        raise ShareNotFound()
    wanted = slug.casefold()
    for item in list_children(''):
        if item['mimeType'] == FOLDER and item['name'].casefold() == wanted:
            return item
    raise ShareNotFound()


def share_current(folder):
    path = request.args.get('path') or folder['path']
    return folder_at(path, folder['path'], folder['name'])


# The address goes in the query string: non-ASCII URL paths are not reliably decoded on Vercel.
@app.get('/api/share/files')
def share_files():
    folder = share_folder(request.args.get('slug', ''))
    trail, current = share_current(folder)
    return jsonify(files=list_children(current['path']), breadcrumbs=trail)


MAX_TREE_FOLDERS, MAX_TREE_FILES = 150, 1000


@app.get('/api/share/tree')
def share_tree():
    """Every file under the current folder, with its relative path, for "save to folder"."""
    folder = share_folder(request.args.get('slug', ''))
    _, current = share_current(folder)
    dirs, files = [], []
    queue, seen = deque([(current['path'], '')]), 0
    while queue:
        parent, rel = queue.popleft()
        seen += 1
        if seen > MAX_TREE_FOLDERS:
            raise ValueError('폴더가 너무 많아 한 번에 저장할 수 없습니다. 하위 폴더별로 저장해 주세요.')
        for item in list_children(parent):
            name = zip_name(item['name'])
            if item['mimeType'] == FOLDER:
                dirs.append(rel + name)
                queue.append((item['path'], rel + name + '/'))
                continue
            files.append(dict(rel=rel + name, id=item['id'], path=item['path'],
                              size=int(item['size']) if item.get('size') else None))
            if len(files) > MAX_TREE_FILES:
                raise ValueError('파일이 너무 많아 한 번에 저장할 수 없습니다. 하위 폴더별로 저장해 주세요.')
    return jsonify(name=current['name'], dirs=dirs, files=files)


@app.get('/api/share/file')
@app.get('/api/share/download')
def share_file():
    folder = share_folder(request.args.get('slug', ''))
    return send_file(file_at(request.args.get('path') or request.args.get('id', ''), folder['path']), 'attachment')


# Vercel serves public/ directly; these routes also support local Flask preview.
@app.get('/<asset>')
@app.get('/<asset>/')
def brand_asset(asset):
    if asset not in ('jw-studio-logo.png', 'jw-studio-symbol.png', 'favicon-32x32.png', 'fflate.min.js', 'fflate-LICENSE.txt', 'shell.css', 'shell.js'):
        # Any other single-segment address is a share page; the page asks the API whether it exists.
        return page('share.html')
    return send_from_directory(Path(__file__).with_name('public'), asset)


@app.errorhandler(ShareNotFound)
def share_not_found(error):
    return jsonify(error='존재하지 않는 주소입니다.'), 404


@app.errorhandler(ValueError)
def invalid_request(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(HTTPError)
def nas_error(error):
    return jsonify(error=f'NAS 접근 실패 ({error.code}). 공유 링크가 유효한지 확인하세요.'), 502


@app.errorhandler(URLError)
@app.errorhandler(TimeoutError)
def network_error(error):
    return jsonify(error='NAS 연결이 지연되거나 실패했습니다. NAS가 켜져 있는지 확인하고 잠시 후 다시 시도하세요.'), 503


@app.errorhandler(HTTPException)
def http_error(error):
    return jsonify(error='페이지를 찾을 수 없습니다.' if error.code == 404 else '요청을 처리할 수 없습니다.'), error.code


@app.errorhandler(Exception)
def unexpected_error(error):
    return jsonify(error='요청을 처리할 수 없습니다. 서버 설정을 확인하세요.'), 500


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=int(os.getenv('PORT', '8000')), debug=False)
