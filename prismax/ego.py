"""Internal Ego import. Upload each episode's videos and then its manifest directly to GCS."""
import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import Lock
from urllib.parse import unquote, urlsplit

import requests

from .ego_source import sources, check_duration, validate_task, task_number
from .errors import PrismaxApiError, PrismaxValidationError

CHUNK = 8 * 1024 * 1024
TERMINAL = {'READY', 'PARTIALLY_READY', 'FAILED'}


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)


def build_ego_manifest(record, row, episode):
    """Build the public v3 file list from local data and stable registration fields."""
    if row.get('manifest_version') != 3 or not row.get('created_at_utc'):
        raise PrismaxValidationError('The Ego API must support direct v3 manifest uploads')
    source = episode['manifest']
    raw = source.get('source_metadata', {})
    meta = {k: raw[k] for k in ('collector_id', 'metadata_schema_version') if k in raw}
    meta['activity_tags'] = raw.get('activity_tags', source['metadata'].get(
        'activity_tags', {'task': source['metadata']['episode']['task']}))
    files = []
    for f in episode['files']:
        sensor = f['sensor_id']
        stem = {'left-wrist': 'left_wrist', 'right-wrist': 'right_wrist'}.get(sensor, sensor)
        suffix = PurePosixPath(f['relative_path']).suffix.lower()
        files.append(dict(relative_path=row['episode_key'] + '/' + stem + suffix,
                          sensor_id=sensor, size_bytes=f['size_bytes'],
                          content_type='video/mp4' if suffix == '.mp4' else 'application/octet-stream'))
    return dict(manifest_version=3, upload_id=record['upload_id'], episode_key=row['episode_key'],
                task_id=row['task_id'], vm_id=record['vm_id'], created_at_utc=row['created_at_utc'],
                metadata=meta, files=files)


def send_manifest(api, endpoint, manifest):
    """A small, immutable final object. Recheck existence after an ambiguous PUT."""
    import google_crc32c
    body = canonical(manifest).encode()
    size = len(body)
    crc = base64.b64encode(google_crc32c.Checksum(body).digest()).decode()
    headers = {'Content-Type': 'application/json', 'X-Goog-Hash': 'crc32c=' + crc,
               'Content-Range': f'bytes 0-{size - 1}/{size}'}
    for attempt in range(api.retries):
        session = api.call('POST', endpoint + '/manifest', {'size_bytes': size})
        if session.get('skip'):
            return
        url = session.get('session_url', '')
        if not url.startswith('https://storage.googleapis.com/'):
            raise PrismaxApiError('Unexpected storage upload endpoint')
        try:
            res = requests.put(url, data=body, headers=headers, timeout=api.timeout, allow_redirects=False)
            if res.status_code in (200, 201):
                return
            if res.status_code < 500 and res.status_code not in (308, 404, 408, 410, 412, 429):
                raise PrismaxApiError(f'GCS rejected _MANIFEST.json: HTTP {res.status_code}')
        except requests.RequestException:
            pass  # Do not expose the session URI in exceptions.
        if attempt + 1 < api.retries:
            time.sleep(min(2**attempt, 8))
    raise PrismaxApiError('Manifest transfer interrupted. Resume the same upload.')


def describe(path, sensor):
    try:
        import google_crc32c
    except ImportError as exc:
        raise PrismaxValidationError('Install prismax[ego] for internal imports.') from exc
    sha, crc = hashlib.sha256(), google_crc32c.Checksum()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(CHUNK), b''):
            sha.update(block)
            crc.update(block)
    try:
        result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)],
                                capture_output=True, text=True, check=True, timeout=120)
        duration = float(result.stdout.strip())
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise PrismaxValidationError(f'Cannot read duration with ffprobe: {path.name}') from exc
    return dict(relative_path=path.name, sensor_id=sensor, size_bytes=path.stat().st_size, duration_seconds=duration,
                sha256=sha.hexdigest(), crc32c=base64.b64encode(crc.digest()).decode())


