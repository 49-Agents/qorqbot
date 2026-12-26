import base64
from collections.abc import Mapping
import json
import time

from qorqut_operations.contracts import DomainError

from .common import is_namespace, locate, refuse
from .journal import episode_id, exact_identity, resolve_selection
from .provenance import BASE_KINDS, canonical

WORK_SECONDS = 1.75  # of the two seconds one request may take; the rest is for the answer
MAX_CANDIDATES = 20
SCOPE, VERSION = 'focused_episode', 2
MAX_OFFSET = 2**31 - 1
RELATED_KINDS = {'parent_task': 'task', 'task': 'task', 'tasks': 'task', 'signoff': 'signoff', 'signoffs': 'signoff',
                 'supersedes_id': 'signoff', 'superseded_by_id': 'signoff', 'action': 'action', 'action_logs': 'action',
                 'document': 'document', 'documents': 'document'}
# The positions a cursor holds beside its item, by phase.
PHASES = {'root': (), 'attachments': ('proof',), 'links': ('proof', 'gate')}
TRUNCATED = 'frontier_members_truncated'


def encode_cursor(payload):
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip('=')


def decode_cursor(cursor):
    """The JSON object inside a cursor; raises ValueError for anything else."""
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096:
        raise ValueError('cursor size')
    value = json.loads(base64.b64decode(cursor.encode('ascii') + b'=' * (-len(cursor) % 4), altchars=b'-_', validate=True))
    if not isinstance(value, dict):
        raise ValueError('cursor object')
    return value


def _is_count(value, limit=None):
    return type(value) is int and value >= 0 and (limit is None or value <= limit)


def _source_key(ref):
    """(canonical namespace, base kind, item id) of the item a captured member belongs to, or None."""
    namespace, locator = ref.get('namespace'), ref.get('locator')
    if (not isinstance(namespace, dict) or not isinstance(locator, dict)
            or (base := BASE_KINDS.get(ref.get('kind'))) is None or not is_namespace(namespace)):
        return None
    if base == 'transcript':
        lineage = [locator.get(part) for part in ('agent_id', 'provider', 'conversation_id')]
        if ref.get('provider') != 'operations' or not all(isinstance(part, str) and part for part in lineage):
            return None
        identity = canonical(lineage)
        if ref.get('episode_id') not in {episode_id(namespace, base, lineage), episode_id(namespace, base, identity)}:
            return None
    else:
        identity = locator.get(base + '_id') or ref.get('record_id')
    return (canonical(namespace), base, identity) if isinstance(identity, str) and identity else None


def _edge(relation, ref):
    """(source key of the related item, name of the relation), or None for a relation that names no item."""
    if not isinstance(relation, Mapping):
        return None
    name = relation.get('kind') or relation.get('type') or relation.get('resource_type')
    kind = RELATED_KINDS.get(name)
    identity = relation.get('record_id') or relation.get('id') or relation.get('resource_id')
    namespace = ref.get('namespace')
    if 'project_id' in relation:
        project = relation['project_id']
        namespace = {'kind': 'global' if project is None else 'project', 'project_id': project}
    if (kind is None or not isinstance(identity, str) or not identity or not isinstance(namespace, dict)
            or not is_namespace(namespace)):
        return None
    return (canonical(namespace), kind, identity), name


class _Row:
    def __init__(self, sequence, ref, material, relations, gaps, episode):
        self.sequence, self.episode, self.gaps = sequence, episode, json.loads(gaps)
        self.ref, self.material = json.loads(ref), json.loads(material)
        self.key, self.identity = _source_key(self.ref), exact_identity(self.ref)
        self.relations = json.loads(relations)
        # Without a key they are not looked at before the row is read: a relation of a wrong type raises in _edge.
        self.edges = [edge for relation in self.relations if (edge := _edge(relation, self.ref))] if self.key else []


