"""Standard library only: this file is also loaded alone by its path."""

from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

FORMATS = ("short_links", "text", "source")
LONG_ADDRESS = 100      # characters; a shorter address is never cut
SHOWN_PATH = 35         # a path shorter than this stays in the cut form
LIST_KEYWORDS = ("$canunsubscribe", "$ismailinglist")
_ADDRESS = re.compile(r"(?<![^\s<(\[])https?://[a-zA-Z0-9.-]+(?::\d+)?/[-a-zA-Z0-9_./?&~%+#=;:@,]+(?=$|[\s>)\]])",
                      re.IGNORECASE)
# The engine also labels HTML bodies as text, so HTML is recognised by tags that plain mail does not contain.
_HTML = re.compile(r"<\s*(?:!doctype\s+html|html|head|body|table|div)\b", re.IGNORECASE)
_SKIPPED = frozenset({"script", "style", "head", "title", "noscript", "template", "svg"})
_BLOCKS = frozenset("address article aside blockquote br center dd div dl dt footer form h1 h2 h3 h4 h5 h6 header hr li "
                    "main nav ol p pre section table tr ul".split())
# Invisible preview-line padding.
_INVISIBLE = re.compile(r"[\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u2028-\u202f\u2060-\u2064\ufeff]")
_SPACES = re.compile(r"[ \t\r\f\v\xa0]+")
_LINKED = re.compile(r"^(?:https?:|mailto:|tel:)", re.IGNORECASE)


def is_html(content):
    return isinstance(content, str) and bool(_HTML.search(content))


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.skipping, self.links = [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.skipping = 0       # </head> may be missing
        if tag in _SKIPPED:
            self.skipping += 1
        elif not self.skipping:
            attributes = dict(attrs)
            if tag in _BLOCKS:
                self.parts.append("\n")
            elif tag in ("td", "th"):
                self.parts.append(" ")
            if tag == "li":
                self.parts.append("- ")
            elif tag == "img":
                if alt := " ".join((attributes.get("alt") or "").split()):
                    self.parts.append(f"[image: {alt}]")
            elif tag == "a":
                href = (attributes.get("href") or "").strip()
                self.links.append((href if _LINKED.match(href) else "", len(self.parts)))

    def handle_startendtag(self, tag, attrs):
        if tag not in _SKIPPED:     # no end tag follows
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _SKIPPED:
            self.skipping = max(0, self.skipping - 1)
        elif not self.skipping:
            if tag == "a" and self.links:
                href, start = self.links.pop()
                shown = "".join(self.parts[start:]).strip()
                if href and href not in shown and shown.rstrip("/") != href.removeprefix("mailto:").rstrip("/"):
                    self.parts.append(f" <{href}>")
            if tag in _BLOCKS:
                self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def text_of(source):
    parser = _Text()
    parser.feed(source)
    parser.close()
    lines = [_SPACES.sub(" ", line).strip() for line in _INVISIBLE.sub("", "".join(parser.parts)).split("\n")]
    # One blank line at most between paragraphs.
    return "\n".join(line for line, before in zip(lines, ["", *lines]) if line or before).strip()


def short_links(message):
    """Cuts long addresses in the body of a complete list mail; the host is never changed."""
    body = message.get("body")
    content = body.get("content") if isinstance(body, dict) else None
    keywords = message.get("keywords")
    if not (isinstance(content, str) and message.get("bodyTruncated") is False and isinstance(keywords, dict)
            and any(map(keywords.get, LIST_KEYWORDS))):
        return message
    cut = 0

    def shorten(found):
        nonlocal cut
        address = found[0]
        if len(address) >= LONG_ADDRESS and not address.endswith((",", ".", ";", ":")):
            parts = urlsplit(address)
            path = parts.path if len(parts.path) < SHOWN_PATH else ""
            short = f"[cut link {cut + 1}: {parts.scheme} {parts.netloc}{path}]"
            if len(short) < len(address):
                cut += 1
                return short
        return address

    content = _ADDRESS.sub(shorten, content)
    if not cut:
        return message
    return {**message, "body": {**body, "content": content, "links_cut": cut, "read_links": "body_format=text"}}


def readable(result, body_format="text"):
    """Replaces every HTML body in result by its text, unless body_format is "source"."""
    if body_format == "source":
        return result
    if isinstance(result, list):
        return [readable(item) for item in result]
    if not isinstance(result, dict):
        return result
    body = result.get("body")
    if isinstance(body, dict) and is_html(source := body.get("content")):
        return {**{key: readable(value) for key, value in result.items() if key != "body"},
                "body": {**body, "contentType": "Text", "content": text_of(source), "markup_removed": True,
                         "source_characters": len(source), "read_source": "body_format=source"}}
    return {key: readable(value) for key, value in result.items()}
