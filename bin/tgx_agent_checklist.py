"""Native plans sent by the consenting Premium owner to their own assistant bot."""
from telethon import functions, types, errors

from tgx_concierge_worker import connection


def _text(value):
    return types.TextWithEntities(text=value, entities=[])


def _labels(tasks):
    labels = []
    for _, label in tasks:
        # Telegram measures entity offsets in UTF-16 code units.
        raw = label.encode('utf-16-le')
        labels.append(label if len(raw) <= 200 else raw[:198].decode('utf-16-le', 'ignore') + '…')
    return labels


class NativePlan:
    def __init__(self, make_client, owner, bot_id, username):
        self.make_client = make_client
        self.owner = owner
        self.bot_id = bot_id
        self.username = username
        self.mid = None
        self.labels = []
        self.done = set()
        self.pinned = False

    async def update(self, tasks, finished):
        if not tasks or len(tasks) > 30:
            return False
        labels = _labels(tasks)
        done = {i for i, (status, _) in enumerate(tasks, 1) if status == 'completed'}
        if self.mid and labels == self.labels and done == self.done and not (finished and self.pinned):
            return True
        async with connection(self.make_client, self.owner) as client:
            if not self.mid and not (await client.get_me()).premium:
                return False
            peer = await client.get_input_entity(self.username)
            if getattr(peer, 'user_id', None) != self.bot_id:
                raise PermissionError('Assistant identity changed')
            if labels != self.labels:
                todo = types.TodoList(title=_text('TGX · План работы'),
                    list=[types.TodoItem(id=i, title=_text(label)) for i, label in enumerate(labels, 1)],
                    others_can_append=False, others_can_complete=False)
                media = types.InputMediaTodo(todo=todo)
                if self.mid is None:
                    sent = await client.send_file(peer, media, silent=True)
                    self.mid = sent.id
                else:
                    await client.edit_message(peer, self.mid, file=media)
                    current = await client.get_messages(peer, ids=self.mid)
                    self.done = {item.id for item in current.media.completions or []}
                self.labels = labels
            if not finished and not self.pinned and len(done) < len(tasks):
                await client(functions.messages.UpdatePinnedMessageRequest(
                    peer=peer, id=self.mid, silent=True, pm_oneside=True))
                self.pinned = True
            if self.done != done:
                await client(functions.messages.ToggleTodoCompletedRequest(peer=peer, msg_id=self.mid,
                    completed=sorted(done-self.done), incompleted=sorted(self.done-done)))
                self.done = done
            if self.pinned and (finished or len(done) == len(tasks)):
                await self._unpin(client, peer)
        return True

    async def _unpin(self, client, peer):
        await client(functions.messages.UpdatePinnedMessageRequest(
            peer=peer, id=self.mid, silent=True, pm_oneside=True, unpin=True))
        self.pinned = False

    async def close(self):
        if self.pinned:
            async with connection(self.make_client, self.owner) as client:
                peer = await client.get_input_entity(self.username)
                if getattr(peer, 'user_id', None) == self.bot_id:
                    await self._unpin(client, peer)


TRANSPORT_ERRORS = (errors.RPCError, OSError, ValueError, RuntimeError)
