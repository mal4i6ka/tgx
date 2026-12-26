import io
from pathlib import Path
import tempfile
import traceback
import unittest
from unittest.mock import AsyncMock, patch

import tgx_agent_media as media


class Response(io.BytesIO):
    def __init__(self, data, *, status=200, length=None):
        super().__init__(data)
        self.status = status
        self.length = length

    def getheader(self, name):
        return self.length if name == 'Content-Length' else None


class AgentMedia(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / 'attachments'
        self.api = AsyncMock()
        self.api.call.return_value = {'file_path': 'documents/file_1.pdf'}
        self.token = 'test-token-never-disclose'
        self.msg = {'caption': 'Посмотри', 'document': {'file_id': 'doc', 'file_name': '../../report.PDF'}}
        connection = patch.object(media, 'HTTPSConnection')
        self.http = connection.start()
        self.addCleanup(connection.stop)
        self.http.return_value.getresponse.return_value = Response(b'first')

    async def receive(self, msg):
        return await media.receive(self.api, self.token, msg, self.folder)

    async def test_document_caption_private_no_traversal_or_overwrite(self):
        caption, (first,) = await self.receive(self.msg)
        self.http.return_value.getresponse.return_value = Response(b'second')
        _, (second,) = await self.receive(self.msg)
        self.assertEqual(caption, 'Посмотри')
        self.assertEqual(first.parent.resolve(), self.folder.resolve())
        self.assertEqual(first.suffix, '.pdf')
        self.assertEqual(first.stat().st_mode & 0o077, 0)
        self.assertEqual(first.read_bytes(), b'first')
        self.assertEqual(second.read_bytes(), b'second')

    async def test_photo_without_caption_uses_highest_resolution(self):
        self.api.call.return_value = {'file_path': 'photos/file_1.jpg'}
        msg = {'photo': [{'file_id': 'large', 'width': 400, 'height': 600},
                         {'file_id': 'thumb', 'width': 100, 'height': 100}]}
        text, (file,) = await self.receive(msg)
        self.api.call.assert_awaited_once_with('getFile', {'file_id': 'large'})
        self.assertEqual((text, file.suffix, file.read_bytes()), ('', '.jpg', b'first'))

    async def test_limit_checked_before_network_and_during_download(self):
        with patch.object(media, 'MAX_BYTES', 4):
            self.msg['document']['file_size'] = 5
            with self.assertRaisesRegex(media.MediaError, '12 МБ'):
                await self.receive(self.msg)
            self.api.call.assert_not_awaited()
            del self.msg['document']['file_size']
            self.api.call.return_value['file_size'] = 5
            with self.assertRaises(media.MediaError):
                await self.receive(self.msg)
            self.http.assert_not_called()
            del self.api.call.return_value['file_size']
            with self.assertRaises(media.MediaError):
                await self.receive(self.msg)
            self.assertFalse(list(self.folder.iterdir()))
            self.http.return_value.getresponse.return_value = Response(b'1234', length='4')
            _, (file,) = await self.receive(self.msg)
            self.assertEqual(file.read_bytes(), b'1234')

    async def test_bad_paths_redirect_and_truncation_leave_no_files(self):
        for path in ('/etc/passwd', '../file', 'docs/../file', 'x\\file', 'x/%2e%2e/y', 'file?foo'):
            self.api.call.return_value['file_path'] = path
            with self.subTest(path=path), self.assertRaises(media.MediaError):
                await self.receive(self.msg)
        self.http.assert_not_called()
        self.api.call.return_value['file_path'] = 'documents/file_2.pdf'
        for response in (Response(b'text', status=302), Response(b'abc', length='5')):
            self.http.return_value.getresponse.return_value = response
            with self.assertRaises(media.MediaError):
                await self.receive(self.msg)
            self.assertFalse(list(self.folder.iterdir()))

    async def test_errors_do_not_disclose_bot_token(self):
        for boundary in (self.http.return_value.request, self.api.call):
            boundary.side_effect = OSError('request failed /file/bot' + self.token + '/doc')
            try:
                await self.receive(self.msg)
            except media.MediaError:
                self.assertNotIn(self.token, traceback.format_exc())
            else:
                self.fail('An interrupted download must not reach the agent')
            self.assertFalse(list(self.folder.iterdir()))

    async def test_voice_only_forwards_transcript_and_removes_private_files(self):
        self.api.call.return_value = {'file_path': 'voice/file_1.oga'}
        msg = {'voice': {'file_id': 'voice'}, 'caption': 'Просьба:'}

        async def recognize(*args, stdin, **kwargs):
            self.assertEqual(stdin.read(), b'first')
            output = Path(args[args.index('--output-dir') + 1])
            (output / 'transcript.txt').write_text('Проверь расписание.\n', encoding='utf-8')
            return AsyncMock(returncode=0)

        with patch.object(media.shutil, 'which', return_value='/local/tool'), \
             patch.object(media.asyncio, 'create_subprocess_exec', side_effect=recognize):
            self.assertEqual(await self.receive(msg), ('Просьба:\n\nПроверь расписание.', []))
        self.assertFalse(list(self.folder.iterdir()))
        self.http.return_value.getresponse.return_value = Response(b'retry')
        with patch.object(media.shutil, 'which', return_value=None), self.assertRaisesRegex(media.MediaError, 'ffmpeg'):
            await self.receive(msg)
        self.assertFalse(list(self.folder.iterdir()))


class AlbumMedia(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / 'attachments'
        self.api = AsyncMock()
        self.token = 'album-token-never-disclose'
        connection = patch.object(media, 'HTTPSConnection')
        self.http = connection.start()
        self.addCleanup(connection.stop)

    def bytes_per_item(self, *blobs):
        self.http.return_value.getresponse.side_effect = [Response(b) for b in blobs]

    async def album(self, items):
        return await media.receive_album(self.api, self.token, items, self.folder)

    async def test_mixed_types_sorted_with_caption_from_any_item(self):
        items = [
            {'message_id': 5, 'photo': [{'file_id': 'ph', 'width': 4, 'height': 6}]},
            {'message_id': 6, 'caption': 'смотри', 'video': {'file_id': 'vd'}},
            {'message_id': 7, 'document': {'file_id': 'dc', 'file_name': 'spec.PDF'}},
        ]
        self.api.call.side_effect = [
            {'file_path': 'photos/a.jpg'}, {'file_path': 'videos/b.mp4'}, {'file_path': 'docs/c.pdf'}]
        self.bytes_per_item(b'one', b'two', b'three')
        caption, files = await self.album(items)
        self.assertEqual(caption, 'смотри')
        self.assertEqual([f.suffix for f in files], ['.jpg', '.mp4', '.pdf'])
        self.assertEqual([f.read_bytes() for f in files], [b'one', b'two', b'three'])
        self.assertTrue(all(f.stat().st_mode & 0o077 == 0 for f in files))

    async def test_any_item_failure_removes_all_downloaded_files(self):
        items = [{'message_id': 1, 'photo': [{'file_id': 'a', 'width': 1, 'height': 1}]},
                 {'message_id': 2, 'photo': [{'file_id': 'b', 'width': 1, 'height': 1}]}]
        self.api.call.side_effect = [{'file_path': 'photos/a.jpg'}, OSError('boom')]
        self.bytes_per_item(b'first', b'second')
        with self.assertRaises(media.MediaError):
            await self.album(items)
        self.assertFalse(list(self.folder.iterdir()))

    async def test_aggregate_limit_rejected_before_network(self):
        with patch.object(media, 'ALBUM_MAX_TOTAL', 10):
            items = [{'message_id': 1, 'photo': [{'file_id': 'a', 'width': 1, 'height': 1, 'file_size': 6}]},
                     {'message_id': 2, 'photo': [{'file_id': 'b', 'width': 1, 'height': 1, 'file_size': 6}]}]
            with self.assertRaisesRegex(media.MediaError, '60 МБ'):
                await self.album(items)
            self.api.call.assert_not_awaited()
            self.assertFalse(self.folder.exists())

    async def test_per_item_limit(self):
        with patch.object(media, 'MAX_BYTES', 4):
            items = [{'message_id': 1, 'document': {'file_id': 'a', 'file_size': 5}}]
            with self.assertRaisesRegex(media.MediaError, '12 МБ'):
                await self.album(items)
            self.api.call.assert_not_awaited()

    async def test_more_than_ten_items_rejected(self):
        items = [{'message_id': i, 'photo': [{'file_id': str(i), 'width': 1, 'height': 1}]} for i in range(11)]
        with self.assertRaisesRegex(media.MediaError, '10'):
            await self.album(items)
        self.api.call.assert_not_awaited()

    async def test_album_without_media_or_only_voice_is_rejected(self):
        items = [{'message_id': 1, 'text': 'привет'}, {'message_id': 2, 'voice': {'file_id': 'v'}}]
        with self.assertRaises(media.MediaError):
            await self.album(items)
        self.api.call.assert_not_awaited()