def _graph(rows, root_id):
    """What lies one relation away from the episode.

    Returns the attached rows, for each attached episode the rows that prove its relation to the root, and the links as
    [key, target ref, whether it is captured, [(origin row, relation, endpoint row or None, gate rows)]]."""
    captured, proofs, attached, links = {}, {}, {}, {}
    for row in rows:
        if row.key is not None:
            captured.setdefault(row.key, []).append(row)
    root_keys = {row.key for row in rows if row.episode == root_id and row.key}
    for row in rows:
        if row.episode == root_id:
            episodes = [member.episode for target, _ in row.edges if target[1] != 'task'
                        for member in captured.get(target, ()) if member.episode != root_id]
        elif row.key and row.key[1] in ('signoff', 'action', 'document') and any(
                target in root_keys for target, _ in row.edges):
            episodes = [row.episode]
        else:
            continue
        for episode in dict.fromkeys(episodes):
            proofs.setdefault(episode, []).append(row)
    attachments = [row for row in rows if row.episode in proofs]
    for row in attachments:
        if row.key and (row.key not in attached or row.ref.get('kind') == row.key[1]):
            attached[row.key] = row
    selected = root_keys | set(attached)

    def link(key, name, origin, target, endpoint):
        if key in selected or key[1] == 'transcript':
            return
        if key not in links:
            namespace = json.loads(key[0])
            links[key] = [target.ref if target else {
                **locate(namespace, key[1], key[2], **{key[1] + '_id': key[2]}),
                'episode_id': episode_id(namespace, *key[1:])}, target is not None, {}]
        links[key][2].setdefault((origin.sequence, name, endpoint.identity if endpoint else ''), (
            origin, name, endpoint, proofs[endpoint.episode] if endpoint else ()))
    for row in rows:
        for key, name in row.edges:
            if row.episode == root_id or row.episode in proofs:
                link(key, name, row, next(iter(captured.get(key, ())), None), row if row.episode in proofs else None)
            elif key in selected:
                link(row.key, name, row, row, attached.get(key))
    return attachments, proofs, [[key, target, known, [found[place] for place in sorted(found)]]
                                 for key, (target, known, found) in sorted(links.items(), key=lambda item: item[0])]


