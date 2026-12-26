from html.parser import HTMLParser
import re

FORMATS = ("text", "source")
# A stray <p> or <a> in prose must not count as HTML.
_HTML = re.compile(r"<\s*(?:!doctype\s+html|html|head|body|table|div)\b", re.IGNORECASE)
_SKIPPED = frozenset("script style head title noscript template svg".split())
_BLOCKS = frozenset("address article aside blockquote br center dd div dl dt footer form h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section table tr ul".split())
# The padding mail senders put after the preview line.
_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u2028-\u202f\u2060-\u2064\ufeff]")
_SPACES = re.compile(r"[ \t\r\f\v\xa0]+")
_LINKED = re.compile(r"^(?:https?:|mailto:|tel:)", re.IGNORECASE)


def is_html(content) -> bool:
    return isinstance(content, str) and bool(_HTML.search(content))


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping, self.links = [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.skipping = 0  # the head's end tag may be left out
        if tag in _SKIPPED:
            self.skipping += 1
        if self.skipping:
            return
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
        if tag not in _SKIPPED:  # <title/> holds nothing and gets no end tag
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _SKIPPED:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping:
            return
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


def text_of(source: str) -> str:
    parser = _Text()
    parser.feed(source)
    parser.close()
    lines = _INVISIBLE.sub("", "".join(parser.parts)).split("\n")
    text = "\n".join(_SPACES.sub(" ", line).strip() for line in lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def readable(result, body_format="text"):
    if body_format == "source":
        return result
    if isinstance(result, list):
        return [readable(item) for item in result]
    if not isinstance(result, dict):
        return result
    body = result.get("body")
    if isinstance(body, dict) and is_html(body.get("content")):
        source = body["content"]
        return {**{key: readable(value) for key, value in result.items() if key != "body"},
                "body": {**body, "contentType": "Text", "content": text_of(source), "markup_removed": True,
                         "source_characters": len(source), "read_source": "body_format=source"}}
    return {key: readable(value) for key, value in result.items()}
