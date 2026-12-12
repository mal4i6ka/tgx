import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import tgx_concierge_service as service


class Launchd:
    """Model the service registry separately from the next-login plists."""
    def __init__(self):
        self.loaded = {}
        self.mutations = []
        self.fail = None

    def __call__(self, argv, **kwargs):
        assert argv[0] == '/bin/launchctl' and not kwargs.get('shell')
        _, verb, target, *args = argv
        if verb != 'print':
            self.mutations.append((verb, target, *args))
        if verb == self.fail:
            return subprocess.CompletedProcess(argv, 1, '', 'Operation not permitted')
        if verb == 'print':
            if target not in self.loaded:
                return subprocess.CompletedProcess(argv, 113, '', 'Bad request.\nCould not find service in domain')
            stdout = (f'{target} = {{\n\tpath = {self.loaded[target]}\n\tstate = running\n'
                      '\tpid = 721\n\tresource coalition = {\n\t\tstate = active\n\t}\n}')
            return subprocess.CompletedProcess(argv, 0, stdout, '')
        if verb == 'bootstrap':
            path = Path(args[0])
            key = f"{target}/{plistlib.loads(path.read_bytes())['Label']}"
            assert key not in self.loaded
            self.loaded[key] = str(path)
        elif verb == 'bootout':
            del self.loaded[target]
        else:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, 0, '', '')


class ConciergeServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / 'a synthetic home'
        self.root = self.home / 'data' / 'job-concierge'
        self.entry = self.base / 'command dir' / 'tgx.py'
        self.daemon = Launchd()
        for p in (patch.object(service.Path, 'home', return_value=self.base / 'login'),
                  patch.object(service.subprocess, 'run', side_effect=self.daemon)):
            p.start()
            self.addCleanup(p.stop)

    def manage(self, action, root=None, platform='darwin'):
        with patch.object(service.sys, 'platform', platform):
            return service.manage(action, root or self.root, self.entry)

    def test_stars_service_does_not_stop_inbox(self):
        inbox=self.manage('start')
        with patch.object(service.sys,'platform','darwin'):
            def merchant(action):
                return service.manage(action,self.root,self.entry,payment_bot='@Example_Bot')
            result=merchant('start')
            settings=plistlib.loads(Path(result['plist']).read_bytes())
            self.assertEqual(settings['ProgramArguments'][-3:],['stars-listen','--as','example_bot'])
            self.assertNotEqual(inbox['label'],result['label'])
            self.assertFalse(merchant('stop')['loaded'])
        self.assertTrue(self.manage('status')['loaded'])
    def test_other_platforms_status_without_side_effects_and_actionable_error(self):
        self.assertEqual(self.manage('status', platform='linux')['state'], 'unsupported')
        for action in ('start', 'stop'):
            with self.assertRaisesRegex(service.ServiceError, 'tgx concierge run'):
                self.manage(action, platform='linux')
        service.subprocess.run.assert_not_called()
        self.assertEqual(list(self.base.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_start_preserves_logs_uses_current_interpreter_and_is_idempotent(self):
        self.root.mkdir(parents=True)
        events = self.root / 'events.log'
        events.write_text('existing event\n')
        events.chmod(0o644)
        result = self.manage('start')
        self.assertEqual((result['installed'], result['loaded'], result['state'], result['pid']),
                         (True, True, 'running', 721))
        plist = Path(result['plist'])
        settings = plistlib.loads(plist.read_bytes())
        self.assertEqual(settings['Label'], result['label'])
        self.assertEqual(settings['ProgramArguments'], [sys.executable, str(self.entry), 'concierge', 'run'])
        self.assertEqual(settings['EnvironmentVariables']['TGX_HOME'], str(self.home))
        self.assertEqual(settings['StandardOutPath'], str(events))
        self.assertEqual(settings['StandardErrorPath'], str(self.root / 'errors.log'))
        self.assertTrue(settings['RunAtLoad'] and settings['KeepAlive'])
        self.assertEqual(settings['Umask'], 0o077)
        for private in (plist, events, self.root / 'errors.log'):
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        self.assertEqual(events.read_text(), 'existing event\n')
        self.assertEqual(self.manage('start'), result)
        self.assertEqual([op[0] for op in self.daemon.mutations], ['bootstrap'])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_stop_persists_across_login_without_stopping_another_home(self):
        b = self.base / 'another' / 'data' / 'job-concierge'
        first, second = self.manage('start'), self.manage('start', b)
        self.assertNotEqual(first['label'], second['label'])
        alias = self.base / 'alias'
        alias.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.manage('status', alias / 'data' / 'job-concierge'), first)
        for _ in range(2):
            self.assertFalse(self.manage('stop')['loaded'])
            self.assertFalse(Path(first['plist']).exists())
            self.assertEqual(self.manage('status', b), second)
            self.assertTrue(Path(second['plist']).is_file())
        self.assertEqual([op[0] for op in self.daemon.mutations], ['bootstrap', 'bootstrap', 'bootout'])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_absent_service_status_and_stop_create_nothing(self):
        for action in ('status', 'stop'):
            result = self.manage(action)
            self.assertFalse(result['installed'] or result['loaded'])
            self.assertEqual(result['state'], 'stopped')
            self.assertEqual(list(self.base.iterdir()), [])
        self.assertEqual(self.daemon.mutations, [])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_failed_bootstrap_does_not_leave_autostart_installed(self):
        plist = Path(self.manage('status')['plist'])
        self.daemon.fail = 'bootstrap'
        with self.assertRaisesRegex(service.ServiceError, 'Operation not permitted'):
            self.manage('start')
        self.assertFalse(plist.exists())
        self.assertEqual(self.daemon.loaded, {})

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_bootout_and_probe_failures_do_not_claim_success_or_delete_plist(self):
        first = self.manage('start')
        plist = Path(first['plist'])
        self.daemon.fail = 'bootout'
        with self.assertRaisesRegex(service.ServiceError, 'Operation not permitted'):
            self.manage('stop')
        self.assertTrue(plist.is_file())
        self.daemon.fail = 'print'
        self.assertIsNone(self.manage('status')['loaded'])
        with self.assertRaisesRegex(service.ServiceError, 'Operation not permitted'):
            self.manage('stop')
        self.assertTrue(plist.is_file())

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_refuses_to_bootout_job_loaded_from_another_path(self):
        info = self.manage('status')
        target = f"gui/{os.getuid()}/{info['label']}"
        self.daemon.loaded[target] = str(self.base / 'elsewhere.plist')
        for action in ('start', 'stop'):
            with self.assertRaisesRegex(service.ServiceError, 'not loaded from'):
                self.manage(action)
        self.assertIn(target, self.daemon.loaded)
        self.assertEqual(self.daemon.mutations, [])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_never_overwrites_or_removes_plist_for_another_service(self):
        plist = Path(self.manage('status')['plist'])
        plist.parent.mkdir(parents=True)
        original = plistlib.dumps({'Label': 'test.other'})
        plist.write_bytes(original)
        for action in ('start', 'stop'):
            with self.assertRaisesRegex(service.ServiceError, 'Unexpected LaunchAgent label'):
                self.manage(action)
        self.assertEqual(plist.read_bytes(), original)
        self.assertEqual(self.daemon.mutations, [])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_invalid_plist_cannot_be_mistaken_for_an_absent_service(self):
        plist = Path(self.manage('status')['plist'])
        plist.parent.mkdir(parents=True)
        contents = b'<?xml version="1.0"?><plist><dict>'
        plist.write_bytes(contents)
        with self.assertRaisesRegex(service.ServiceError, 'Invalid LaunchAgent plist'):
            self.manage('start')
        self.assertEqual(plist.read_bytes(), contents)
        self.assertEqual(self.daemon.mutations, [])

    @unittest.skipUnless(os.name == 'posix', 'mocked macOS filesystem semantics')
    def test_redirected_private_log_does_not_modify_an_unrelated_file(self):
        self.root.mkdir(parents=True)
        other = self.base / 'unrelated'
        other.write_text('preserve')
        other.chmod(0o644)
        (self.root / 'errors.log').symlink_to(other)
        with self.assertRaises(service.ServiceError):
            self.manage('start')
        self.assertEqual(other.read_text(), 'preserve')
        self.assertEqual(stat.S_IMODE(other.stat().st_mode), 0o644)
        self.assertFalse(self.manage('status')['installed'])
        self.assertEqual(self.daemon.mutations, [])


if __name__ == '__main__':
    unittest.main()
