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
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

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
            if name in ('NAS_SHARE_URL', 'PASSWORD', 'NAS_USER', 'NAS_PASSWORD', 'NAS_UPLOAD_PATH', 'PORT'):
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
PASSWORD = os.getenv('PASSWORD', '')  # library password (the /<folder> shares stay public)
NAS_USER = os.getenv('NAS_USER', '').strip()
NAS_PASSWORD = os.getenv('NAS_PASSWORD', '')
# File Station path of the shared folder, if it differs from the share link's folder name.
UPLOAD_ROOT = '/' + (os.getenv('NAS_UPLOAD_PATH', '').strip().strip('/') or ROOT_NAME)
UPLOAD_ENABLED = bool(LIVE and NAS_USER and NAS_PASSWORD)
MAX_UPLOAD = 4 * 1024 * 1024  # Vercel rejects request bodies over ~4.5MB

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
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD + 256 * 1024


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


# ---------------------------------------------------------------- library password

AUTH_COOKIE = 'jw_library'
AUTH_IDLE = 2 * 3600   # logged out after 2 hours without activity
AUTH_MAX = 12 * 3600   # and always after 12 hours
AUTH_SECRET = hashlib.sha256(('jw-auth:' + PASSWORD + ':' + SHARE_URL).encode()).digest()
LIBRARY_ENDPOINTS = {'files', 'open_file', 'download', 'search', 'archive_manifest', 'archive_file', 'upload', 'mkdir'}
FAILS = {}  # ip -> [count, first failure time]; per server instance, best effort


def auth_required():
    # Without a configured password the library stays locked, except for the local demo data.
    return LIVE or bool(PASSWORD)


def sign(payload):
    return hmac.new(AUTH_SECRET, payload.encode(), hashlib.sha256).hexdigest()


def make_token(start=None):
    now = int(time.time())
    start = start or now
    payload = f'{start}:{min(now + AUTH_IDLE, start + AUTH_MAX)}'
    return payload + '.' + sign(payload)


def read_token():
    """Return (start, expires) of a valid cookie, else None."""
    payload, _, signature = request.cookies.get(AUTH_COOKIE, '').partition('.')
    start, _, expires = payload.partition(':')
    if not (start.isdigit() and expires.isdigit()) or not hmac.compare_digest(signature, sign(payload)):
        return None
    now = time.time()
    if int(expires) <= now or int(start) + AUTH_MAX <= now:
        return None
    return int(start), int(expires)


def authed():
    if not auth_required():
        return True
    if not PASSWORD:
        return False
    return read_token() is not None


def set_auth_cookie(response, start=None):
    # No max_age: a session cookie that also disappears when the browser closes.
    response.set_cookie(AUTH_COOKIE, make_token(start), httponly=True, samesite='Lax',
                        secure=request.headers.get('X-Forwarded-Proto', request.scheme) == 'https')


@app.after_request
def extend_session(response):
    # Activity on library endpoints pushes the idle deadline forward (never past the 12 hour limit).
    if request.endpoint in LIBRARY_ENDPOINTS and PASSWORD and response.status_code < 400:
        token = read_token()
        if token and token[1] - time.time() < AUTH_IDLE - 60:
            set_auth_cookie(response, token[0])
    return response


@app.before_request
def require_login():
    if request.endpoint in LIBRARY_ENDPOINTS and not authed():
        return jsonify(error='비밀번호가 필요합니다.'), 401


@app.route('/api/auth', methods=['GET', 'POST'])
def auth():
    if request.method == 'GET':
        return jsonify(ok=authed(), configured=bool(PASSWORD) or not auth_required(), upload=UPLOAD_ENABLED)
    if not PASSWORD:
        return jsonify(ok=False, error='서버에 PASSWORD 환경변수가 설정되지 않았습니다.'), 503
    ip = (request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or request.remote_addr or '?')
    count, first = FAILS.get(ip, (0, time.time()))
    if time.time() - first > 600:
        count, first = 0, time.time()
    if count >= 5:
        return jsonify(ok=False, error='시도 횟수가 너무 많습니다. 10분 뒤에 다시 시도하세요.'), 429
    given = (request.get_json(silent=True) or {}).get('password', '')
    given = given if isinstance(given, str) else ''
    if not hmac.compare_digest(hashlib.sha256(given.encode()).digest(), hashlib.sha256(PASSWORD.encode()).digest()):
        FAILS[ip] = (count + 1, first)
        if len(FAILS) > 1000:
            FAILS.clear()
        return jsonify(ok=False, error='비밀번호가 올바르지 않습니다.'), 401
    FAILS.pop(ip, None)
    response = jsonify(ok=True, upload=UPLOAD_ENABLED)
    set_auth_cookie(response)
    return response


# ---------------------------------------------------------------- upload (needs a NAS account)

NAS_SESSION = {}


def nas_account_call(url, data, content_type='application/x-www-form-urlencoded'):
    with urlopen(Request(url, data=data, headers={'Content-Type': content_type}), timeout=25) as response:
        return json.load(response)


def nas_login():
    body = urlencode({'api': 'SYNO.API.Auth', 'version': '3', 'method': 'login', 'account': NAS_USER,
                      'passwd': NAS_PASSWORD, 'session': 'FileStation', 'format': 'sid'}).encode()
    result = nas_account_call(BASE + '/webapi/auth.cgi', body)
    if not result.get('success'):
        raise ValueError(f'NAS 계정 로그인에 실패했습니다. (코드 {result.get("error", {}).get("code", "?")}) NAS_USER와 NAS_PASSWORD를 확인하세요.')
    NAS_SESSION['sid'] = result['data']['sid']


