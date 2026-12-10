import http.client
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tgx_windows as windows
from tgx_callweb import Dashboard
from tgx_direct import DirectWindow
from tgx_webapp import Host


class WindowControlTest(unittest.TestCase):
    def test_agent_routes_reject_untrusted_callers_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(windows, 'DATA', Path(tmp)), \
                patch.object(windows, 'REGISTRY', Path(tmp) / 'windows.json'):
            for window in (Dashboard('test', '', list), Host('test', 'https://example.org'),
                           DirectWindow('test', 'about:blank')):
                server = window.server
                url = f'http://127.0.0.1:{server.server_port}/'
                window.thread.start()
                try:
                    with self.subTest(window=type(window).__name__):
                        windows.register('test', 'test', url, server.control_key)
                        self.assertEqual(windows.REGISTRY.stat().st_mode & 0o777, 0o600)
                        self.assertNotIn(server.control_key, str(windows.listing()))
                        auth = {'Authorization': 'Bearer ' + server.control_key}
                        for headers in ({}, {'Authorization': 'Bearer wrong'},
                                        {**auth, 'Origin': 'https://example.org'}, {**auth, 'Host': 'example.org'}):
                            for method, path in [('GET', '/mcp/snapshot'), ('POST', '/mcp/ask')]:
                                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                                try:
                                    conn.request(method, path, headers=headers)
                                    self.assertEqual(conn.getresponse().status, 403)
                                finally:
                                    conn.close()
                        if isinstance(window, DirectWindow):
                            with patch.object(window, 'snapshot', return_value={'marker': 12}), \
                                    patch.object(window, 'run', return_value='done') as run:
                                self.assertEqual(windows.snapshot()['marker'], 12)
                                self.assertEqual(windows.call('', 'reload'), 'done')
                                run.assert_called_once_with('reload', {})
                        else:
                            self.assertIn('состояние', windows.snapshot())
                            with patch.object(window.bridge, 'ask', return_value='done') as ask:
                                self.assertEqual(windows.call('', 'back'), 'done')
                                ask.assert_called_once()
                finally:
                    windows.unregister(url)
                    server.shutdown()
                    server.server_close()
                    window.thread.join()
