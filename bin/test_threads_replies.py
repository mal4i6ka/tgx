from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from tgx_threads_replies import replies


class ThreadReplies(TestCase):
    def test_follow_expanded_comment_not_empty_flat_edge(self):
        def fetch(url):
            request = urlsplit(url)
            if request.path.endswith('/replies'):
                return {'data': []}
            fields = parse_qs(request.query)['fields'][0]
            self.assertIn('replies.', fields)
            page = {'id':'7','username':'owner'}
            if '.after(older)' in fields:
                page['replies'] = {'data':[{'id':'8','username':'reader','text':'Second page',
                                            'permalink':'https://www.threads.com/@reader/post/abc'}]}
            else:
                page['replies'] = {'data':[{'username':'owner'}],
                                   'paging':{'next':'opaque','cursors':{'after':'older'}}}
            return page
        self.assertEqual([x['text'] for x in replies('7','owner',fetch)], ['Second page'])

    def test_wrong_parent_or_account_cannot_generate_alert(self):
        root = {'id':'7','username':'owner'}
        self.assertEqual(list(replies('7','owner',lambda url:root)), [])
        for obj in [dict(root,username='other'),dict(root,replies={'data':[
                {'username':'reader','replied_to':{'id':'9'}}]})]:
            with self.assertRaises(ValueError):
                list(replies('7','owner',lambda url:obj))
