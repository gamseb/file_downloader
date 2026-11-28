#!/usr/bin/env python3
"""
File Downloader - a small, self-hosted *shared* download pool.

Everything that anybody downloads is visible to (and deletable by) every user
of the instance. That is intentional. What this module does protect against:

* SSRF - direct downloads can only reach public IP addresses (checked at
  connect time, so redirects and DNS rebinding are covered as well).
* Remote code execution through the Werkzeug debugger (debug mode is off,
  the app is served by gunicorn in Docker).
* Stored XSS - the frontend never builds HTML from server data and a strict
  Content-Security-Policy is sent.
* DNS rebinding / CSRF - Host header allow-list, Origin check and JSON-only
  state-changing endpoints.
* Path traversal - every file that is served or deleted must live inside
  DOWNLOAD_FOLDER.
* Resource exhaustion - limits on concurrent downloads, active jobs, file
  size and free disk space.
* Optional shared password (HTTP basic auth) for instances reachable from
  outside your machine.

IMPORTANT: job state lives in this process' memory. Run exactly ONE worker
process (threads are fine), e.g. ``gunicorn -w 1 --threads 8 app:app``.
"""
from __future__ import annotations

import csv
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import traceback
import unicodedata
from base64 import b64decode
from collections import deque
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit, urlunsplit

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util.connection import create_connection
from werkzeug.exceptions import HTTPException
from werkzeug.http import parse_options_header
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except ValueError:
        value = default
    return max(minimum, value)


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ('1', 'true', 'yes', 'on')


MB = 1024 * 1024
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_FOLDER = os.path.realpath(os.getenv('DOWNLOAD_FOLDER') or os.path.join(BASE_DIR, 'downloads'))
INDEX_FILE = os.path.join(DOWNLOAD_FOLDER, 'index.json')
LOG_FILE = os.path.join(DOWNLOAD_FOLDER, 'log.csv')

_PLACEHOLDER_KEYS = {'', 'your_real_debrid_api_key_here', 'your_api_key_here'}
_rd_key = (os.getenv('REAL_DEBRID_API_KEY') or '').strip()
REAL_DEBRID_API_KEY = '' if _rd_key in _PLACEHOLDER_KEYS else _rd_key
REAL_DEBRID_BASE_URL = 'https://api.real-debrid.com/rest/1.0'

# Optional shared password. Empty = no authentication (fine for localhost only).
ACCESS_USERNAME = os.getenv('ACCESS_USERNAME', 'downloader')
ACCESS_PASSWORD = os.getenv('ACCESS_PASSWORD', '')

# Host names the app may be reached under (protects against DNS rebinding).
# Use "*" to disable the check (not recommended).
ALLOWED_HOSTS = {
    h.strip().lower().strip('[]')
    for h in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1,::1').split(',')
    if h.strip()
}
# Number of reverse proxies in front of the app whose X-Forwarded-* headers
# should be trusted. 0 = trust none (client IP = socket peer).
TRUST_PROXY_COUNT = _env_int('TRUST_PROXY_COUNT', 0)
# Allow direct downloads from private LAN ranges (10/8, 192.168/16, ...).
# Loopback, link-local (cloud metadata) and other special ranges stay blocked.
ALLOW_PRIVATE_DESTINATIONS = _env_bool('ALLOW_PRIVATE_DESTINATIONS', False)

MAX_CONCURRENT_DOWNLOADS = _env_int('MAX_CONCURRENT_DOWNLOADS', 3, 1)
MAX_ACTIVE_JOBS = _env_int('MAX_ACTIVE_JOBS', 25, 1)
MAX_FILE_SIZE = _env_int('MAX_FILE_SIZE_MB', 20480) * MB          # 0 = unlimited
MIN_FREE_DISK = _env_int('MIN_FREE_DISK_MB', 1024) * MB
YTDLP_MAX_PLAYLIST_ITEMS = _env_int('YTDLP_MAX_PLAYLIST_ITEMS', 20, 1)
YTDLP_TIMEOUT = _env_int('YTDLP_TIMEOUT_MINUTES', 180, 1) * 60

DIRECT_MAX_RETRIES = 10
CHUNK_SIZE = 256 * 1024
MAX_URL_LENGTH = 4096
MAX_MAGNET_LENGTH = 16384
USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) FileDownloader/2.0'

# Hosts handed to yt-dlp instead of being downloaded directly.
YTDLP_HOSTS = {
    'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com',
    'youtu.be', 'www.youtube-nocookie.com',
    'vimeo.com', 'www.vimeo.com', 'player.vimeo.com',
    'stream.cz', 'www.stream.cz',
}

JOB_ID_RE = re.compile(r'^[a-f0-9]{12,32}$')
TORRENT_ID_RE = re.compile(r'^[A-Za-z0-9]{1,64}$')
ACTIVE_STATUSES = {'pending', 'queued', 'downloading', 'processing'}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
class DownloadError(Exception):
    """Fatal, user-visible download failure."""


class RetryableError(Exception):
    """Transient failure; the download should be retried/resumed."""


class Cancelled(Exception):
    """The job was deleted while running."""


class BlockedDestinationError(Exception):
    """Destination address is not allowed (SSRF protection).

    Deliberately NOT an OSError subclass so urllib3/requests let it propagate
    unchanged instead of turning it into a retryable ConnectionError.
    """


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def new_job_id() -> str:
    return secrets.token_hex(8)


def truncate(text, limit: int = 500) -> str:
    text = str(text) if text is not None else ''
    return text if len(text) <= limit else text[: limit - 1] + '…'


def is_within(path: str, root: str = DOWNLOAD_FOLDER) -> bool:
    try:
        real = os.path.realpath(path)
        return os.path.commonpath([real, root]) == root and real != root
    except (ValueError, TypeError):
        return False


def safe_filename(name, fallback: str = 'download.bin', max_bytes: int = 200) -> str:
    """Turn an untrusted name into a harmless single path component."""
    name = unicodedata.normalize('NFC', str(name or ''))
    name = name.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = re.sub(r'\s+', ' ', name).strip(' .')
    if not name:
        return fallback
    if len(name.encode('utf-8')) > max_bytes:
        stem, ext = os.path.splitext(name)
        ext = ext[:16]
        stem = stem.encode('utf-8')[: max_bytes - len(ext.encode('utf-8'))]
        name = (stem.decode('utf-8', 'ignore').rstrip(' .') or 'download') + ext
    return name