def scan(folder, cache=None, task_id=None, project=None):
    root = Path(folder).resolve()
    episodes, paths = [], {}
    try:
        inputs = list(sources(root))
        for source, key, manifest in inputs:
            if task_id is not None:
                validate_task(manifest, task_number(task_id))
                if project and project != manifest['project']:
                    raise PrismaxValidationError('Wrong task project')
        for source, key, manifest in inputs:
            files = []
            for video in manifest['videos']:
                name = PurePosixPath(unquote(urlsplit(video['url']).path)).name
                path = (source.parent / name).resolve()
                if path.parent != source.parent or path.name != name or not path.is_file():
                    raise ValueError(f'Missing local video {name}')
                files.append(cache.describe(path, video['sensor_id']) if cache else describe(path, video['sensor_id']))
                paths[key, name] = path
            if task_id is not None:
                check_duration(files)
            episodes.append(dict(episode_key=key, manifest=manifest, files=files))
    except PrismaxValidationError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise PrismaxValidationError('Invalid Ego recording metadata') from exc
    return episodes, paths


class ImportAPI:
    def __init__(self, url, token, timeout, retries):
        self.url = (url or os.getenv('PRISMAX_EGO_URL', '')).rstrip('/')
        self.token = token or os.getenv('PRISMAX_EGO_IMPORT_TOKEN')
        if not self.url.startswith('https://') or not self.token:
            raise PrismaxValidationError('Configure the HTTPS PRISMAX_EGO_URL and PRISMAX_EGO_IMPORT_TOKEN.')
        self.timeout, self.retries = timeout, max(1, retries)
        self._identity = None
        self._identity_lock = Lock()

    def headers(self):
        from google.auth.compute_engine import IDTokenCredentials
        from google.auth.transport.requests import Request
        with self._identity_lock:
            transport = Request()
            if self._identity is None:
                self._identity = IDTokenCredentials(transport, self.url, use_metadata_identity_endpoint=True)
            if not self._identity.valid:
                self._identity.refresh(transport)
            return {'Authorization': 'Bearer ' + self.token,
                    'X-Serverless-Authorization': 'Bearer ' + self._identity.token,
                    'X-Prismax-Import-Identity': 'Bearer ' + self._identity.token}

    def call(self, method, path, payload=None):
        for attempt in range(self.retries):
            try:
                response = requests.request(method, self.url + '/v1/ego/uploads' + path, json=payload,
                                            headers=self.headers(), timeout=self.timeout, allow_redirects=False)
                if 200 <= response.status_code < 300:
                    return response.json() if response.content else {}
                if response.status_code not in (408, 429) and response.status_code < 500:
                    raise PrismaxApiError(f'Ego API {response.status_code}: {response.text[:250]}')
                reason = f'HTTP {response.status_code}'
            except requests.RequestException as exc:
                reason = type(exc).__name__
            if attempt + 1 < self.retries:
                time.sleep(min(2**attempt, 8))
        raise PrismaxApiError(f'Ego API unavailable: {reason}')

    def tasks(self, project='testing'):
        from urllib.parse import urlencode
        return self.call('GET', '/tasks?' + urlencode({'project': project}))['tasks']

    def status(self, uid):
        return self.call('GET', f'/{int(uid)}')

    def wait(self, uid, interval, maximum):
        end = time.monotonic() + maximum
        while True:
            result = self.status(uid)
            if result['status'] in TERMINAL:
                return result
            if time.monotonic() >= end:
                raise PrismaxApiError(f'Timed out waiting for Ego upload {uid}')
            time.sleep(min(max(0.1, interval), max(0, end - time.monotonic())))


