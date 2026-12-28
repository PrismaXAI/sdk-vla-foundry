import importlib.util
import unittest
from unittest.mock import Mock, call, patch

import requests

from prismax import ego
from prismax.errors import PrismaxApiError, PrismaxValidationError


class DirectManifestTest(unittest.TestCase):
    def setUp(self):
        self.row = dict(episode_key='000001', source_episode_id='session3', episode_id=42,
                        task_id=1, manifest_version=3, created_at_utc='2026-12-28T12:00:00+00:00', status='UPLOADING')
        self.record = dict(upload_id=25, vm_id='EGO-01', episodes=[self.row], status='UPLOADING')
        self.source = dict(project='test', metadata=dict(episode={'task': 'test'}),
                           source_metadata=dict(collector_id='test-only', activity_tags={'task': '测试'},
                                                private_url='do-not-copy'))
        self.files = [dict(relative_path='session3_' + sensor + ext, sensor_id=sensor,
                           size_bytes=120, sha256='private')
                      for sensor, ext in [('head', '.360'), ('left-wrist', '.MP4'), ('right-wrist', '.mp4')]]
        self.ep = dict(manifest=self.source, episode_key='session3', files=self.files)
        self.url = 'https://storage.googleapis.com/upload/storage/v1/b/example/o?upload_id=example'

    def test_stable_v3_document(self):
        doc = ego.build_ego_manifest(self.record, self.row, self.ep)
        self.assertEqual(doc['metadata'], dict(collector_id='test-only', activity_tags={'task': '测试'}))
        self.assertEqual([f['relative_path'] for f in doc['files']],
                         ['000001/head.360', '000001/left_wrist.mp4', '000001/right_wrist.mp4'])
        self.assertEqual(doc['created_at_utc'], self.row['created_at_utc'])
        self.assertNotIn('private', ego.canonical(doc))
        self.assertNotIn('do-not-copy', ego.canonical(doc))
        with self.assertRaises(PrismaxValidationError):
            ego.build_ego_manifest(self.record, dict(self.row, manifest_version=2), self.ep)

    @unittest.skipUnless(importlib.util.find_spec('google_crc32c'), 'requires Ego extras')
    @patch.object(ego.time, 'sleep')
    @patch.object(requests, 'put')
    def test_lost_response_does_not_repeat_put(self, put, sleep):
        api = Mock(retries=2, timeout=15)
        api.call.side_effect = [dict(session_url=self.url), dict(skip=True)]
        put.side_effect = requests.Timeout()
        doc = ego.build_ego_manifest(self.record, self.row, self.ep)
        ego.send_manifest(api, '/25/episodes/42', doc)
        body = ego.canonical(doc).encode()
        self.assertEqual(api.call.call_args_list,
                         [call('POST', '/25/episodes/42/manifest', {'size_bytes': len(body)})] * 2)
        put.assert_called_once()
        self.assertEqual(put.call_args.args, (self.url,))
        opts = put.call_args.kwargs
        self.assertEqual(opts['data'], body)
        self.assertFalse(opts['allow_redirects'])
        self.assertNotIn('Authorization', opts['headers'])
        self.assertTrue(opts['headers']['X-Goog-Hash'].startswith('crc32c='))
        api.call.side_effect = [dict(session_url='https://storage.googleapis.com.invalid/')]
        with self.assertRaises(PrismaxApiError):
            ego.send_manifest(api, '/25/episodes/42', doc)
        put.assert_called_once()

    @patch.object(ego, 'Checkpoints')
    @patch.object(ego, 'ImportAPI')
    @patch.object(ego, 'scan')
    @patch.object(ego, 'send_file')
    @patch.object(ego, 'send_manifest')
    def test_send_only_after_every_video(self, final, transfer, scan, client, cache):
        api = client.return_value
        api.status.return_value = self.record
        api.call.return_value = {'upload_id': 25}
        api.tasks.return_value = [{'task_id': 1}]
        scan.return_value = [self.ep], {('session3', f['relative_path']): 'local' for f in self.files}

        def upload():
            ego.import_folder('.', 37, 'internal_import', None, None, 30, 2, 3, False, 1, 60,
                              task_id=1, vm_id='EGO-01')

        transfer.side_effect = OSError('interrupted')
        with self.assertRaises(PrismaxApiError):
            upload()
        final.assert_not_called()
        transferred = []
        transfer.side_effect = lambda *args: transferred.append(args[3]['sensor_id'])
        final.side_effect = lambda *args: self.assertCountEqual(transferred, ['head', 'left-wrist', 'right-wrist'])
        upload()
        final.assert_called_once_with(api, '/25/episodes/42', ego.build_ego_manifest(self.record, self.row, self.ep))
        self.assertFalse(any(c.args[1].endswith('/commit') for c in api.call.call_args_list))