def filename_from_url(url: str) -> str:
    try:
        return os.path.basename(unquote(urlsplit(url).path))
    except ValueError:
        return ''


def redact_url(url: str) -> str:
    """Remove user:password@ from a URL before logging it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return '<invalid url>'
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ''
    if ':' in host:
        host = f'[{host}]'
    if parts.port:
        host = f'{host}:{parts.port}'
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def csv_safe(value) -> str:
    """Neutralise spreadsheet formula injection in the CSV log."""
    text = '' if value is None else str(value)
    text = text.replace('\r', ' ').replace('\n', ' ')
    if text[:1] in ('=', '+', '-', '@', '\t'):
        text = "'" + text
    return text


def format_speed(bytes_per_second) -> str:
    speed = float(bytes_per_second or 0)
    for unit in ('B/s', 'KB/s', 'MB/s', 'GB/s'):
        if speed < 1024 or unit == 'GB/s':
            return f'{speed:.1f} {unit}'
        speed /= 1024
    return '0 B/s'


def format_duration(seconds) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}m {seconds % 60}s'
    if seconds < 86400:
        return f'{seconds // 3600}h {(seconds % 3600) // 60}m'
    return f'{seconds // 86400}d {(seconds % 86400) // 3600}h'


def disk_free() -> int:
    try:
        return shutil.disk_usage(DOWNLOAD_FOLDER).free
    except OSError:
        return 0


def ensure_disk_space(needed: int = 0) -> None:
    if disk_free() - max(needed, 0) < MIN_FREE_DISK:
        raise DownloadError('Not enough free disk space on the server')


def parse_content_range(value):
    """'bytes 100-199/1000' -> (100, 199, 1000); 'bytes */1000' -> (None, None, 1000)."""
    match = re.match(r'^\s*bytes\s+(?:(\d+)-(\d+)|\*)/(\d+|\*)\s*$', value or '', re.I)
    if not match:
        return None, None, None
    start = int(match.group(1)) if match.group(1) else None
    end = int(match.group(2)) if match.group(2) else None
    total = int(match.group(3)) if match.group(3) != '*' else None
    return start, end, total


def subprocess_env() -> dict:
    """Environment for child processes, without our secrets."""
    env = dict(os.environ)
    for key in ('REAL_DEBRID_API_KEY', 'ACCESS_PASSWORD'):
        env.pop(key, None)
    return env


# --------------------------------------------------------------------------- #
# SSRF-safe HTTP session
# --------------------------------------------------------------------------- #
def ip_allowed(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        return False
    if ip.is_global:
        return True
    # RFC1918 / ULA, only if explicitly allowed. Everything else stays blocked.
    if ALLOW_PRIVATE_DESTINATIONS and ip.is_private:
        return True
    return False


def resolve_destination(host: str, port: int) -> list:
    """Resolve host and return [(family, ip)], refusing any non-public address."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    results = []
    for family, _, _, _, sockaddr in infos:
        ip_text = sockaddr[0].split('%', 1)[0]
        if not ip_allowed(ipaddress.ip_address(ip_text)):
            raise BlockedDestinationError(
                f'Downloads from {host} are not allowed (it resolves to a private or reserved address)')
        if (family, ip_text) not in results:
            results.append((family, ip_text))
    if not results:
        raise socket.gaierror(f'No addresses found for {host}')
    return results


class _SafeConnectionMixin:
    """Validate the destination IP right before connecting, and connect to that
    exact IP (TLS still verifies the certificate against the host name)."""

    def _new_conn(self):
        try:
            addresses = resolve_destination(self._dns_host, self.port)
        except socket.gaierror as exc:
            raise NewConnectionError(self, f'Failed to resolve {self._dns_host}: {exc}') from exc
        last_error = None
        for _family, ip_text in addresses:
            try:
                return create_connection(
                    (ip_text, self.port), self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except socket.timeout as exc:
                last_error = ConnectTimeoutError(self, f'Connection to {self.host} timed out')
                last_error.__cause__ = exc
            except OSError as exc:
                last_error = NewConnectionError(self, f'Failed to establish a new connection: {exc}')
                last_error.__cause__ = exc
        raise last_error


class SafeHTTPConnection(_SafeConnectionMixin, HTTPConnection):
    pass


class SafeHTTPSConnection(_SafeConnectionMixin, HTTPSConnection):
    pass


class SafeHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = SafeHTTPConnection


class SafeHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = SafeHTTPSConnection


class SafeAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            'http': SafeHTTPConnectionPool,
            'https': SafeHTTPSConnectionPool,
        }

    def proxy_manager_for(self, *args, **kwargs):
        raise BlockedDestinationError('Proxies are not supported for direct downloads')


def make_safe_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False          # no env proxies / .netrc credentials
    session.max_redirects = 10
    adapter = SafeAdapter(max_retries=0)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


def validate_http_url(url: str):
    if len(url) > MAX_URL_LENGTH:
        raise ValueError('URL is too long')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError('URL contains control characters')
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for invalid ports
    except ValueError:
        raise ValueError('Invalid URL') from None
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        raise ValueError('Invalid URL. Must start with http:// or https://')
    return parts


# --------------------------------------------------------------------------- #
# Job registry and persistence
# --------------------------------------------------------------------------- #
jobs: dict = {}
jobs_lock = threading.Lock()      # never call save_index() while holding this
index_lock = threading.Lock()
log_lock = threading.Lock()
download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)


class TooBusy(Exception):
    pass


def save_index() -> None:
    """Atomically write all jobs to index.json."""
    try:
        with index_lock:
            with jobs_lock:
                snapshot = {job_id: job.to_record() for job_id, job in jobs.items()}
            tmp = f'{INDEX_FILE}.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(snapshot, fh, indent=2)
            os.replace(tmp, INDEX_FILE)
    except Exception as exc:  # never let bookkeeping kill a download
        print(f'Error saving downloads index: {exc}')


LOG_FIELDS = ['timestamp', 'ip', 'type', 'url', 'download_id', 'filename', 'user_agent', 'additional_data']


