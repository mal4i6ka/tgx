"""Render public OMP output. Only staged exports may become uploads to the owner."""
from html import escape, unescape
import json
import os
from pathlib import Path
import re
import secrets
import stat

from tgx_rich import rich_payload

_IMAGE = re.compile(r'''<img\b(?:[^>"']|"[^"]*"|'[^']*')*(?:>|\Z)|!\[([^\]\n]*)\]\(([^)\n]*)\)''', re.I)
_ATTR = re.compile(r'''\b(src|alt)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))''', re.I)
_MAX = 8 * 1024 * 1024


def _photo(src, remaining, exports):
    path = Path(src)
    if not path.is_absolute() or path.parent != exports or path.name.startswith('.'):
        return None
    try:
        directory = exports.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or not 0 < info.st_size <= remaining):
                return None
            data = stream.read(info.st_size)
    except OSError:
        return None
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png', data
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpeg', data
    return None


def markdown(text, uploads=None, exports=None):
    def image(match):
        if match[1] is not None:
            label, src = match[1], match[2]
        else:
            attrs = {key.lower(): unescape(a or b or c) for key, a, b, c in _ATTR.findall(match[0])}
            label, src = attrs.get('alt', ''), attrs.get('src', '')
        label = ' '.join(label.split()) or 'Изображение'
        if exports is not None and uploads is not None and len(uploads) < 4:
            photo = _photo(src, _MAX - sum(len(data) for _, data in uploads.values()), exports)
            if photo:
                key = 'figure' + str(len(uploads))
                uploads[key] = photo
                return f'\n\n![](tg://photo?id={key})\n\n'
        return label
    # Strip incomplete tags from streaming drafts too. Never fetch an external image.
    clean = _IMAGE.sub(image, text)
    clean = re.sub(r'<img\b[^>]*\Z|!\[[^\]\n]*\]\([^)\n]*\Z', '', clean, flags=re.I)
    return clean if uploads else clean.replace('![', '[')


class RichFields(dict):
    """Bytes travel only on the wire, not in the bridge's JSON receipt journal."""
    def __init__(self, part, fields, exports=None):
        self.uploads = {}
        rich = rich_payload(markdown=markdown(part, self.uploads, exports))
        if self.uploads:
            rich['media'] = [{'id': key, 'media': {'type': 'photo', 'media': 'attach://' + key}}
                             for key in self.uploads]
        super().__init__(fields, rich_message=rich)

    def multipart(self):
        boundary = secrets.token_hex(24)
        chunks = []
        for name, value in self.items():
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{text}\r\n'.encode())
        for name, (kind, data) in self.uploads.items():
            chunks.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}.{kind}"\r\nContent-Type: image/{kind}\r\n\r\n'.encode(), data, b'\r\n'])
        chunks.append(f'--{boundary}--\r\n'.encode())
        return b''.join(chunks), 'multipart/form-data; boundary=' + boundary


_INLINE = re.compile(r'`([^`]+)`|\*\*(.+?)\*\*|~~(.+?)~~|\[([^\]]+)\]\((https?://[^\s)]+)\)|(?<!\*)\*([^*]+)\*')


def _inline(text):
    def token(m):
        if m[4]:
            return f'<a href="{m[5]}">{m[4]}</a>'
        tag = {1: 'code', 2: 'b', 3: 's', 6: 'i'}[m.lastindex]
        return f'<{tag}>{m[m.lastindex]}</{tag}>'
    return _INLINE.sub(token, escape(text))


def fallback_html(text):
    lines = []
    code = False
    for line in text.splitlines():
        if line.startswith('```'):
            code = not code
        elif code:
            lines.append('<code>' + escape(line) + '</code>')
        elif re.fullmatch(r'\s*\|(?:\s*:?-+:?\s*\|)+\s*', line):
            continue
        elif line.startswith('|') and line.endswith('|'):
            cells = [_inline(c.strip()) for c in line[1:-1].split('|')]
            lines.append(' · '.join(cells))
        elif re.match(r'^#{1,6} ', line):
            lines.append('<b>' + _inline(line.split(' ', 1)[1]) + '</b>')
        elif line.startswith('> '):
            lines.append('<blockquote>' + _inline(line[2:]) + '</blockquote>')
        else:
            lines.append(_inline(re.sub(r'^[-*] ', '• ', line)))
    return '\n'.join(lines).strip()