class _Page:
    def __init__(self, journal, deadline, items, proofs):
        self.journal, self.deadline, self.items, self.proofs = journal, deadline, items, proofs
        self.phase, self.position, self.offset, self.proof, self.gate, self.gap_seen = 'root', 0, 0, 0, 0, False
        self.count, self.admitted, self.counted = 1, set(), set()
        self.records, self.relations, self.related, self.gaps = [], [], [], []

    def restore(self, value):
        if type(value.get('version')) is not int or type(value.get('gap_seen')) is not bool:
            raise ValueError('cursor version or state')
        phase = value.get('phase')
        extra = PHASES[phase]
        if set(value) != {'scope', 'version', 'snapshot', 'captured_at', 'episode', 'phase', 'position', 'offset',
                          'gap_seen', *extra}:
            raise ValueError('cursor fields')
        position, offset = value['position'], value['offset']
        proof, gate = value.get('proof', 0), value.get('gate', 0)
        items = self.items[phase]
        if not _is_count(position, len(items)) or not _is_count(offset, MAX_OFFSET) or not _is_count(proof) or not _is_count(gate):
            raise ValueError('cursor position')
        proofs, gates = self._choices(phase, position)
        if (proof >= max(1, len(proofs)) or gate >= max(1, len(gates[proof]) if gates else 1)
                or offset and (phase == 'links' or position == len(items))):
            raise ValueError('cursor bounds')
        self.phase, self.position, self.offset, self.gap_seen = phase, position, offset, value['gap_seen']
        self.proof, self.gate = proof, gate

    def _choices(self, phase, position):
        """(the proofs of the item at this position, for a link the gate rows of each proof)."""
        if phase == 'root' or position >= len(self.items[phase]):
            return (), ()
        item = self.items[phase][position]
        if phase == 'attachments':
            return self.proofs[item.episode], ()
        return item[3], [proof[3] for proof in item[3]]

    def late(self):
        return time.monotonic() >= self.deadline

    def _next(self, proofs=(), gates=()):
        """Go to the next gate of this proof, else to the next proof of this item, else to the next item."""
        self.gate += 1
        if self.gate >= len(gates):
            self.gate, self.proof = 0, self.proof + 1
            if self.proof >= len(proofs):
                self.position, self.offset, self.proof = self.position + 1, 0, 0

    def _gap(self, code, **detail):
        self.gaps.append({'code': code, **detail})
        self.gap_seen = True

    def _admit(self, row):
        self.count += 1
        if self.journal.admits(row.ref):
            self.admitted.add(row.identity)
            return True
        self._gap('related_source_forbidden')
        return False

    def run(self, remaining):
        """Fill the page; phase is None afterwards when the episode is finished."""
        order = [*PHASES, None]
        while self.phase:
            if self.position >= len(self.items[self.phase]):
                self.phase, self.position, self.offset = order[order.index(self.phase) + 1], 0, 0
                continue
            if self.count >= MAX_CANDIDATES or remaining <= 0 or self.late():
                break
            item = self.items[self.phase][self.position]
            if self.phase == 'links':
                if not self._link(*item):
                    break
                continue
            if self.phase == 'attachments':
                ready = self._prove(item)
                if ready is None:
                    break
                if not ready:
                    continue
            source_ref = {**item.ref, 'material_ref': item.material}
            try:
                content = self.journal.get_source(source_ref)
            except DomainError as error:
                self._gap(error.code, source='unavailable')
                self._count(item)
                self._next()
                continue
            self.admitted.add(item.identity)
            text = canonical(content)
            refuse(self.offset > len(text), 'validation_error', 'Episode cursor exceeds source size')
            fragment = text[self.offset:self.offset + remaining]
            self.records.append({'source_ref': source_ref, 'content_fragment': fragment, 'encoding': 'json',
                                 'offset': self.offset})
            if self.offset == 0:
                self.gaps.extend(item.gaps)
                self.gap_seen |= bool(item.gaps)
            self.relations.extend(relation for relation in item.relations if _edge(relation, item.ref) is None)
            self._count(item)
            remaining -= len(fragment)
            if self.offset + len(fragment) < len(text):
                self.offset += len(fragment)
                break
            self._next()
            if remaining <= 0:
                break
        if self.phase and self.position >= len(self.items[self.phase]):
            self.phase, self.position, self.offset = order[order.index(self.phase) + 1], 0, 0

    def _count(self, row):
        if row.sequence not in self.counted:
            self.counted.add(row.sequence)
            self.count += 1

    def _prove(self, item):
        """Whether the relation that attaches this row may be read now; None when the page has to end first."""
        proofs = self.proofs[item.episode]
        proof = proofs[self.proof]
        fresh = proof.identity not in self.admitted and proof.identity != item.identity
        if self.count + fresh + (item.sequence not in self.counted) > MAX_CANDIDATES or fresh and self.late():
            return None
        if fresh and not self._admit(proof):
            self._next(proofs)
            return False
        return None if self.late() else True

    def _link(self, key, target_ref, captured, proofs):
        """Name one related episode through an admitted relation; False when the page has to end first."""
        origin, relation, endpoint, gates = proofs[self.proof]
        needed = {}
        for row, choices in ((origin, ()), (endpoint, ()), (gates[self.gate] if gates else None, gates)):
            if row is not None and row.identity not in self.admitted:
                needed.setdefault(row.identity, (row, choices))
        if self.count + len(needed) + 1 > MAX_CANDIDATES:
            return False
        for row, choices in needed.values():
            if self.late():
                return False
            if not self._admit(row):
                self._next(proofs, choices)
                return True
        if self.late():
            return False
        self.count += 1
        if exact_identity(target_ref) != origin.identity and not self.journal.admits(target_ref):
            self._gap('related_source_forbidden')
        else:
            namespace = json.loads(key[0])
            self.related.append({'episode_ref': {'id': episode_id(namespace, *key[1:])}, 'kind': key[1],
                                 'record_id': key[2], 'namespace': namespace, 'relation': relation, 'captured': captured})
        self._next()
        return True


