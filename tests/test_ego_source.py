"""The ingest contract is checked before registering any files."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from prismax import ego, upload
from prismax.errors import PrismaxValidationError


class SourceTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.meta = dict(metadata_schema_version='1.0', collector_id='fixture',
                         recording_duration_seconds=999, activity_tags=dict(
                             task='Fold a towel', scene='desk', environment='inside', extra=['blue']))
        self.cache = Mock()
        self.cache.describe.side_effect = lambda p, s: dict(
            relative_path=p.name, sensor_id=s, duration_seconds=4 if s == 'head' else 6)

    def add(self, session, **updates):
        for suffix in ('head.360', 'left_wrist.mp4', 'right_wrist.mp4'):
            (self.root / (session+'_'+suffix)).write_bytes(suffix.encode())
        (self.root / (session+'_metadata.json')).write_text(json.dumps(dict(self.meta, **updates)))

    def test_sources_and_manual_id(self):
        self.add('session3', task_id='7')
        self.add('session2')
        eps, paths = ego.scan(self.root, self.cache, 7, 'testing')
        self.assertEqual([ep['episode_key'] for ep in eps], ['session2','session3'])
        self.assertEqual(len(paths), 6)
        self.assertEqual(eps[0]['manifest']['source_metadata'], self.meta)
        self.assertEqual(eps[0]['files'][0]['duration_seconds'], 4)
        self.assertEqual(eps[1]['manifest']['source_metadata']['task_id'], '7')

    def test_no_overrides_even_in_last_episode(self):
        self.add('first')
        for bad in (8, True, '07', '7.0', None, 7.0):
            self.add('last', task_id=bad)
            with self.assertRaises(PrismaxValidationError):
                ego.scan(self.root, self.cache, 7, 'testing')
        self.cache.describe.assert_not_called()

    def test_strict_video_set_and_duration(self):
        self.add('a')
        self.cache.describe.side_effect=lambda p,s: dict(duration_seconds=4 if s=='head' else 6.000001)
        with self.assertRaisesRegex(PrismaxValidationError,'2 seconds'):
            ego.scan(self.root, self.cache, 7)
        (self.root/'a_right_wrist.mp4').unlink()
        with self.assertRaisesRegex(PrismaxValidationError,'right_wrist'):
            ego.scan(self.root, self.cache, 7)

    def test_active_task_checked_before_post(self):
        self.add('a')
        with patch.object(ego,'Checkpoints',return_value=self.cache), patch.object(ego,'ImportAPI') as api:
            api.return_value.tasks.return_value=[dict(task_id=8)]
            with self.assertRaisesRegex(PrismaxValidationError, 'inactive'):
                upload(self.root, data_type='ego', upload_source='internal_import',
                       operator_user_id=37, vm_id='TEST-01', task_id=7)
            api.return_value.call.assert_not_called()

    def test_conflicting_nested_id_cannot_silently_override(self):
        self.add('a', task_id=7, activity_tags=dict(self.meta['activity_tags'], task_id=8))
        with self.assertRaisesRegex(PrismaxValidationError, 'Conflicting'):
            ego.scan(self.root, self.cache, 7)

    def test_ego_vm_id_and_retry(self):
        self.add('a')
        with patch.object(ego, 'Checkpoints', return_value=self.cache), patch.object(ego, 'ImportAPI') as api:
            client = api.return_value
            client.tasks.return_value = [dict(task_id=7)]
            client.call.return_value = dict(upload_id=1)
            client.status.return_value = dict(status='READY')
            args = dict(data_type='ego', upload_source='internal_import', operator_user_id=37, task_id=7)
            upload(self.root, vm_id='TEST-01', **args)
            body = client.call.call_args.args[2]
            self.assertEqual(body['vm_id'], 'TEST-01')
            self.assertNotIn('station_id', body)
            upload(self.root, station_id='TEST-01', **args)
            self.assertEqual(client.call.call_args.args[2], body)
            with self.assertRaisesRegex(PrismaxValidationError, 'Conflicting'):
                upload(self.root, vm_id='TEST-02', station_id='TEST-01', **args)

    def test_legacy_manifest(self):
        (self.root/'head.mp4').touch()
        path = self.root/'manifest.json'
        manifest = dict(project='testing',upload_type='synthetic', metadata=dict(episode=dict(task='Test',task_id=8)),
                        videos=[dict(sensor_id='head',url='head.mp4')])
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(PrismaxValidationError, 'Conflicting'):
            ego.scan(self.root, self.cache, 7)
        self.assertEqual(ego.scan(self.root, self.cache, 8)[0][0]['manifest'], manifest)
