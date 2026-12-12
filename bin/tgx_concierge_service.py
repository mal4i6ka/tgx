"""Manage only this TGX_HOME's macOS concierge LaunchAgent."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
from xml.parsers.expat import ExpatError


class ServiceError(RuntimeError):
    """An actionable service management error, suitable for display by the CLI."""


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(['/bin/launchctl', *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors='replace', timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ServiceError(f'launchctl {args[0]}: {exc}') from exc


def _failure(result: subprocess.CompletedProcess) -> ServiceError:
    detail = result.stderr.strip() or f'exit {result.returncode}'
    return ServiceError(f'launchctl {result.args[1]}: {detail}')


def _probe(target: str, plist: Path) -> dict:
    result = _launchctl('print', target)
    if result.returncode:
        if 'could not find service' in result.stderr.lower():
            return {'state': 'stopped', 'loaded': False, 'pid': None}
        raise _failure(result)
    # Select only top-level fields, not a nested resource coalition's state.
    fields = dict(re.findall(r'^\t(path|state|pid) = (.+)$', result.stdout, re.M))
    if not fields.get('path') or Path(fields['path']).resolve() != plist.resolve():
        raise ServiceError(f'{target} was not loaded from {plist}; refusing to manage it')
    pid = fields.get('pid', '')
    return {'state': fields.get('state', 'loaded'), 'loaded': True,
            'pid': int(pid) if pid.isdecimal() else None}


@contextmanager
def _serialize(directory: Path):
    # Concurrent starts must not roll back another successful bootstrap. Use
    # an existing directory inode rather than leaving lock plists at login.
    import fcntl  # foreground/status must also import on non-POSIX platforms
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        # Stop before any LaunchAgents directory exists: still probe for a
        # loaded agent whose plist has since been removed.
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_owned(plist: Path, label: str) -> bytes | None:
    try:
        mode = plist.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ServiceError(f'Refusing to manage non-regular LaunchAgent plist: {plist}')
    data = plist.read_bytes()
    try:
        contents = plistlib.loads(data)
    except (ValueError, plistlib.InvalidFileException, EOFError, ExpatError) as exc:
        raise ServiceError(f'Invalid LaunchAgent plist: {plist}') from exc
    if not isinstance(contents, dict) or contents.get('Label') != label:
        raise ServiceError(f'Unexpected LaunchAgent label in {plist}; leaving it untouched')
    return data


def _atomic(plist: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=plist.parent, prefix='.tgx-', delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.replace(tmp, plist)
        finally:
            tmp.unlink(missing_ok=True)


def _private_logs(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ('events.log', 'errors.log'):
        path = root / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ServiceError(f'Not a regular log file: {path}')
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def manage(action: str, root: Path, entry: Path, *, payment_bot: str | None = None) -> dict:
    if action not in {'start', 'stop', 'status'}:
        raise ValueError(f'Unknown concierge service action: {action}')
    home = root.expanduser().absolute().parents[1].resolve()
    root = home / 'data' / 'job-concierge'
    label = 'org.tgx.concierge.' + hashlib.sha256(os.fsencode(home)).hexdigest()
    command = ['concierge','run']
    logroot = root
    if payment_bot is not None:
        bot = payment_bot.removeprefix('@').lower()
        if not re.fullmatch(r'[a-z][a-z0-9_]{1,28}bot', bot):
            raise ValueError('Укажите username платёжного бота')
        label += '.stars.' + bot
        command = ['concierge','stars-listen','--as',bot]
        logroot = root / ('stars-' + bot)
    supported = sys.platform == 'darwin'
    info = {'supported': supported, 'label': label, 'plist': None, 'installed': False}
    if not supported:
        if action == 'status':
            return dict(info, state='unsupported', loaded=False, pid=None)
        raise ServiceError('Concierge background service requires macOS launchd; use tgx concierge run instead')

    plist = Path.home() / 'Library' / 'LaunchAgents' / (label + '.plist')
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{label}'
    info.update(plist=str(plist), installed=plist.is_file())
    try:
        if action == 'status':
            return {**info, **_probe(target, plist)}
        if action == 'start':
            plist.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _serialize(plist.parent):
            old = _read_owned(plist, label)
            current = _probe(target, plist)
            if action == 'stop':
                if current['loaded']:
                    result = _launchctl('bootout', target)
                    if result.returncode:
                        raise _failure(result)
                plist.unlink(missing_ok=True)  # otherwise login would start it again
                return dict(info, installed=False, state='stopped', loaded=False, pid=None)

            desired = plistlib.dumps({
                'Label': label, 'ProgramArguments': [sys.executable, str(entry.resolve()), *command],
                'EnvironmentVariables': {'TGX_HOME': str(home), 'PYTHONUNBUFFERED': '1'},
                'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30, 'Umask': 0o077,
                'StandardOutPath': str(logroot / 'events.log'), 'StandardErrorPath': str(logroot / 'errors.log'),
            })
            if current['loaded']:
                if old != desired:
                    raise ServiceError('Loaded LaunchAgent configuration differs; use tgx concierge stop before starting again')
                return {**info, 'installed': True, **current}
            _private_logs(logroot)
            if old != desired:
                _atomic(plist, desired)
            result = _launchctl('bootstrap', domain, str(plist))
            if result.returncode:
                if old is None:
                    plist.unlink()
                elif old != desired:
                    _atomic(plist, old)
                raise _failure(result)
            return {**info, 'installed': True, **_probe(target, plist)}
    except (ServiceError, OSError) as exc:
        if action == 'status':
            return dict(info, state='unavailable', loaded=None, pid=None, error=str(exc))
        if isinstance(exc, ServiceError):
            raise
        raise ServiceError(f'Concierge {action}: {exc}') from exc