def nas_file_call(params):
    """File Station call with the upload account; logs in again once if the session expired."""
    for attempt in (0, 1):
        if attempt or 'sid' not in NAS_SESSION:
            nas_login()
        query = urlencode(dict(params, version='2', _sid=NAS_SESSION['sid']))
        with urlopen(BASE + '/webapi/entry.cgi?' + query, timeout=20) as response:
            result = json.load(response)
        if result.get('success'):
            return result['data']
        NAS_SESSION['error'] = result.get('error', {}).get('code')
        if NAS_SESSION['error'] not in (105, 106, 107, 119):
            return None
    return None


def resolve_upload_root():
    """File Station path of the shared folder. The link only knows the folder name, not which
    NAS shared folder it lives in, so look for the one whose contents match the link's listing."""
    if os.getenv('NAS_UPLOAD_PATH', '').strip():
        return UPLOAD_ROOT
    if NAS_SESSION.get('root'):
        return NAS_SESSION['root']
    shares = nas_file_call({'api': 'SYNO.FileStation.List', 'method': 'list_share'})
    names = [x['name'] for x in (shares or {}).get('shares', [])]
    wanted = {entry['name'] for entry in fetch_children('')}
    candidates = ['/' + ROOT_NAME] + ['/' + share + '/' + ROOT_NAME for share in names]
    for candidate in candidates:
        listing = nas_file_call({'api': 'SYNO.FileStation.List', 'method': 'list', 'folder_path': candidate, 'limit': 1000})
        if listing is not None and wanted <= {x['name'] for x in listing.get('files', [])}:
            NAS_SESSION['root'] = candidate
            return candidate
    raise ValueError('NAS에서 공유 폴더 "' + ROOT_NAME + '"의 위치를 찾지 못했습니다. 업로드 계정이 접근할 수 있는 공유 폴더: '
                     + (', '.join(names) or '없음') + ' — 위치가 확인되면 NAS_UPLOAD_PATH를 지정하세요.')


def upload_name(name):
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', name or '').strip().rstrip(' .')
    if not name or name in ('.', '..') or len(name) > 200:
        raise ValueError('파일 이름이 올바르지 않습니다.')
    return name


def multipart(fields, filename, data):
    boundary = secrets.token_hex(16)
    out = b''
    for key, value in fields.items():
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
    out += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    return out, 'multipart/form-data; boundary=' + boundary


@app.post('/api/upload')
def upload():
    if not UPLOAD_ENABLED:
        raise ValueError('업로드가 설정되지 않았습니다. 서버에 NAS_USER와 NAS_PASSWORD 환경변수를 등록하세요.')
    folder = request.form.get('path', '')
    trail, _ = folder_at(folder)
    uploaded = request.files.get('file')
    if uploaded is None:
        raise ValueError('업로드할 파일을 선택하세요.')
    name = upload_name(uploaded.filename)
    data = uploaded.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise ValueError('파일은 4MB까지 업로드할 수 있습니다.')
    if any(entry['name'] == name for entry in fetch_children(trail[-1]['path'])):
        raise ValueError('같은 이름의 파일이 이미 있습니다: ' + name)
    target = resolve_upload_root() + ('/' + trail[-1]['path'] if trail[-1]['path'] else '')
    body, content_type = multipart({'path': target, 'create_parents': 'false', 'overwrite': 'false'}, name, data)
    for attempt in (0, 1):
        if attempt or 'sid' not in NAS_SESSION:
            nas_login()
        url = BASE + '/webapi/entry.cgi?' + urlencode({'api': 'SYNO.FileStation.Upload', 'version': '2', 'method': 'upload', '_sid': NAS_SESSION['sid']})
        result = nas_account_call(url, body, content_type)
        if result.get('success'):
            DRIVE_CACHE.entries.clear()
            DRIVE_CACHE.bytes = 0
            return jsonify(ok=True, name=name)
        if result.get('error', {}).get('code') not in (105, 106, 107, 119):
            break
    raise ValueError(f'NAS 업로드에 실패했습니다. (코드 {result.get("error", {}).get("code", "?")}) 계정의 쓰기 권한과 업로드 경로를 확인하세요.')


@app.post('/api/mkdir')
def mkdir():
    if not UPLOAD_ENABLED:
        raise ValueError('폴더 만들기가 설정되지 않았습니다. 서버에 NAS_USER와 NAS_PASSWORD 환경변수를 등록하세요.')
    data = request.get_json(silent=True) or {}
    trail, _ = folder_at(data.get('path') or '')
    name = upload_name(data.get('name'))
    parent = trail[-1]['path']
    if any(entry['name'].casefold() == name.casefold() for entry in fetch_children(parent)):
        raise ValueError('같은 이름의 폴더나 파일이 이미 있습니다: ' + name)
    created = nas_file_call({'api': 'SYNO.FileStation.CreateFolder', 'method': 'create', 'force_parent': 'false',
                             'folder_path': resolve_upload_root() + ('/' + parent if parent else ''), 'name': name})
    if created is None:
        raise ValueError(f'폴더를 만들지 못했습니다. (코드 {NAS_SESSION.get("error", "?")}) 계정의 쓰기 권한과 업로드 경로를 확인하세요.')
    DRIVE_CACHE.entries.clear()
    DRIVE_CACHE.bytes = 0
    return jsonify(ok=True, name=name)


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
