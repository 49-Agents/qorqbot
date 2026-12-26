"""The owner's guides as text files of a package. There a link into the repository leads nowhere, so each link to the
backup guide is replaced by the place of that guide and the name of its part."""
from pathlib import Path
import re

DOCS = Path(__file__).resolve().parents[2] / 'docs'


def backup_guide():
    return (DOCS / 'BACKUP-AND-RESTORE.md').read_text(encoding='utf-8')


def package_guide(name, place):
    # A Markdown heading's anchor: lowercase, punctuation dropped, spaces to dashes.
    titles = {re.sub(r'[^a-z0-9 -]', '', title.lower()).replace(' ', '-'): title
              for title in re.findall(r'(?m)^#+ (.+)$', backup_guide())}

    def pointer(link):
        part = f', part "{titles[link[2]]}"' if link[2] else ''
        return f'{link[1]} ({place}{part})'

    text = (DOCS / 'distribution' / name).read_text(encoding='utf-8')
    return re.sub(r'\[([^\]]+)\]\(\.\./BACKUP-AND-RESTORE\.md(?:#([a-z0-9-]+))?\)', pointer, text)
