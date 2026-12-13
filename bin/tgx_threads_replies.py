"""Read direct responses to the account's own comments on Threads.

The private watcher runs this file via stdin on the Threadster host. The
credential never leaves that host. Keep dependencies limited to stdlib.
"""
import json
import sqlite3
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


GRAPH = 'https://graph.threads.net/v1.0/'
# /{id}/replies can silently return [] for replies to comments. Request the
# relationship on the media object itself, including on subsequent pages.
FIELDS = 'id,username,permalink,replies.limit(100){id,username,text,permalink,replied_to}'


def replies(mid, owner, fetch):
    endpoint = GRAPH + mid
    url = endpoint + '?' + urlencode({'fields': FIELDS})
    visited = set()
    while url:
        if url in visited:
            raise ValueError('invalid pagination')
        visited.add(url)
        root = fetch(url)
        if root['id'] != mid or root['username'] != owner:
            raise ValueError('wrong account or comment')
        # Threads omits the relationship entirely on a childless comment.
        page = root.get('replies', {'data': []})
        for item in page['data']:
            if item['username'] == owner:
                continue
            parent = (item.get('replied_to') or {}).get('id')
            if parent is not None and parent != mid:
                raise ValueError('reply to a different comment')
            link = urlsplit(item['permalink'])
            if link.scheme != 'https' or link.hostname not in ('www.threads.com','threads.com','www.threads.net','threads.net'):
                raise ValueError('unexpected permalink')
            yield {'id': item['id'], 'username': item['username'], 'text': item.get('text') or '', 'permalink': item['permalink']}
        paging = page.get('paging', {})
        if not paging.get('next'):
            return
        # Keep expanding the same relationship. Never forward the bearer token
        # to a URL from a response, or fall back to the empty /replies edge.
        cursor = paging['cursors']['after']
        fields = FIELDS.replace('limit(100)', f'limit(100).after({cursor})')
        url = endpoint + '?' + urlencode({'fields': fields})


def main(owner, mids):
    db = sqlite3.connect('file:/data/state.db?mode=ro', uri=True)
    token = db.execute("SELECT value FROM tokens WHERE name='access_token'").fetchone()[0]
    db.close()

    def fetch(url):
        with urlopen(Request(url, headers={'Authorization': 'Bearer ' + token}), timeout=6) as response:
            return json.load(response)

    for mid in mids:
        try:
            for item in replies(mid, owner, fetch):
                print(json.dumps([mid, item]))
            print(json.dumps([mid, None]))
        except HTTPError as exc:
            print(json.dumps([mid, {'error': 'HTTP ' + str(exc.code)}]))
            if exc.code == 429:
                break
        except (URLError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(json.dumps([mid, {'error': type(exc).__name__}]))


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2:])