class Checkpoints:
    """Session URIs are bearer credentials. Keep them in the importing user's profile."""

    def __init__(self):
        root = Path(os.getenv('LOCALAPPDATA') or Path.home()) / '.prismax'
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / 'ego-resume.sqlite3'
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS local_files (path TEXT PRIMARY KEY, stamp TEXT NOT NULL, details TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, uri TEXT NOT NULL)')

    def connect(self):
        return sqlite3.connect(self.path, timeout=20)

    def describe(self, path, sensor):
        def stamp():
            stat = path.stat()
            return canonical([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
        before = stamp()
        with self.connect() as db:
            row = db.execute('SELECT details FROM local_files WHERE path=? AND stamp=?',
                             (str(path), before)).fetchone()
            if row:
                return dict(json.loads(row[0]), sensor_id=sensor)
            details = describe(path, sensor)
            if stamp() != before:
                raise PrismaxValidationError(f'Video changed during hashing: {path.name}')
            db.execute('INSERT OR REPLACE INTO local_files VALUES (?,?,?)',
                       (str(path), before, canonical(details)))
            return details

    def session(self, key, uri=None):
        with self.connect() as db:
            if uri is None:
                row = db.execute('SELECT uri FROM sessions WHERE id=?', (key,)).fetchone()
                return row[0] if row else None
            if uri:
                db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?)', (key, uri))
            else:
                db.execute('DELETE FROM sessions WHERE id=?', (key,))


def send_file(api, endpoint, local, file, state, report):
    size = file['size_bytes']
    key = canonical([api.url, endpoint, file['relative_path'], file['sha256']])
    uri = state.session(key)
    failures = 0
    high_water = -1
    offset = None
    with local.open('rb') as handle, requests.Session() as transport:
        while failures < api.retries:
            if not uri:
                session = api.call('POST', endpoint + '/file', {'relative_path': file['relative_path']})
                if session.get('skip'):
                    state.session(key, '')
                    report(size)
                    return
                uri = session['session_url']
                if not uri.startswith('https://storage.googleapis.com/'):
                    raise PrismaxApiError('Unexpected storage upload endpoint')
                state.session(key, uri)
                offset = 0
            if offset is None or offset == size:
                data, span = b'', f'bytes */{size}'
            else:
                handle.seek(offset)
                data = handle.read(min(CHUNK, size - offset))
                if not data:
                    raise PrismaxValidationError('Local video changed while uploading')
                span = f'bytes {offset}-{offset+len(data)-1}/{size}'
            try:
                headers = {'Content-Range': span}
                if data and offset + len(data) == size:
                    headers['X-Goog-Hash'] = 'crc32c=' + file['crc32c']
                response = transport.put(uri, data=data, headers=headers, timeout=api.timeout, allow_redirects=False)
                if response.status_code in (200, 201):
                    state.session(key, '')
                    report(size)
                    return
                if response.status_code == 308:
                    received = response.headers.get('Range')
                    match = re.fullmatch(r'bytes=0-(\d+)', received or '')
                    if received and not match:
                        raise PrismaxApiError('Invalid resumable offset')
                    new = int(match.group(1)) + 1 if match else 0
                    if new > size:
                        raise PrismaxApiError('Invalid resumable offset')
                    if new > high_water:
                        high_water, failures = new, 0
                    elif data or new == size:
                        failures += 1
                    offset = new
                    report(offset)
                    continue
                if response.status_code in (404, 410, 412):
                    state.session(key, '')
                    uri = None
                    high_water = -1
                elif response.status_code < 500 and response.status_code not in (408, 429):
                    raise PrismaxApiError(f'GCS rejected {local.name}: HTTP {response.status_code}')
            except requests.RequestException:
                pass  # Query server offset before sending any more bytes.
            failures += 1
            offset = None
            time.sleep(min(2**(failures - 1), 8))
    raise PrismaxApiError(f'Transfer interrupted for {local.name}. Resume the same batch.')


def import_folder(folder, operator, source, url, token, timeout, retries, concurrency, wait, interval, maximum,
                  batch_key=None, resume_id=None, task_id=None, vm_id=None, station_id=None):
    if source != 'internal_import':
        raise PrismaxValidationError('Ego currently accepts authenticated internal_import uploads.')
    api = ImportAPI(url, token, timeout, retries)
    existing = api.status(resume_id) if resume_id is not None else None
    if existing:
        if existing['status'] in TERMINAL:
            return existing
        operator = existing['user_id']
        batch_key = existing['idempotency_key']
        task_id, vm_id = existing.get('task_id'), existing.get('vm_id', existing.get('station_id'))
    else:
        task_id = task_number(task_id)
        if station_id is not None and vm_id is not None and vm_id != station_id:
            raise PrismaxValidationError('Conflicting VM IDs')
        vm_id = vm_id or station_id or os.environ.get('PRISMAX_EGO_VM_ID') or os.environ.get('PRISMAX_EGO_STATION_ID')
        if not vm_id:
            raise PrismaxValidationError('vm_id is required')

    if not operator:
        raise PrismaxValidationError('operator_user_id is required')
    state = Checkpoints()
    episodes, paths = scan(folder, state, task_id)
    if not existing and not any(t['task_id'] == task_id for t in api.tasks(episodes[0]['manifest']['project'])):
        raise PrismaxValidationError('Unknown or inactive task_id')
    body = dict(operator_user_id=operator, upload_source=source, episodes=episodes)
    if task_id is not None:
        body.update(task_id=task_id, vm_id=vm_id)
    # Keep the automatic key stable for retries of dev3 uploads.
    legacy = dict(body)
    if 'vm_id' in legacy:
        legacy['station_id'] = legacy.pop('vm_id')
    body['idempotency_key'] = legacy['idempotency_key'] = batch_key or hashlib.sha256(canonical(legacy).encode()).hexdigest()
    if existing and not any(hashlib.sha256(canonical(candidate).encode()).hexdigest() == existing['request_sha256']
                            for candidate in (body, legacy)):
        raise PrismaxValidationError('Local input differs from registered batch')
    uid = resume_id if existing else api.call('POST', '', body)['upload_id']
    record = existing or api.status(uid)
    if record['status'] in TERMINAL:
        return record
    indexed = {ep.get('source_episode_id') or ep['episode_key']: ep for ep in record['episodes']}
    counts = {}
    lock = Lock()
    last = 0.

    def report(key, value, force=False):
        nonlocal last
        with lock:
            counts[key] = value
            if force or time.monotonic() - last >= 15:
                api.call('POST', f'/{uid}/progress', {'uploaded_size_bytes': sum(counts.values())})
                last = time.monotonic()
    for ep in episodes:
        key = ep['episode_key']
        row = indexed[key]
        if row['status'] != 'UPLOADING':
            if row.get('uploaded_at'):
                for f in ep['files']:
                    counts[key, f['relative_path']] = f['size_bytes']
            continue
        endpoint = f"/{uid}/episodes/{row['episode_id']}"
        manifest = build_ego_manifest(record, row, ep)

        def transfer(f):
            name = f['relative_path']
            send_file(api, endpoint, paths[key, name], f, state, lambda n: report((key, name), n))
        try:
            with ThreadPoolExecutor(max_workers=max(1, min(8, concurrency))) as pool:
                list(pool.map(transfer, ep['files']))
            send_manifest(api, endpoint, manifest)
        except (OSError, PrismaxApiError) as exc:
            raise PrismaxApiError(f'Ego upload {uid} interrupted. Resume with the same folder and upload ID. {exc}',
                                 details={'upload_id': uid}) from exc
    report(('batch', ''), 0, True)
    return api.wait(uid, interval, maximum) if wait else api.status(uid)


def main():
    import argparse
    from getpass import getpass
    from . import upload, resume, status
    parser = argparse.ArgumentParser(description='Import Ego recordings from the Ego VM')
    parser.add_argument('--folder', type=Path)
    parser.add_argument('--operator', type=int)
    parser.add_argument('--task-id', type=int)
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument('--vm-id')
    identity.add_argument('--station-id', dest='vm_id', help=argparse.SUPPRESS)
    parser.add_argument('--batch-key')
    parser.add_argument('--resume', type=int, metavar='UPLOAD_ID')
    parser.add_argument('--status', type=int, metavar='UPLOAD_ID')
    parser.add_argument('--summary', action='store_true')
    parser.add_argument('--wait', action='store_true')
    args = parser.parse_args()
    token = os.environ.get('PRISMAX_EGO_IMPORT_TOKEN') or getpass('Internal import token: ')
    options = dict(data_type='ego', import_token=token)
    if args.status is not None:
        result = status(args.status, **options)
    elif args.summary:
        suffix = '?operator_user_id=' + str(args.operator) if args.operator is not None else ''
        result = ImportAPI(None, token, 60, 3).call('GET', suffix)
    elif args.folder is None:
        parser.error('--folder is required for uploads')
    elif args.resume is not None:
        result = resume(args.resume, args.folder, wait=args.wait, **options)
    elif args.operator is None:
        parser.error('--operator is required to start a new batch')
    else:
        result = upload(args.folder, task_id=args.task_id, vm_id=args.vm_id, operator_user_id=args.operator, idempotency_key=args.batch_key,
                        upload_source='internal_import', wait=args.wait, **options)
    print(json.dumps(result, indent=2))
    return 2 if result.get('status') in ('PARTIALLY_READY', 'FAILED') else 0


if __name__ == '__main__':
    raise SystemExit(main())
