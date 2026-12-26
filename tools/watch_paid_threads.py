"""Read-only Threads reply watcher for a published offer; no token leaves Threadster."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

SOURCE = Path(__file__).resolve().parents[1] / 'bin' / 'tgx_threads_replies.py'
POST_ID = re.compile(r'[0-9]{15,20}\Z')
HANDLE = re.compile(r'[A-Za-z0-9_.]{1,30}\Z')


def parse_reply_batch(output, post_id, owner):
    items = []
    completed = False
    for line in output.splitlines():
        mid, item = json.loads(line)
        if mid != post_id or completed:
            raise ValueError('unexpected Threads response')
        if item is None:
            completed = True
            continue
        if 'error' in item:
            raise RuntimeError('Threads read failed: ' + str(item['error'])[:60])
        username = item['username']
        url = urlsplit(item['permalink'])
        if (not isinstance(item['id'], str) or not POST_ID.fullmatch(item['id'])
                or not isinstance(username, str) or not HANDLE.fullmatch(username)
                or username.casefold() == owner.casefold()
                or url.scheme != 'https' or url.netloc not in ('www.threads.com', 'threads.com')
                or not url.path.startswith('/@' + username + '/post/') or url.query or url.fragment):
            raise ValueError('invalid Threads reply')
        items.append((item['id'], username, item['permalink']))
    if not completed:
        raise ValueError('incomplete Threads response')
    return items


def scan(remote, owner, post_id):
    result = subprocess.run(
        ['/usr/bin/ssh', '-oBatchMode=yes', '-oConnectTimeout=7', remote,
         'docker', 'exec', '-i', 'threads-api', 'python', '-', owner, post_id],
        input=SOURCE.read_bytes(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=25,
    )
    return parse_reply_batch(result.stdout.decode(), post_id, owner)


def load(path, post_id):
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return set()
    if data['post'] != post_id or not isinstance(data['seen'], list):
        raise ValueError('watch cursor belongs to another post')
    return set(data['seen'])


def save(path, post_id, seen):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.new')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump({'post': post_id, 'seen': sorted(seen)}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def check(remote, owner, post_id, state):
    found = scan(remote, owner, post_id)
    seen = load(state, post_id)
    unseen = [(rid, user, url) for rid, user, url in found if rid not in seen]
    if unseen:
        seen.update(rid for rid, _, _ in unseen)
        save(state, post_id, seen)
        for rid, user, url in unseen:
            print(f'THREADS_REPLY {rid} @{user} {url}', flush=True)
    return len(found)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--post', required=True)
    p.add_argument('--owner', default='mal4i6ka')
    p.add_argument('--remote', default='srv904968')
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--interval', type=int, default=90)
    p.add_argument('--once', action='store_true')
    a = p.parse_args()
    if not POST_ID.fullmatch(a.post) or not HANDLE.fullmatch(a.owner) or a.interval < 30:
        p.error('invalid post, owner or interval')
    first = True
    while True:
        try:
            count = check(a.remote, a.owner, a.post, a.state)
            if first:
                print(f'READY paid Threads · {count} replies', flush=True)
                first = False
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
            print('THREADS_WATCH_ERROR ' + type(exc).__name__, flush=True)
            if a.once:
                raise SystemExit(1) from exc
        if a.once:
            return
        time.sleep(a.interval)


if __name__ == '__main__':
    main()
