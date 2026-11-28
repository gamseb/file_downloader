import base64
import importlib
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

APP_DIR = os.environ.get('APP_DIR') or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PAYLOAD = os.urandom(1024 * 1024 + 123)
FLAKY_STATE = {'count': 0}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _send_payload(self, data, extra_headers=None):
        rng = self.headers.get('Range')
        start = 0
        if rng:
            m = re.match(r'bytes=(\d+)-', rng)
            start = int(m.group(1))
            if start >= len(data):
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{len(data)}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {start}-{len(data)-1}/{len(data)}')
        else:
            self.send_response(200)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data) - start))
        self.end_headers()
        return start

    def do_GET(self):
        path = self.path
        if path == '/file.bin':
            start = self._send_payload(PAYLOAD)
            if start is not None:
                self.wfile.write(PAYLOAD[start:])
        elif path == '/cd':
            hdr = "attachment; filename*=UTF-8''%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E%E2%80%AE..%2F..%2Fevil.html"
            start = self._send_payload(b'hello', {'Content-Disposition': hdr})
            self.wfile.write(b'hello'[start:])
        elif path == '/redirect-internal':
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.2:{self.server.server_port}/file.bin')
            self.send_header('Content-Length', '0')
            self.end_headers()
        elif path == '/big':
            self.send_response(200)
            self.send_header('Content-Length', str(50 * 1024 * 1024 * 1024))
            self.end_headers()
        elif path == '/slow':
            self.send_response(200)
            self.send_header('Content-Length', str(10 ** 8))
            self.end_headers()
            try:
                for _ in range(600):
                    self.wfile.write(b'x' * 1024)
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass
        elif path == '/flaky':
            FLAKY_STATE['count'] += 1
            if FLAKY_STATE['count'] == 1:
                # announce full size, send half, then drop the connection
                self.send_response(200)
                self.send_header('Content-Length', str(len(PAYLOAD)))
                self.end_headers()
                self.wfile.write(PAYLOAD[: len(PAYLOAD) // 2])
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(2)
                return
            FLAKY_STATE['range'] = self.headers.get('Range')
            start = self._send_payload(PAYLOAD)
            self.wfile.write(PAYLOAD[start:])
        elif path == '/notfound':
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()


@pytest.fixture(scope='session')
def server():
    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()


@pytest.fixture(scope='session')
def appmod(tmp_path_factory):
    dl = tmp_path_factory.mktemp('downloads')
    os.environ['DOWNLOAD_FOLDER'] = str(dl)
    os.environ['PATH'] = os.path.join(TESTS_DIR, 'bin') + os.pathsep + os.environ['PATH']
    os.environ['FAKE_YTDLP_LOG'] = str(dl.parent / 'ytdlp-args.log')
    os.environ['MAX_FILE_SIZE_MB'] = '100'
    os.environ['MIN_FREE_DISK_MB'] = '1'
    os.environ['REAL_DEBRID_API_KEY'] = 'test-key'
    sys.path.insert(0, APP_DIR)
    mod = importlib.import_module('app')
    # speed up retry/poll sleeps
    orig_sleep = mod.Job.sleep
    mod.Job.sleep = lambda self, s: orig_sleep(self, min(s, 0.05))
    return mod


@pytest.fixture
def client(appmod):
    appmod.app.config['TESTING'] = True
    with appmod.app.test_client() as c:
        yield c


@pytest.fixture
def allow_127_0_0_1(appmod, monkeypatch):
    """Pretend 127.0.0.1 is a public address (only that one)."""
    real = appmod.ip_allowed
    monkeypatch.setattr(appmod, 'ip_allowed',
                        lambda ip: ip == ipaddress.ip_address('127.0.0.1') or real(ip))


H = {'Host': 'localhost'}


def post(client, path, body, **headers):
    return client.post(path, data=json.dumps(body), content_type='application/json', headers={**H, **headers})


def wait_for(appmod, job_id, statuses=('completed', 'failed', 'ready', 'cancelled'), timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = appmod.jobs.get(job_id)
        if job and job.status in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f'job {job_id} stuck in {appmod.jobs.get(job_id).status}')


# ---------------------------------------------------------------- basics ----
def test_index_and_headers(client):
    r = client.get('/', headers=H)
    assert r.status_code == 200
    assert "script-src 'self'" in r.headers['Content-Security-Policy']
    assert r.headers['X-Frame-Options'] == 'DENY'
    assert b'<script>' not in r.data and b'onclick' not in r.data


def test_host_header_rejected(client):
    assert client.get('/status', headers={'Host': 'evil.example'}).status_code == 400
    assert client.get('/status', headers={'Host': '127.0.0.1:5000'}).status_code == 200


def test_cross_origin_blocked(client):
    r = post(client, '/download', {'url': 'https://example.com/x'}, Origin='https://evil.example')
    assert r.status_code == 403
    r = client.delete('/delete/0123456789abcdef', headers={**H, 'Origin': 'https://evil.example'})
    assert r.status_code == 403


def test_post_requires_json(client):
    r = client.post('/resume/ABC123', data='x', content_type='application/x-www-form-urlencoded', headers=H)
    assert r.status_code == 415
    r = client.post('/download', data='null', content_type='application/json', headers=H)
    assert r.status_code == 400


def test_no_debugger(client):
    r = client.get('/console', headers=H)
    assert r.status_code == 404
    assert b'Werkzeug' not in r.data


# ------------------------------------------------------------------ SSRF ----
@pytest.mark.parametrize('url', [
    'http://127.0.0.1/', 'http://localhost:5000/status', 'http://169.254.169.254/latest/meta-data/',
    'http://[::1]/', 'http://10.0.0.1/', 'http://192.168.1.1/', 'http://0.0.0.0/',
    'http://[::ffff:127.0.0.1]/', 'http://100.64.0.1/', 'http://2130706433/',
])
def test_ssrf_blocked_at_submit(client, url):
    r = post(client, '/download', {'url': url})
    assert r.status_code == 400, r.json
    assert 'not allowed' in r.json['error'] or 'resolve' in r.json['error']


@pytest.mark.parametrize('url', ['file:///etc/passwd', 'ftp://example.com/x', 'gopher://x', 'javascript:alert(1)',
                                 'http://exa mple.com/\n', 'http://example.com:99999/'])
def test_bad_urls(client, url):
    assert post(client, '/download', {'url': url}).status_code == 400


def test_ssrf_blocked_on_redirect(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/redirect-internal'})
    assert r.status_code == 200
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'failed'
    assert 'not allowed' in job.error


def test_connection_level_check_blocks_dns_rebinding(appmod, server):
    # Even if submit-time validation passed, connecting to loopback fails.
    s = appmod.make_safe_session()
    with pytest.raises(appmod.BlockedDestinationError):
        s.get(f'http://127.0.0.1:{server.server_port}/file.bin', timeout=5)


# -------------------------------------------------------------- direct ----
def test_direct_download_and_serve(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/file.bin'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'completed', job.error
    assert job.file_size == len(PAYLOAD) and job.progress == 100
    assert job.filepath.startswith(os.path.join(appmod.DOWNLOAD_FOLDER, job.id))
    d = client.get(f'/download/{job.id}', headers=H)
    assert d.status_code == 200 and d.data == PAYLOAD
    assert 'attachment' in d.headers['Content-Disposition']
    st = client.get('/status', headers=H).json['downloads'][job.id]
    assert 'filepath' not in json.dumps(st) and 'url' not in st


def test_content_disposition_sanitised(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/cd'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'completed', job.error
    assert '/' not in job.filename and '<' not in job.filename and '‮' not in job.filename
    assert os.path.dirname(job.filepath) == os.path.join(appmod.DOWNLOAD_FOLDER, job.id)
    print('sanitised name:', job.filename)


def test_resume_after_dropped_connection(client, appmod, server, allow_127_0_0_1):
    FLAKY_STATE['count'] = 0
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/flaky'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'completed', job.error
    assert FLAKY_STATE['range'] and FLAKY_STATE['range'].startswith('bytes=')
    with open(job.filepath, 'rb') as fh:
        assert fh.read() == PAYLOAD


def test_size_limit(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/big'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'failed' and 'limit' in job.error


def test_http_error_fails_cleanly(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/notfound'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'failed' and '404' in job.error
    assert not os.path.exists(job.job_dir)


def test_delete_cancels_running_download(client, appmod, server, allow_127_0_0_1):
    r = post(client, '/download', {'url': f'http://127.0.0.1:{server.server_port}/slow'})
    job_id = r.json['download_id']
    job = wait_for(appmod, job_id, statuses=('downloading',))
    time.sleep(0.5)
    assert client.delete(f'/delete/{job_id}', headers=H).json == {'success': True}
    time.sleep(1.0)
    assert job.status == 'cancelled'
    assert not os.path.exists(job.job_dir)
    assert job_id not in client.get('/status', headers=H).json['downloads']


def test_path_checks(client, appmod):
    assert client.get('/download/..%2F..%2Fetc', headers=H).status_code == 404
    assert client.get('/download/not-an-id', headers=H).status_code == 404
    # tampered index entry pointing outside the folder is ignored
    job = appmod.DirectJob(appmod.new_job_id(), 'https://example.com/a')
    job.load_record({'status': 'completed', 'filepath': '/etc/passwd', 'filename': 'x'})
    assert job.filepath is None


# -------------------------------------------------------------- youtube ----
def test_youtube_flow(client, appmod):
    r = post(client, '/download', {'url': 'https://www.youtube.com/watch?v=abc123'})
    assert r.status_code == 200, r.json
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'completed', job.error
    assert job.video_title == 'Test <b>Title</b>' and job.video_duration == '3:21'
    formats = sorted(f['format'] for f in job.youtube_files)
    assert formats == ['MP3', 'MP4'], job.youtube_files   # .f137 / .part ignored
    st = client.get('/status', headers=H).json['downloads'][job.id]
    assert all('filepath' not in f for f in st['youtube_files'])
    idx = next(f['index'] for f in st['youtube_files'] if f['format'] == 'MP3')
    d = client.get(f'/download-youtube/{job.id}/{idx}', headers=H)
    assert d.status_code == 200 and d.data == b'x' * 1234
    assert client.get(f'/download-youtube/{job.id}/mp4', headers=H).status_code == 200
    assert client.get(f'/download-youtube/{job.id}/99', headers=H).status_code == 404
    args = [json.loads(l) for l in open(os.environ['FAKE_YTDLP_LOG'])]
    for a in args:
        assert '--ignore-config' in a and a[-2] == '--' and a[-1].startswith('https://')


def test_youtube_lookalike_host_is_not_ytdlp(client, appmod):
    # youtube.com.evil.example must not be routed to yt-dlp (and is resolved as a normal host)
    r = post(client, '/download', {'url': 'https://www.youtube.com.invalid/watch?v=x'})
    assert r.status_code == 400


def test_youtube_failure(client, appmod):
    r = post(client, '/download', {'url': 'https://youtu.be/fail'})
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'failed' and 'Video unavailable' in job.error


def test_youtube_cancel_kills_process(client, appmod):
    r = post(client, '/download', {'url': 'https://youtu.be/slow'})
    job_id = r.json['download_id']
    job = wait_for(appmod, job_id, statuses=('processing',))
    time.sleep(0.6)
    client.delete(f'/delete/{job_id}', headers=H)
    time.sleep(2)
    assert job.status == 'cancelled'
    assert not os.path.exists(job.job_dir)


# --------------------------------------------------------------- magnet ----
MAGNET = 'magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=test'


def test_magnet_flow(client, appmod, monkeypatch):
    calls = {'info': 0, 'selected': 0}
    C = appmod.RealDebridClient
    monkeypatch.setattr(C, 'add_magnet', lambda self, m: {'id': 'ABCDEF123'})

    def info(self, tid):
        calls['info'] += 1
        if calls['info'] == 1:
            return {'status': 'waiting_files_selection', 'filename': '<script>x</script>.mkv'}
        if calls['info'] == 2:
            return {'status': 'downloading', 'progress': 42.5, 'speed': 1048576, 'bytes': 10 ** 9, 'seeders': 5}
        return {'status': 'downloaded', 'filename': 'movie.mkv', 'links': ['https://real-debrid.com/d/1', 'x']}
    monkeypatch.setattr(C, 'torrent_info', info)
    monkeypatch.setattr(C, 'select_files', lambda self, tid, file_ids='all': calls.__setitem__('selected', 1))

    def unrestrict(self, link):
        if link == 'x':
            return {'filename': 'bad', 'download': 'javascript:alert(1)'}
        return {'filename': 'movie.mkv', 'download': 'https://dl.real-debrid.com/abc/movie.mkv', 'filesize': 123}
    monkeypatch.setattr(C, 'unrestrict_link', unrestrict)

    r = post(client, '/magnet', {'magnet': MAGNET})
    assert r.status_code == 200, r.json
    job = wait_for(appmod, r.json['download_id'])
    assert job.status == 'ready', job.error
    assert calls['selected'] == 1
    assert job.download_links == [{'filename': 'movie.mkv', 'download': 'https://dl.real-debrid.com/abc/movie.mkv',
                                   'filesize': 123}]


def test_magnet_validation(client):
    assert post(client, '/magnet', {'magnet': 'magnet:?dn=nohash'}).status_code == 400
    assert post(client, '/magnet', {'magnet': 'http://x'}).status_code == 400
    assert post(client, '/resume/../../user', {}).status_code in (400, 404)
    assert post(client, '/resume/AB%2FCD', {}).status_code in (400, 404)


# ------------------------------------------------------------- limits/etc --
def test_active_job_limit(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, 'MAX_ACTIVE_JOBS', 0)
    r = post(client, '/download', {'url': 'https://youtu.be/abc'})
    assert r.status_code == 429


def test_basic_auth(client, appmod, monkeypatch):
    monkeypatch.setattr(appmod, 'ACCESS_PASSWORD', 's3cret')
    assert client.get('/status', headers=H).status_code == 401
    bad = base64.b64encode(b'downloader:nope').decode()
    assert client.get('/status', headers={**H, 'Authorization': f'Basic {bad}'}).status_code == 401
    good = base64.b64encode(b'downloader:s3cret').decode()
    assert client.get('/status', headers={**H, 'Authorization': f'Basic {good}'}).status_code == 200
    assert client.get('/healthz', headers=H).status_code == 200


def test_csv_log_is_sanitised(appmod):
    content = open(appmod.LOG_FILE, encoding='utf-8').read()
    assert 'test-key' not in content
    assert appmod.csv_safe('=HYPERLINK("x")').startswith("'")


def test_index_persistence_and_legacy_load(appmod, tmp_path):
    appmod.save_index()
    data = json.load(open(appmod.INDEX_FILE))
    assert all(appmod.JOB_ID_RE.match(k) for k in data)
    # legacy format from the old version loads without crashing
    legacy = {
        'abcdef123456': {'id': 'abcdef123456', 'url': 'https://example.com/f.zip', 'filename': 'f.zip',
                         'status': 'completed', 'progress': 100, 'error': None,
                         'start_time': '2025-01-01T00:00:00', 'type': 'direct',
                         'filepath': 'downloads/abcdef123456_f.zip'},
        '../../evil': {'type': 'direct', 'url': 'x', 'status': 'completed'},
    }
    job = appmod.DirectJob('abcdef123456', 'https://example.com/f.zip')
    job.load_record(legacy['abcdef123456'])
    assert job.status == 'completed'
