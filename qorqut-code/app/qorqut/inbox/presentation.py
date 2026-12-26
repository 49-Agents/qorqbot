from markdown_it import MarkdownIt

from .focus import valid_desktop_url


def action_parts(text):
    """``[{type: text|link, text, url?}]`` from Markdown links; a link with an unsafe URL stays plain text."""
    parts, label, url = [], None, None

    def plain_text(value):
        if not value:
            return
        if parts and parts[-1]['type'] == 'text':
            parts[-1]['text'] += value
        else:
            parts.append({'type': 'text', 'text': value})

    for token in MarkdownIt('zero').enable('link').parseInline(text)[0].children:
        if token.type == 'link_open':
            label, url = [], token.attrGet('href')
        elif token.type == 'link_close':
            value = ''.join(label)
            if valid_desktop_url(url):
                parts.append({'type': 'link', 'text': value, 'url': url})
            else:
                plain_text(value)
            label = None
        else:
            value = '\n' if token.type in {'softbreak', 'hardbreak'} else token.content
            if label is None:
                plain_text(value)
            else:
                label.append(value)
    return parts
