from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from textual.app import App
from tgx_tui import Bubble, MessageRow, Msg


class Conversation(App):
    CSS_PATH = Path(__file__).with_name('tgx_tui.tcss')

    def compose(self):
        yield MessageRow(Bubble(Msg(1, text='абв' * 55 + 'КОНЕЦ')))
        yield MessageRow(Bubble(Msg(2, text='длинная строка ' * 10 + 'ФИНИШ', out=True)))
        yield MessageRow(Bubble(Msg(3, text='ок')))


class BubbleWrap(IsolatedAsyncioTestCase):
    async def test_long_lines_survive_resize(self):
        app = Conversation()
        async with app.run_test(size=(100, 48)) as pilot:
            for width in (100, 46, 78):
                await pilot.resize_terminal(width, 48)
                await pilot.pause()
                for bubble in app.query(Bubble):
                    body = bubble._body
                    self.assertLessEqual(body.size.width, bubble.content_size.width)
                    lines = [body.render_line(y).text for y in range(body.size.height)]
                    self.assertIn(''.join(bubble.msg.text.split()), ''.join(''.join(lines).split()))
                self.assertLess(bubble.size.width, width // 2)
