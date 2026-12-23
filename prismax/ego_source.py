"""Read Quark camera sets in place. Task IDs are supplied by the caller or the recording."""
from decimal import Decimal
import json
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urlsplit

from .errors import PrismaxValidationError

CAMERAS = [('head', 'head'), ('left-wrist', 'left_wrist'), ('right-wrist', 'right_wrist')]


def task_number(value):
    if isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise PrismaxValidationError('Invalid task_id')
    return value


def validate_task(m, selected):
    metadata = m.get('metadata', {})
    raw = m.get('source_metadata', {})
    for obj in (m, metadata, metadata.get('episode', {}), metadata.get('activity_tags', {}),
                raw, raw.get('activity_tags', {})):
        if 'task_id' in obj and task_number(obj['task_id']) != selected:
            raise PrismaxValidationError('Conflicting task_id')
    if not str(metadata.get('episode', {}).get('task') or '').strip():
        raise PrismaxValidationError('Missing task description')


def check_duration(files):
    durations = [Decimal(str(f['duration_seconds'])) for f in files]
    if durations and max(durations) - min(durations) > Decimal('2'):
        raise PrismaxValidationError('Video duration difference exceeds 2 seconds')


def read_json(p):
    if p.resolve() != p or p.stat().st_size > 1024 * 1024:
        raise PrismaxValidationError('Invalid metadata file')
    data = json.loads(p.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise PrismaxValidationError('Invalid metadata file')
    return data


def quark_episode(p):
    raw = read_json(p)
    tags = raw.get('activity_tags')
    if not isinstance(tags, dict):
        raise PrismaxValidationError('Missing activity_tags')
    for obj, fields in ((raw, ('collector_id', 'metadata_schema_version')),
                        (tags, ('task', 'environment', 'scene'))):
        for field in fields:
            if not isinstance(obj.get(field), str) or not obj[field].strip():
                raise PrismaxValidationError('Missing source ' + field)
    prefix = p.name[:-len('metadata.json')]
    videos = []
    for sensor, stem in CAMERAS:
        suffixes = ('.360', '.mp4') if sensor == 'head' else ('.mp4',)
        candidates = [prefix + stem + ext for ext in suffixes if (p.parent / (prefix + stem + ext)).is_file()]
        if len(candidates) != 1:
            raise PrismaxValidationError('Missing or ambiguous video: ' + stem)
        ref = raw.get('video_' + sensor.split('-')[0] + '_url')
        if ref:
            url = urlsplit(ref)
            if url.query or url.username or url.password or url.fragment:
                raise PrismaxValidationError('Remove temporary credentials from video URL')
            if PurePosixPath(unquote(url.path).replace(chr(92), '/')).name != candidates[0]:
                raise PrismaxValidationError('Conflicting video reference')
        videos.append(dict(sensor_id=sensor, url=candidates[0]))
    return dict(project='testing', upload_type='quark-raw-360', source_metadata=raw,
                metadata=dict(episode=dict(task=tags['task'].strip())), videos=videos)


def sources(root):
    normalized = list(root.rglob('manifest.json'))
    raw = sorted(p for p in root.rglob('*metadata.json')
                 if p.name == 'metadata.json' or p.name.endswith('_metadata.json'))
    if raw and normalized:
        raise PrismaxValidationError('Separate raw metadata and staged manifest folders')
    if not raw and not normalized:
        raise PrismaxValidationError('Expected a recording metadata.json or manifest.json')
    for p in raw or normalized:
        parent = p.parent.relative_to(root).as_posix() if p.parent != root else root.name
        if raw:
            prefix = p.name[:-len('_metadata.json')] if p.name != 'metadata.json' else ''
            key = (p.parent.relative_to(root)/prefix).as_posix() if prefix else parent
            yield p, key, quark_episode(p)
        else:
            yield p, parent, read_json(p)