def episode_page(journal, episode_ref, frontier, cursor, max_chars):
    refuse(not isinstance(episode_ref, Mapping) or not isinstance(episode_ref.get('id'), str),
           'validation_error', 'Episode reference requires an ID')
    refuse(not isinstance(frontier, Mapping) or not isinstance(frontier.get('snapshot_id'), str),
           'validation_error', 'A captured frontier is required')
    refuse(type(max_chars) is not int or not 1 <= max_chars <= 160000, 'validation_error', 'Invalid episode page size')
    deadline = time.monotonic() + WORK_SECONDS
    snapshot, root_id = frontier['snapshot_id'], episode_ref['id']
    with journal.db() as db:
        found = db.execute('SELECT selection,captured_at,max_sequence,gaps FROM frontiers WHERE snapshot_id=?',
                           (snapshot,)).fetchone()
        refuse(found is None or found[1] != frontier.get('captured_at'),
               'evidence_unavailable', 'Captured frontier is unavailable')
        selection, captured_at, maximum, frozen_gaps = found
        place = {'scope': SCOPE, 'version': VERSION, 'snapshot': snapshot, 'captured_at': captured_at, 'episode': root_id}
        value, earlier = None, False
        if cursor is not None:
            try:
                value = decode_cursor(cursor)
                # The earlier form counted positions of a wider graph: it is accepted, but reading starts again.
                earlier = set(value) == {'snapshot', 'episode', 'sequence', 'offset'}
                if any(value.get(key) != place[key] for key in (('snapshot', 'episode') if earlier else place)):
                    raise ValueError('cursor binding')
            except ValueError as exc:
                raise DomainError('validation_error', 'Invalid episode cursor') from exc
        resolve_selection(journal.access, json.loads(selection))
        saved = db.execute('SELECT c.sequence,c.ref,c.material_ref,c.relations,c.gaps,c.episode_id FROM captures c '
                           'JOIN frontier_members m ON m.identity=c.identity WHERE m.snapshot_id=? AND c.sequence<=? '
                           'ORDER BY c.sequence LIMIT 1001', (snapshot, maximum)).fetchall()
    rows, frozen_gaps = [_Row(*row) for row in saved[:1000]], json.loads(frozen_gaps)
    root = [row for row in rows if row.episode == root_id]
    refuse(not root, 'evidence_unavailable', 'Episode is absent from this captured frontier')
    refuse(all(row.key is None for row in root),
           'evidence_unavailable', 'Episode has no usable captured source identity')
    attachments, proofs, links = _graph(rows, root_id)
    page = _Page(journal, deadline, {'root': root, 'attachments': attachments, 'links': links}, proofs)
    if value is not None:
        try:
            if not earlier:
                page.restore(value)
            elif not _is_count(value['sequence'], maximum + 1) or not _is_count(value['offset'], MAX_OFFSET):
                raise ValueError('cursor bounds')
        except (ValueError, TypeError, KeyError) as exc:
            raise DomainError('validation_error', 'Invalid episode cursor') from exc
    truncated = len(saved) > 1000 or any(
        isinstance(gap, dict) and gap.get('code') == TRUNCATED for gap in frozen_gaps)
    page.gap_seen |= truncated
    anchor = next((row for row in root if row.key and row.ref.get('kind') == row.key[1]), root[0])
    anchor_ref = anchor.ref
    if anchor.key and anchor.key[1] == 'transcript':
        agent, provider, conversation = json.loads(anchor.key[2])
        anchor_ref = {**locate(anchor.ref['namespace'], 'transcript', anchor.key[2], agent_id=agent, provider=provider,
                               conversation_id=conversation), 'episode_id': root_id}
    else:
        page.counted.add(anchor.sequence)
    page.admitted.add(exact_identity(anchor_ref))
    providers = {provider for row in rows if isinstance(provider := row.ref.get('provider'), str)}
    result = {'id': root_id, 'scope': None, 'records': page.records, 'source_refs': [], 'relations': [],
              'related_episodes': page.related, 'availability': 'forbidden', 'complete': False,
              'gaps': [{'code': 'forbidden'}], 'next_cursor': None, **({'cursor_reset': True} if earlier else {}),
              'frontier': {'snapshot_id': snapshot, 'captured_at': captured_at, 'gaps': frozen_gaps, 'providers': [
                  {'provider': provider, 'anchor': str(maximum)} for provider in sorted(providers)]}}
    if not journal.admits(anchor_ref):
        return result
    if not page.late():
        page.run(max_chars)
    if page.phase:
        result['next_cursor'] = encode_cursor({
            **place, 'phase': page.phase, 'position': page.position, 'offset': page.offset, 'gap_seen': page.gap_seen,
            **{key: getattr(page, key) for key in PHASES[page.phase]}})
    if truncated and not any(gap.get('code') == TRUNCATED for gap in page.gaps):
        page.gaps.append({'code': TRUNCATED})
    partial = page.gap_seen or page.phase is not None
    refs = [record['source_ref'] for record in page.records]
    return {**result, 'scope': (refs or [anchor.ref])[0].get('scope'), 'source_refs': refs, 'gaps': page.gaps,
            'relations': list({canonical(relation): relation for relation in page.relations}.values()),
            'availability': 'partial' if partial else 'available', 'complete': not partial}
