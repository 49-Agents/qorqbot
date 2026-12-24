"""The owner's guides as text files of a package. There a link into the repository leads nowhere, so each link to the
backup guide is replaced by the place of that guide and the name of its part."""
from pathlib import Path
import re

DOCS = Path(__file__).resolve().parents[2] / 'docs'
BACKUP = 'BACKUP-AND-RESTORE'
LINK = re.compile(r'\[([^\]]+)\]\(\.\./' + BACKUP + r'\.md(?:#([a-z0-9-]+))?\)')


def backup_guide():
    return (DOCS / (BACKUP + '.md')).read_text(encoding='utf-8')


def package_guide(name, place):
    """``docs/distribution/NAME`` for a package that holds the backup guide at ``place``."""
    parts = {re.sub(r'[^a-z0-9 -]', '', title.lower()).replace(' ', '-'): title
             for title in re.findall(r'^#+ (.+)$', backup_guide(), re.MULTILINE)}

    def told(link):
        text, anchor = link.groups()
        return f'{text} ({place}' + (f', part "{parts[anchor]}")' if anchor else ')')
    return LINK.sub(told, (DOCS / 'distribution' / name).read_text(encoding='utf-8'))
