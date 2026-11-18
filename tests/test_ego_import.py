import hashlib
import importlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from prismax import resume, status, upload, wait_for_upload
from prismax.ego import ImportAPI, send_file
from prismax.errors import PrismaxApiError, PrismaxValidationError


class EgoTransferTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('google') and importlib.util.find_spec('google.auth'), 'requires Ego extras')
    def test_station_passes_signed_identity_to_api(self):
        api = ImportAPI('https://ego.test', 'import-secret', 10, 1)
        api._identity = Mock(valid=True, token='signed-token')
        headers = api.headers()
        self.assertEqual(headers['Authorization'], 'Bearer import-secret')
        self.assertEqual(headers['X-Prismax-Import-Identity'], 'Bearer signed-token')
        self.assertEqual(headers['X-Serverless-Authorization'], 'Bearer signed-token')

    def test_invalid_type_never_routes_to_robot_api(self):
        with patch.object(importlib.import_module('prismax.upload'), '_build_client') as client:
            for fn, args in [(upload, ('unused',)), (resume, (1, 'unused')), (status, (1,)), (wait_for_upload, (1,))]:
                with self.subTest(fn=fn.__name__), self.assertRaises(PrismaxValidationError):
                    fn(*args, data_type='egoo')
            client.assert_not_called()

    def transfer(self, replies):
        api = Mock(timeout=10, retries=3, url='https://api.run.app')
        api.call.return_value = {'session_url': 'https://storage.googleapis.com/upload/test'}
        state = Mock()
        state.session.return_value = None
        calls = []

        def put(url, data, headers, **kwargs):
            calls.append((data, headers))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(status_code=reply[0], headers=reply[1])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'head.mp4'
            path.write_bytes(b'abcdef')
            f = dict(size_bytes=6, relative_path=path.name, crc32c='U7zv8Q==', sha256=hashlib.sha256(b'abcdef').hexdigest())
            with patch('prismax.ego.CHUNK', 3), patch('prismax.ego.requests.Session.put', side_effect=put), patch('prismax.ego.time.sleep'):
                send_file(api, '/1/episodes/2', path, f, state, Mock())
        return calls

    def test_lost_response_resumes_at_gcs_offset(self):
        calls = self.transfer(iter([requests.Timeout(), (308, {'Range': 'bytes=0-2'}), (200, {})]))
        self.assertEqual([body for body, _ in calls], [b'abc', b'', b'def'])
        self.assertEqual(calls[1][1]['Content-Range'], 'bytes */6')
        self.assertIn('X-Goog-Hash', calls[-1][1])

    def test_persistent_transport_failure_terminates(self):
        replies = iter([requests.Timeout(), (308, {}), requests.Timeout(), (308, {}),
                        requests.Timeout(), (308, {}), requests.Timeout()])
        with self.assertRaises(PrismaxApiError):
            self.transfer(replies)

    def test_source_must_be_internal(self):
        with self.assertRaisesRegex(PrismaxValidationError, 'internal_import'):
            upload('unused', data_type='ego', upload_source='sdk')