def log_job_start(job, client_ip: str, user_agent: str, extra=None) -> None:
    try:
        with log_lock:
            new_file = not os.path.exists(LOG_FILE)
            with open(LOG_FILE, 'a', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
                if new_file:
                    writer.writeheader()
                writer.writerow({
                    'timestamp': csv_safe(now_iso()),
                    'ip': csv_safe(client_ip),
                    'type': csv_safe(job.type),
                    'url': csv_safe(redact_url(job.url)),
                    'download_id': csv_safe(job.id),
                    'filename': csv_safe(job.filename),
                    'user_agent': csv_safe(truncate(user_agent, 300)),
                    'additional_data': csv_safe(json.dumps(extra) if extra else ''),
                })
    except Exception as exc:
        print(f'Error writing download log: {exc}')


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
class Job:
    type = 'base'

    def __init__(self, job_id: str, url: str):
        self.id = job_id
        self.url = url
        self.filename = ''
        self.status = 'pending'
        self.progress = 0
        self.message = ''
        self.error = None
        self.created = now_iso()
        self.cancel_event = threading.Event()
        self._last_save = 0.0

    # -- paths ---------------------------------------------------------------
    @property
    def job_dir(self) -> str:
        return os.path.join(DOWNLOAD_FOLDER, self.id)

    # -- serialisation ---------------------------------------------------------
    def to_record(self) -> dict:
        return {
            'id': self.id, 'type': self.type, 'url': self.url,
            'filename': self.filename, 'status': self.status,
            'progress': self.progress, 'message': self.message,
            'error': self.error, 'start_time': self.created,
        }

    def load_record(self, rec: dict) -> None:
        self.filename = str(rec.get('filename') or self.filename)
        self.status = str(rec.get('status') or 'failed')
        self.progress = int(rec.get('progress') or 0)
        self.message = str(rec.get('message') or '')
        self.error = rec.get('error')
        self.created = str(rec.get('start_time') or rec.get('created') or now_iso())

    def public(self) -> dict:
        return {
            'id': self.id, 'type': self.type, 'filename': self.filename,
            'status': self.status, 'progress': self.progress,
            'message': self.message, 'error': self.error,
            'start_time': self.created,
        }

    # -- lifecycle ---------------------------------------------------------------
    def checkpoint(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_save > 5:
            self._last_save = now
            save_index()

    def start(self) -> None:
        threading.Thread(target=self._thread_main, name=f'job-{self.id}', daemon=True).start()

    def _thread_main(self) -> None:
        try:
            self.run()
        except Cancelled:
            self.status = 'cancelled'
        except (DownloadError, BlockedDestinationError) as exc:
            self.fail(str(exc))
        except Exception as exc:
            traceback.print_exc()
            self.fail(f'Unexpected error: {exc}')
        finally:
            if self.cancel_event.is_set():
                self.delete_files()   # clean up anything written after deletion
            else:
                self.checkpoint(force=True)

    def run(self) -> None:
        raise NotImplementedError

    def fail(self, message: str) -> None:
        self.status = 'failed'
        self.error = truncate(message)
        self.message = ''
        self.on_failure()

    def on_failure(self) -> None:
        pass

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def abort(self) -> None:
        """Hook to interrupt blocking work after cancel_event is set."""

    def sleep(self, seconds: float) -> None:
        if self.cancel_event.wait(seconds):
            raise Cancelled()

    def acquire_slot(self) -> None:
        if download_slots.acquire(blocking=False):
            return
        self.status = 'queued'
        self.message = 'Waiting for a free download slot…'
        self.checkpoint(force=True)
        while not download_slots.acquire(timeout=1):
            self.check_cancel()

    def legacy_paths(self) -> list:
        return []

    def delete_files(self) -> None:
        if os.path.isdir(self.job_dir) and is_within(self.job_dir):
            shutil.rmtree(self.job_dir, ignore_errors=True)
        for path in self.legacy_paths():
            if path and is_within(path) and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError as exc:
                    print(f'Failed to delete {path}: {exc}')


class DirectJob(Job):
    type = 'direct'

    def __init__(self, job_id: str, url: str):
        super().__init__(job_id, url)
        self.filename = safe_filename(filename_from_url(url), fallback=f'download_{job_id}.bin')
        self.filepath = None
        self.file_size = 0
        self.downloaded_size = 0
        self._response = None

    def abort(self) -> None:
        """Interrupt a blocking read from another thread (used on delete)."""
        resp = self._response
        if resp is None:
            return
        try:
            conn = getattr(resp.raw, 'connection', None)
            sock = getattr(conn, 'sock', None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def to_record(self) -> dict:
        rec = super().to_record()
        rec.update(filepath=self.filepath, file_size=self.file_size, downloaded_size=self.downloaded_size)
        return rec

    def load_record(self, rec: dict) -> None:
        super().load_record(rec)
        path = rec.get('filepath')
        self.filepath = os.path.realpath(path) if path and is_within(path) else None
        self.file_size = int(rec.get('file_size') or 0)
        self.downloaded_size = int(rec.get('downloaded_size') or 0)

    def public(self) -> dict:
        data = super().public()
        data.update(file_size=self.file_size, downloaded_size=self.downloaded_size)
        return data

    def legacy_paths(self) -> list:
        return [self.filepath]

    def on_failure(self) -> None:
        # A failed download can't be resumed from the UI; free the disk space.
        self.delete_files()
        self.filepath = None

    # -- download --------------------------------------------------------------
    def run(self) -> None:
        self.acquire_slot()
        try:
            self._download()
        finally:
            download_slots.release()

    def _download(self) -> None:
        self.status = 'downloading'
        self.message = 'Connecting…'
        self.error = None
        self.checkpoint(force=True)
        os.makedirs(self.job_dir, exist_ok=True)

        failures = 0
        session = make_safe_session()
        try:
            while True:
                self.check_cancel()
                try:
                    self._attempt(session)
                    break
                except (RetryableError, requests.ConnectionError, requests.Timeout,
                        requests.exceptions.ChunkedEncodingError) as exc:
                    failures += 1
                    if failures > DIRECT_MAX_RETRIES:
                        raise DownloadError(f'Giving up after {DIRECT_MAX_RETRIES} retries: {truncate(exc, 200)}')
                    delay = min(60, 5 * failures)
                    self.message = f'Connection problem, retry {failures}/{DIRECT_MAX_RETRIES} in {delay}s'
                    self.checkpoint(force=True)
                    self.sleep(delay)
                except requests.exceptions.TooManyRedirects:
                    raise DownloadError('Too many redirects')
                except requests.exceptions.InvalidSchema:
                    raise DownloadError('The server redirected to an unsupported URL scheme')
                except requests.RequestException as exc:
                    raise DownloadError(f'Request failed: {truncate(exc, 200)}')
        finally:
            session.close()

        self.status = 'completed'
        self.progress = 100
        self.message = ''
        self.error = None

    def _existing_bytes(self) -> int:
        if self.filepath and os.path.isfile(self.filepath):
            return os.path.getsize(self.filepath)
        return 0

    def _discard_partial(self) -> None:
        if self.filepath and os.path.isfile(self.filepath):
            os.remove(self.filepath)
        self.downloaded_size = 0

    def _choose_filename(self, response) -> None:
        name = ''
        disposition = response.headers.get('Content-Disposition')
        if disposition:
            _, options = parse_options_header(disposition)
            name = options.get('filename') or ''
        if not name:
            name = filename_from_url(response.url) or filename_from_url(self.url)
        self.filename = safe_filename(name, fallback=f'download_{self.id}.bin')
        self.filepath = os.path.join(self.job_dir, self.filename)

    def _attempt(self, session: requests.Session) -> None:
        existing = self._existing_bytes()
        headers = {'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity'}
        if existing:
            headers['Range'] = f'bytes={existing}-'

        with session.get(self.url, headers=headers, stream=True, timeout=(15, 60)) as resp:
            self._response = resp
            try:
                self._receive(resp, existing)
            finally:
                self._response = None

    def _receive(self, resp, existing: int) -> None:
        status = resp.status_code
        if status == 416 and existing:
            _, _, total = parse_content_range(resp.headers.get('Content-Range'))
            if total is not None and total == existing:
                self.file_size = self.downloaded_size = existing
                return
            self._discard_partial()
            raise RetryableError('Server rejected resume request, restarting')
        if status == 429 or status >= 500:
            raise RetryableError(f'Server responded with HTTP {status}')
        if status >= 400:
            raise DownloadError(f'Server responded with HTTP {status}')

        encoded = resp.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity')
        if status == 206 and existing:
            start, _, total = parse_content_range(resp.headers.get('Content-Range'))
            if start != existing:
                self._discard_partial()
                raise RetryableError('Server sent an unexpected byte range, restarting')
            mode = 'ab'
        else:
            if existing:
                print(f'[{self.id}] server does not support resume, restarting')
                self._discard_partial()
                existing = 0
            if not self.filepath or not os.path.exists(self.filepath):
                self._choose_filename(resp)
            length = resp.headers.get('Content-Length', '')
            total = int(length) if length.isdigit() and not encoded else None
            mode = 'wb'

        if total and MAX_FILE_SIZE and total > MAX_FILE_SIZE:
            raise DownloadError(f'File is larger than the {MAX_FILE_SIZE // MB} MB limit')
        if total:
            ensure_disk_space(total - existing)
        else:
            ensure_disk_space()

        self.file_size = total or 0
        self.downloaded_size = existing
        self.message = ''
        last_disk_check = existing

        with open(self.filepath, mode) as fh:
            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                if self.cancel_event.is_set():
                    raise Cancelled()
                if not chunk:
                    continue
                fh.write(chunk)
                self.downloaded_size += len(chunk)
                if MAX_FILE_SIZE and self.downloaded_size > MAX_FILE_SIZE:
                    raise DownloadError(f'File is larger than the {MAX_FILE_SIZE // MB} MB limit')
                if self.downloaded_size - last_disk_check > 256 * MB:
                    last_disk_check = self.downloaded_size
                    ensure_disk_space()
                if self.file_size:
                    self.progress = min(99, int(self.downloaded_size * 100 / self.file_size))
                self.checkpoint()

        if self.file_size and self.downloaded_size < self.file_size:
            raise RetryableError('Connection closed before the download finished')
        if not self.file_size:
            self.file_size = self.downloaded_size


class YouTubeJob(Job):
    type = 'youtube'

    VIDEO_FORMAT = ('bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/'
                    'bv*[height<=1080]+ba/b[height<=1080]/b')
    OUTPUT_TEMPLATE = '%(title).150B [%(id)s].%(ext)s'
    VIDEO_EXTS = {'mp4', 'webm', 'mkv', 'mov', 'm4v', 'flv', 'avi'}
    SKIP_RE = re.compile(r'(\.part|\.ytdl|\.temp|\.tmp)$|\.part-Frag|\.f\d+\.[^.]+$|\.temp\.', re.I)

    def __init__(self, job_id: str, url: str):
        super().__init__(job_id, url)
        self.filename = url
        self.youtube_files = []
        self.video_title = ''
        self.video_duration = ''
        self._timed_out = False

    def to_record(self) -> dict:
        rec = super().to_record()
        rec.update(youtube_files=self.youtube_files, video_title=self.video_title,
                   video_duration=self.video_duration)
        return rec

    def load_record(self, rec: dict) -> None:
        super().load_record(rec)
        self.video_title = str(rec.get('video_title') or '')
        self.video_duration = str(rec.get('video_duration') or '')
        files = []
        for item in rec.get('youtube_files') or []:
            path = item.get('filepath') if isinstance(item, dict) else None
            if path and is_within(path):
                files.append({
                    'type': item.get('type', 'video'), 'format': str(item.get('format', '')),
                    'filepath': os.path.realpath(path),
                    'filename': safe_filename(item.get('filename'), os.path.basename(path)),
                    'size': int(item.get('size') or 0),
                })
        self.youtube_files = files

    def public(self) -> dict:
        data = super().public()
        data.update(
            video_title=self.video_title, video_duration=self.video_duration,
            youtube_files=[
                {'index': i, 'type': f['type'], 'format': f['format'],
                 'filename': f['filename'], 'size': f['size']}
                for i, f in enumerate(self.youtube_files)
            ],
        )
        return data

    def legacy_paths(self) -> list:
        return [f['filepath'] for f in self.youtube_files]

    def run(self) -> None:
        if not ytdlp_available():
            raise DownloadError('yt-dlp is not installed on the server')
        self.acquire_slot()
        try:
            self._download()
        finally:
            download_slots.release()

    def _common_args(self) -> list:
        args = [
            '--ignore-config',           # never load a config file (could contain --exec)
            '--no-playlist',             # watch?v=X&list=Y -> just the video
            '--playlist-items', f'1:{YTDLP_MAX_PLAYLIST_ITEMS}',
            '--newline', '--progress',
            '--progress-template',
            'download:[dlprogress]%(progress.downloaded_bytes)s/%(progress.total_bytes)s/'
            '%(progress.total_bytes_estimate)s',
            '--print', 'after_move:[dltitle]%(playlist_title,title)s',
            '--print', 'after_move:[dlduration]%(duration_string)s',
            '--socket-timeout', '30', '--retries', '10', '--fragment-retries', '10',
            '--no-mtime',
        ]
        if MAX_FILE_SIZE:
            args += ['--max-filesize', str(MAX_FILE_SIZE)]
        return args

    def _download(self) -> None:
        self.status = 'processing'
        self.progress = 0
        self.error = None
        self.youtube_files = []
        self.message = 'Downloading video…'
        self.checkpoint(force=True)
        ensure_disk_space()

        video_dir = os.path.join(self.job_dir, 'video')
        audio_dir = os.path.join(self.job_dir, 'audio')
        problems = []

        rc, errs = self._run_ytdlp(
            ['-f', self.VIDEO_FORMAT, '--merge-output-format', 'mp4'], video_dir, 0, 50)
        video_files = self._collect(video_dir, 'video')
        if rc != 0 or not video_files:
            problems.append('Video: ' + ('; '.join(errs) or f'yt-dlp exited with code {rc}'))

        self.message = 'Downloading audio…'
        self.checkpoint(force=True)
        rc, errs = self._run_ytdlp(
            ['-f', 'ba/b', '-x', '--audio-format', 'mp3', '--audio-quality', '192K'], audio_dir, 50, 50)
        audio_files = self._collect(audio_dir, 'audio')
        if rc != 0 or not audio_files:
            problems.append('Audio: ' + ('; '.join(errs) or f'yt-dlp exited with code {rc}'))

        self.youtube_files = video_files + audio_files
        if not self.youtube_files:
            hint = ' (the file may exceed MAX_FILE_SIZE_MB)' if MAX_FILE_SIZE else ''
            raise DownloadError('Download failed. ' + ' | '.join(problems) + hint)

        if not self.video_title:
            self.video_title = os.path.splitext(self.youtube_files[0]['filename'])[0]
        self.filename = self.video_title
        self.status = 'completed'
        self.progress = 100
        self.message = ('Partially completed. ' + ' | '.join(problems)) if problems else ''
        self.message = truncate(self.message)

    def _run_ytdlp(self, args: list, out_dir: str, base: int, span: int):
        os.makedirs(out_dir, exist_ok=True)
        cmd = ['yt-dlp', *self._common_args(), *args, '-P', out_dir, '-o', self.OUTPUT_TEMPLATE, '--', self.url]
        self._timed_out = False
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding='utf-8', errors='replace', bufsize=1,
            start_new_session=True, cwd=out_dir, env=subprocess_env(),
        )
        threading.Thread(target=self._watch_process, args=(proc,), daemon=True).start()
        errors = deque(maxlen=3)
        for raw in proc.stdout:
            line = raw.rstrip('\r\n')
            if line.startswith('[dlprogress]'):
                self._parse_progress(line[len('[dlprogress]'):], base, span)
            elif line.startswith('[dltitle]'):
                title = line[len('[dltitle]'):].strip()
                if title and title != 'NA' and not self.video_title:
                    self.video_title = truncate(title, 300)
                    self.filename = self.video_title
            elif line.startswith('[dlduration]'):
                duration = line[len('[dlduration]'):].strip()
                if duration and duration != 'NA' and not self.video_duration:
                    self.video_duration = truncate(duration, 32)
            else:
                if line.startswith('ERROR:'):
                    errors.append(truncate(line[6:].strip(), 300))
                if line:
                    print(f'[yt-dlp {self.id}] {line}')
        rc = proc.wait()
        self.check_cancel()
        if self._timed_out:
            errors.append(f'timed out after {YTDLP_TIMEOUT // 60} minutes')
        return rc, list(errors)

    def _watch_process(self, proc: subprocess.Popen) -> None:
        deadline = time.monotonic() + YTDLP_TIMEOUT
        while proc.poll() is None:
            cancelled = self.cancel_event.wait(1)
            if cancelled or time.monotonic() > deadline:
                self._timed_out = not cancelled
                try:
                    os.killpg(proc.pid, signal.SIGKILL)   # also kills ffmpeg children
                except (ProcessLookupError, PermissionError):
                    pass
                return

    def _parse_progress(self, text: str, base: int, span: int) -> None:
        parts = text.split('/')
        try:
            done = float(parts[0])
            total = next((float(p) for p in parts[1:] if p not in ('NA', 'None', '')), 0.0)
        except (ValueError, IndexError):
            return
        if total > 0:
            self.progress = base + min(span, int(span * done / total))
            self.checkpoint()

    def _collect(self, directory: str, kind: str) -> list:
        if not os.path.isdir(directory):
            return []
        found = []
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if not os.path.isfile(path) or self.SKIP_RE.search(name):
                continue
            ext = os.path.splitext(name)[1].lstrip('.').lower()
            if (kind == 'audio' and ext != 'mp3') or (kind == 'video' and ext not in self.VIDEO_EXTS):
                continue
            found.append((os.path.getmtime(path), {
                'type': kind, 'format': ext.upper(), 'filepath': os.path.realpath(path),
                'filename': safe_filename(name), 'size': os.path.getsize(path),
            }))
        found.sort(key=lambda item: item[0])       # --no-mtime => download order
        return [item for _, item in found]


class RealDebridClient:
    def __init__(self, api_key: str):
        self.session = requests.Session()
        self.session.headers.update({'Authorization': f'Bearer {api_key}', 'User-Agent': USER_AGENT})

    def _request(self, method: str, path: str, **kwargs):
        resp = self.session.request(method, f'{REAL_DEBRID_BASE_URL}{path}', timeout=30, **kwargs)
        resp.raise_for_status()
        return resp

    def add_magnet(self, magnet: str) -> dict:
        return self._request('POST', '/torrents/addMagnet', data={'magnet': magnet}).json()

    def torrent_info(self, torrent_id: str) -> dict:
        if not TORRENT_ID_RE.match(torrent_id or ''):
            raise DownloadError('Invalid Real-Debrid torrent id')
        return self._request('GET', f'/torrents/info/{torrent_id}').json()

    def select_files(self, torrent_id: str, file_ids: str = 'all') -> None:
        if not TORRENT_ID_RE.match(torrent_id or ''):
            raise DownloadError('Invalid Real-Debrid torrent id')
        self._request('POST', f'/torrents/selectFiles/{torrent_id}', data={'files': file_ids})

    def unrestrict_link(self, link: str) -> dict:
        return self._request('POST', '/unrestrict/link', data={'link': link}).json()

    def list_torrents(self, limit: int = 100) -> list:
        return self._request('GET', '/torrents', params={'limit': limit}).json()


def rd_error_text(exc: requests.HTTPError) -> str:
    resp = exc.response
    if resp is None:
        return truncate(exc, 200)
    detail = ''
    try:
        detail = resp.json().get('error', '')
    except Exception:
        pass
    return f'HTTP {resp.status_code}' + (f' ({truncate(detail, 100)})' if detail else '')


def extract_btih(magnet: str):
    match = re.search(r'xt=urn:btih:([a-zA-Z0-9]{32,40})', magnet or '')
    return match.group(1).lower() if match else None


class MagnetJob(Job):
    type = 'magnet'
    PROGRESS_STATES = {'queued', 'downloading', 'compressing', 'uploading', 'magnet_conversion'}

    def __init__(self, job_id: str, magnet: str, torrent_id=None):
        super().__init__(job_id, magnet)
        self.filename = f'magnet_{job_id}'
        self.torrent_id = torrent_id
        self.download_links = []
        self.files = []
        self._selected = False

    def to_record(self) -> dict:
        rec = super().to_record()
        rec.update(torrent_id=self.torrent_id, download_links=self.download_links, files=self.files)
        return rec

    def load_record(self, rec: dict) -> None:
        super().load_record(rec)
        tid = rec.get('torrent_id')
        self.torrent_id = str(tid) if tid and TORRENT_ID_RE.match(str(tid)) else None
        self.download_links = [l for l in (rec.get('download_links') or []) if isinstance(l, dict)]
        self.files = rec.get('files') or []

    def public(self) -> dict:
        data = super().public()
        data.update(download_links=self.download_links, files_count=len(self.download_links))
        return data

    def run(self) -> None:
        client = RealDebridClient(REAL_DEBRID_API_KEY)
        self.status = 'processing'
        self.error = None
        self.checkpoint(force=True)

        if not self.torrent_id:
            self.message = 'Sending magnet to Real-Debrid…'
            try:
                result = client.add_magnet(self.url)
            except requests.HTTPError as exc:
                raise DownloadError(f'Real-Debrid refused the magnet: {rd_error_text(exc)}')
            except requests.RequestException as exc:
                raise DownloadError(f'Could not reach Real-Debrid: {truncate(exc, 200)}')
            torrent_id = str(result.get('id', ''))
            if not TORRENT_ID_RE.match(torrent_id):
                raise DownloadError('Unexpected response from Real-Debrid')
            self.torrent_id = torrent_id
            self.checkpoint(force=True)

        checks = 0
        api_failures = 0
        unrestrict_failures = 0
        while True:
            self.check_cancel()
            try:
                info = client.torrent_info(self.torrent_id)
                api_failures = 0
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else 0
                if code in (401, 403):
                    raise DownloadError(f'Real-Debrid rejected the request: {rd_error_text(exc)}')
                if code == 404:
                    raise DownloadError('The torrent no longer exists on Real-Debrid')
                api_failures += 1
                self._api_backoff(api_failures, rd_error_text(exc))
                continue
            except requests.RequestException as exc:
                api_failures += 1
                self._api_backoff(api_failures, truncate(exc, 150))
                continue

            checks += 1
            state = str(info.get('status', 'unknown'))
            if info.get('filename'):
                self.filename = safe_filename(info['filename'], self.filename)

            if state == 'downloaded':
                links = info.get('links') or []
                if not links and not self._selected:
                    self._select(client)
                elif links:
                    self.files = info.get('files') or []
                    self.download_links = self._unrestrict_all(client, links)
                    if self.download_links:
                        self.status = 'ready'
                        self.progress = 100
                        self.message = ''
                        return
                    unrestrict_failures += 1
                    if unrestrict_failures >= 10:
                        raise DownloadError('Real-Debrid did not return any usable download links')
                    self.message = 'Could not get download links yet, retrying…'
                else:
                    self.message = 'Torrent downloaded, waiting for links…'
            elif state in ('magnet_error', 'error', 'virus'):
                raise DownloadError(f'Real-Debrid reported: {state}')
            elif state == 'dead':
                seeders = info.get('seeders', 0)
                if not seeders and checks > 12:
                    raise DownloadError('Torrent appears to be dead (no seeders)')
                self.message = f'Status: dead - Seeders: {seeders} - waiting…'
            elif state == 'waiting_files_selection':
                self._select(client)
            elif state in self.PROGRESS_STATES:
                self._update_progress(state, info)
            else:
                self.message = f'Status: {truncate(state, 40)} - check #{checks}'

            self.checkpoint(force=checks % 5 == 0)
            self.sleep(5 if checks < 12 else 10 if checks < 60 else 30)

    def _api_backoff(self, failures: int, detail: str) -> None:
        if failures > 60:
            raise DownloadError(f'Real-Debrid API keeps failing: {detail}')
        self.message = f'Real-Debrid API error (will retry): {detail}'
        self.sleep(60)

    def _select(self, client: RealDebridClient) -> None:
        self.message = 'Selecting files…'
        try:
            client.select_files(self.torrent_id)
            self._selected = True
            self.message = 'Files selected, waiting for Real-Debrid…'
        except requests.RequestException as exc:
            self.message = f'Failed to select files (will retry): {truncate(exc, 150)}'

    def _update_progress(self, state: str, info: dict) -> None:
        try:
            progress = float(info.get('progress') or 0)
        except (TypeError, ValueError):
            progress = 0.0
        self.progress = max(0, min(99, int(progress)))
        speed = float(info.get('speed') or 0)
        size = float(info.get('bytes') or 0)
        done = size * progress / 100
        eta = f' - ETA: {format_duration((size - done) / speed)}' if speed > 0 and size > done else ''
        self.message = (f'Status: {state} - Progress: {progress:.1f}% - Seeders: {info.get("seeders", 0)}'
                        f' - Speed: {format_speed(speed)}{eta}')

    def _unrestrict_all(self, client: RealDebridClient, links: list) -> list:
        results = []
        for link in links:
            self.check_cancel()
            try:
                data = client.unrestrict_link(link)
            except requests.RequestException as exc:
                print(f'[{self.id}] failed to unrestrict a link: {exc}')
                continue
            download = str(data.get('download') or '')
            if not download.startswith('https://'):
                continue
            try:
                size = int(data.get('filesize') or 0)
            except (TypeError, ValueError):
                size = 0
            results.append({'filename': safe_filename(data.get('filename'), 'file'),
                             'download': download, 'filesize': size})
        return results


JOB_TYPES = {'direct': DirectJob, 'youtube': YouTubeJob, 'magnet': MagnetJob}


def load_index() -> None:
    """Load jobs from index.json and resume unfinished ones."""
    if not os.path.exists(INDEX_FILE):
        return
    try:
        with open(INDEX_FILE, 'r', encoding='utf-8') as fh:
            saved = json.load(fh)
    except Exception as exc:
        print(f'Error loading downloads index: {exc}')
        return
    if not isinstance(saved, dict):
        return

    to_resume = []
    for job_id, rec in saved.items():
        try:
            if not isinstance(rec, dict) or not JOB_ID_RE.match(str(job_id)):
                continue
            cls = JOB_TYPES.get(rec.get('type', 'direct'))
            if cls is None:
                continue
            job = cls(job_id, str(rec.get('url', '')))
            job.load_record(rec)
            if job.status in ACTIVE_STATUSES:
                if job.type == 'magnet' and not job.torrent_id and not job.url.startswith('magnet:?'):
                    job.fail('Cannot resume this torrent')
                else:
                    job.status = 'pending'
                    to_resume.append(job)
            with jobs_lock:
                jobs[job_id] = job
        except Exception as exc:
            print(f'Skipping broken index entry {job_id!r}: {exc}')

    print(f'Loaded {len(saved)} downloads from index, resuming {len(to_resume)}')
    for job in to_resume:
        job.start()


# --------------------------------------------------------------------------- #
# Tool availability (cached)
# --------------------------------------------------------------------------- #
_tool_cache = {'checked': 0.0, 'ytdlp': False, 'js': False}


def _refresh_tools() -> None:
    if time.monotonic() - _tool_cache['checked'] < 300 and _tool_cache['checked']:
        return
    ok = False
    if shutil.which('yt-dlp'):
        try:
            ok = subprocess.run(['yt-dlp', '--version'], capture_output=True, timeout=15,
                                env=subprocess_env()).returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            ok = False
    _tool_cache.update(checked=time.monotonic(), ytdlp=ok, js=bool(shutil.which('deno')))


def ytdlp_available() -> bool:
    _refresh_tools()
    return _tool_cache['ytdlp']


def js_runtime_available() -> bool:
    _refresh_tools()
    return _tool_cache['js']


# --------------------------------------------------------------------------- #
# Flask app
# --------------------------------------------------------------------------- #
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024
if TRUST_PROXY_COUNT:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUST_PROXY_COUNT, x_proto=TRUST_PROXY_COUNT)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


def api_error(message: str, code: int, **headers):
    resp = jsonify({'error': message})
    resp.status_code = code
    resp.headers.update(headers)
    return resp


def _host_allowed() -> bool:
    if '*' in ALLOWED_HOSTS:
        return True
    try:
        host = (urlsplit('//' + request.host).hostname or '').lower()
    except ValueError:
        return False
    return host in ALLOWED_HOSTS


def _auth_ok() -> bool:
    if not ACCESS_PASSWORD:
        return True
    header = request.headers.get('Authorization', '')
    if not header.lower().startswith('basic '):
        return False
    try:
        user, _, password = b64decode(header[6:].strip()).decode('utf-8').partition(':')
    except Exception:
        return False
    user_ok = hmac.compare_digest(user.encode(), ACCESS_USERNAME.encode())
    pass_ok = hmac.compare_digest(password.encode(), ACCESS_PASSWORD.encode())
    return user_ok and pass_ok


def _origin_ok() -> bool:
    origin = request.headers.get('Origin')
    if not origin:
        return True    # non-browser clients; browsers always send Origin on these requests
    try:
        return urlsplit(origin).netloc.lower() == request.host.lower()
    except ValueError:
        return False


@app.before_request
def security_checks():
    if not _host_allowed():
        return api_error('Invalid host header. Add this host name to ALLOWED_HOSTS.', 400)
    if request.endpoint == 'healthz':
        return None
    if not _auth_ok():
        return api_error('Authentication required', 401,
                         **{'WWW-Authenticate': 'Basic realm="File Downloader", charset="UTF-8"'})
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        if not _origin_ok():
            return api_error('Cross-origin request blocked', 403)
        if request.method == 'POST' and not request.is_json:
            return api_error('Content-Type must be application/json', 415)
    return None


@app.after_request
def security_headers(resp):
    resp.headers.setdefault('Content-Security-Policy', CSP)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
    resp.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    if resp.mimetype == 'application/json':
        resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.errorhandler(HTTPException)
def handle_http_error(exc: HTTPException):
    return api_error(exc.description if exc.code and exc.code < 500 else 'Internal server error', exc.code or 500)


@app.errorhandler(Exception)
def handle_unexpected_error(exc: Exception):
    traceback.print_exc()
    return api_error('Internal server error', 500)


def json_field(name: str) -> str:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return ''
    value = data.get(name)
    return value.strip() if isinstance(value, str) else ''


def get_job(job_id: str):
    if not JOB_ID_RE.match(job_id or ''):
        return None
    with jobs_lock:
        return jobs.get(job_id)


def register_job(job: Job, extra=None):
    with jobs_lock:
        active = sum(1 for j in jobs.values() if j.status in ACTIVE_STATUSES)
        if active >= MAX_ACTIVE_JOBS:
            raise TooBusy()
        jobs[job.id] = job
    log_job_start(job, request.remote_addr or '', request.headers.get('User-Agent', ''), extra)
    save_index()
    job.start()
    return jsonify({'success': True, 'download_id': job.id})


@app.get('/')
def index():
    return render_template('index.html')


@app.get('/healthz')
def healthz():
    return jsonify({'ok': True})


@app.get('/api/status')
def api_status():
    return jsonify({
        'real_debrid_configured': bool(REAL_DEBRID_API_KEY),
        'yt_dlp_available': ytdlp_available(),
        'js_runtime_available': js_runtime_available(),
    })


@app.post('/download')
def download_url():
    url = json_field('url')
    if not url:
        return api_error('URL is required', 400)
    try:
        parts = validate_http_url(url)
    except ValueError as exc:
        return api_error(str(exc), 400)

    host = parts.hostname.lower()
    try:
        if host in YTDLP_HOSTS:
            if not ytdlp_available():
                return api_error('yt-dlp is not installed on the server', 503)
            return register_job(YouTubeJob(new_job_id(), url), {'platform': 'yt-dlp', 'domain': host})
        # Fail fast with a clear message; the real check happens at connect time.
        resolve_destination(host, parts.port or (443 if parts.scheme.lower() == 'https' else 80))
        return register_job(DirectJob(new_job_id(), url), {'domain': host})
    except BlockedDestinationError as exc:
        return api_error(str(exc), 400)
    except (socket.gaierror, UnicodeError):
        return api_error(f'Could not resolve host {host}', 400)
    except TooBusy:
        return api_error('Too many active downloads, please try again later', 429)


@app.post('/magnet')
def download_magnet():
    magnet = json_field('magnet')
    if not magnet:
        return api_error('Magnet link is required', 400)
    if (not magnet.startswith('magnet:?') or len(magnet) > MAX_MAGNET_LENGTH
            or any(ord(ch) < 32 for ch in magnet) or not extract_btih(magnet)):
        return api_error('Invalid magnet link', 400)
    if not REAL_DEBRID_API_KEY:
        return api_error('Real-Debrid API key not configured', 503)
    try:
        return register_job(MagnetJob(new_job_id(), magnet),
                            {'service': 'real-debrid', 'hash': extract_btih(magnet)})
    except TooBusy:
        return api_error('Too many active downloads, please try again later', 429)


@app.get('/status')
def get_status():
    with jobs_lock:
        data = {job_id: job.public() for job_id, job in jobs.items()}
    return jsonify({'downloads': data})


@app.get('/rd-links/<job_id>')
def get_rd_links(job_id):
    job = get_job(job_id)
    if job is None:
        return api_error('Download not found', 404)
    if job.type != 'magnet':
        return api_error('Not a magnet download', 400)
    if job.status != 'ready':
        return api_error('Magnet not ready yet', 400)
    return jsonify({'filename': job.filename, 'links': job.download_links})


@app.get('/youtube-files/<job_id>')
def get_youtube_files(job_id):
    job = get_job(job_id)
    if job is None:
        return api_error('Download not found', 404)
    if job.type != 'youtube':
        return api_error('Not a YouTube download', 400)
    if job.status != 'completed':
        return api_error('YouTube download not completed yet', 400)
    data = job.public()
    return jsonify({'video_title': data['video_title'], 'video_duration': data['video_duration'],
                    'files': data['youtube_files']})


def serve_file(path: str, download_name: str):
    if not path or not is_within(path) or not os.path.isfile(path):
        return api_error('File not found', 404)
    return send_file(os.path.realpath(path), as_attachment=True,
                     download_name=download_name, conditional=True, max_age=0)


@app.get('/download/<job_id>')
def download_file(job_id):
    job = get_job(job_id)
    if job is None or job.type != 'direct':
        return api_error('Download not found', 404)
    if job.status != 'completed':
        return api_error('Download not completed', 400)
    return serve_file(job.filepath, job.filename)


@app.get('/download-youtube/<job_id>/<selector>')
def download_youtube_file(job_id, selector):
    job = get_job(job_id)
    if job is None or job.type != 'youtube':
        return api_error('Download not found', 404)
    if job.status != 'completed':
        return api_error('YouTube download not completed', 400)
    files = list(job.youtube_files)
    target = None
    if selector.isdigit() and int(selector) < len(files):
        target = files[int(selector)]
    elif selector in ('mp3', 'mp4'):      # backwards compatible URLs
        wanted = 'audio' if selector == 'mp3' else 'video'
        target = next((f for f in files if f['type'] == wanted), None)
    if target is None:
        return api_error('File not found', 404)
    return serve_file(target['filepath'], target['filename'])


@app.delete('/delete/<job_id>')
def delete_job(job_id):
    if not JOB_ID_RE.match(job_id or ''):
        return api_error('Download not found', 404)
    with jobs_lock:
        job = jobs.pop(job_id, None)
    if job is None:
        return api_error('Download not found', 404)
    job.cancel_event.set()
    job.abort()
    job.delete_files()
    save_index()
    return jsonify({'success': True})


@app.get('/torrents/active')
def get_active_torrents():
    if not REAL_DEBRID_API_KEY:
        return api_error('Real-Debrid API key not configured', 503)
    try:
        torrents = RealDebridClient(REAL_DEBRID_API_KEY).list_torrents()
    except requests.HTTPError as exc:
        return api_error(f'Real-Debrid error: {rd_error_text(exc)}', 502)
    except requests.RequestException:
        return api_error('Could not reach Real-Debrid', 502)
    active = [
        {
            'id': t.get('id'), 'filename': t.get('filename', 'Unknown'), 'status': t.get('status'),
            'progress': t.get('progress', 0), 'seeders': t.get('seeders', 0),
            'size': t.get('bytes', 0), 'added': t.get('added', ''),
        }
        for t in torrents if isinstance(t, dict)
        and t.get('status') in ('downloading', 'queued', 'waiting_files_selection')
    ]
    return jsonify({'torrents': active})


@app.post('/resume/<torrent_id>')
def resume_torrent_monitoring(torrent_id):
    if not REAL_DEBRID_API_KEY:
        return api_error('Real-Debrid API key not configured', 503)
    if not TORRENT_ID_RE.match(torrent_id or ''):
        return api_error('Invalid torrent id', 400)
    job = MagnetJob(new_job_id(), f'Real-Debrid torrent {torrent_id}', torrent_id=torrent_id)
    job.filename = f'torrent_{torrent_id}'
    try:
        return register_job(job, {'service': 'real-debrid', 'torrent_id': torrent_id, 'resumed': True})
    except TooBusy:
        return api_error('Too many active downloads, please try again later', 429)


# --------------------------------------------------------------------------- #
# Startup (runs on import so it also works under gunicorn)
# --------------------------------------------------------------------------- #
_initialised = False
_init_lock = threading.Lock()


def init_app_state() -> None:
    global _initialised
    with _init_lock:
        if _initialised:
            return
        _initialised = True
        os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)
        load_index()
        print('yt-dlp available' if ytdlp_available() else 'yt-dlp not found - YouTube downloads disabled')
        if ytdlp_available() and not js_runtime_available():
            print('WARNING: deno not found - yt-dlp YouTube support will be limited')
        if not ACCESS_PASSWORD:
            print('NOTE: ACCESS_PASSWORD is not set - anyone who can reach this app can use it')


init_app_state()

if __name__ == '__main__':
    # Local development only. In Docker the app is served by gunicorn.
    # Never enable debug=True on a reachable interface: the Werkzeug debugger
    # gives anyone who can open it a Python shell.
    app.run(host=os.getenv('HOST', '127.0.0.1'), port=_env_int('PORT', 5000, 1),
            debug=False, threaded=True)
