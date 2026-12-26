"""The stylesheets of the dashboard in one answer. ``index.html`` names them one by one, and so they are edited; the page is given one link
in their place, since no script of the body runs before the last of them is there and each costs the browser a trip of its own."""
import hashlib
import re

JOINED = "/css/joined.css"
_LINKS = re.compile(r'(?:<link rel="stylesheet" href="/[^"?]+">\s*){2,}')
_HREF = re.compile(r'href="/([^"]+)"')
_ONLY_FIRST = re.compile(r"@(?:import|namespace)\b", re.I)  # counts only at the head of a file
_TOKENS = re.compile(r"""/\*.*?(?:\*/|(?P<comment>\Z))|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?"""
                     r"""|url\(\s*(?!["'\s])(?:\\.|[^)\\])*\)?|\\.|(?P<open>[({\[])|(?P<close>[)}\]])""", re.S | re.I)
_PAIRS = {"(": ")", "{": "}", "[": "]"}


def closed(text):
    """``text`` with what it leaves open closed, as the end of a file does: a mistake in one stylesheet stays in it."""
    ends, comment = [], ""
    for token in _TOKENS.finditer(text):
        if token["open"]:
            ends.append(_PAIRS[token["open"]])
        elif token["close"] and ends and ends[-1] == token["close"]:
            ends.pop()
        elif token["comment"] is not None:
            comment = "*/"
    # The empty block ends a rule that was only begun; by itself it is nothing.
    return f"{text}{comment}\n{''.join(reversed(ends))}{{}}\n"


class Stylesheets:
    def __init__(self, root):
        self.root, self._held = root, (None, None)

    def index(self):
        """The page with one link for its first run of stylesheets, or as it is where they cannot be joined."""
        page = (self.root / "index.html").read_text(encoding="utf-8")
        links = _LINKS.search(page)
        if links is None or self._joined(links[0]) is None:
            return page
        return f'{page[:links.start()]}<link rel="stylesheet" href="{JOINED}">\n{page[links.end():]}'

    def joined(self):
        """(the stylesheets, their ETag), or None."""
        links = _LINKS.search((self.root / "index.html").read_text(encoding="utf-8"))
        return links and self._joined(links[0])

    def _joined(self, links):
        files = []
        for name in _HREF.findall(links):
            try:
                stat = (self.root / name).stat()
            except OSError:
                continue  # as a link that leads nowhere
            files.append((name, stat.st_mtime_ns, stat.st_size))
        held, answer = self._held
        if held != files:
            texts = [(name, (self.root / name).read_text(encoding="utf-8", errors="replace")) for name, *_ in files]
            answer = None
            if not any(_ONLY_FIRST.search(text) for _, text in texts):
                body = "".join(f"/* /{name} */\n{closed(text)}" for name, text in texts).encode()
                answer = body, f'"{hashlib.sha256(body).hexdigest()[:32]}"'
            self._held = files, answer
        return answer
