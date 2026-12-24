"""The classes of observations: the six every store starts with, the Learning Applier's tools to list and add them, and the
class and the Trace events that every observation carries."""
from datetime import datetime, timedelta, timezone
import json
import unittest

from qorqut_operations.contracts import new_id, plain

from qorqut.composition.policy import EXPERIENCE_FILING, EXPERIENCE_READS, EXPERIENCE_WORK, resolve_operation_policy
from qorqut.experience.operations import DESCRIPTIONS, slug_of
from qorqut.experience.schema import KIND_CLASSES, SEED_CLASSES

from test_experience import EVENT, ExperienceCase

# A Sunday after the day the classes were seeded (4 December 2026), so that a class added now comes after them.
LATER = datetime(2026, 12, 6, 3, 0, 30, tzinfo=timezone.utc)

OTHER = 'fedcba9876543210fedcba9876543210'
SIX = ['owner_complaint', 'agent_failure', 'tool_problem', 'inconsistent_recording', 'instruction_not_followed', 'wasted_effort']


class ClassCase(ExperienceCase):
    def setUp(self):
        super().setUp()
        self.now = LATER

    def point(self, text='The agent filed the same rule in two places.', **more):
        return {'kind': 'agent_failure', 'class': 'inconsistent_recording', 'subject': 'all agents', 'text': text, **more}

    def file_point(self, text, ctx=None, **more):
        """Seed a historical agent filing, which the retired tool can no longer create."""
        args = self.point(text, **more)
        class_id = next((row['id'] for row in self.classes() if row['slug'] == args.get('class')), None)
        with self.runtime.database.transaction() as uow:
            clusters = uow.repository('experience_clusters')
            if clusters.get('filed-by-agents') is None:
                clusters.insert({'id': 'filed-by-agents', 'label': 'Filed by agents', 'description': '',
                                 'created_by': self.worker, 'created_at': self.now.isoformat()})
            uow.repository('experience_observations').insert({
                'id': new_id(), 'cluster_id': 'filed-by-agents', 'kind': args['kind'], 'subject': args['subject'],
                'text': text, 'class_id': class_id, 'created_by': (ctx or self.runtime.worker).principal_id,
                'created_at': self.now.isoformat()})

    def classes(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM experience_classes ORDER BY created_at, slug')]

    def observations(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute('SELECT * FROM experience_observations ORDER BY created_at, text')]

    def refusal(self, operation, args, *, ctx=None, says=''):
        """The message of a refusal with any code and the schema's own words, if it has any: a schema violation and a refused
        rule are both an error."""
        result = self.call(operation, args, ctx=ctx)
        self.assertEqual(result.status, 'error', plain(result.data))
        shown = result.error['message'] + ' ' + ' '.join(f'{path} {text}' for path, text in dict(result.error.get('field_errors') or {}).items())
        self.assertIn(says, shown)
        return shown


class SeedTests(ClassCase):
    def test_a_new_store_has_the_six_classes_of_the_trace_contract_and_nothing_else(self):
        rows = self.classes()
        self.assertEqual([row['slug'] for row in rows], SIX)
        self.assertEqual([row['label'] for row in rows], ['Owner complaint', 'Agent failure', 'Tool problem', 'Inconsistent recording',
                                                          'Instruction not followed', 'Wasted effort'])
        for row in rows:
            self.assertEqual((row['id'], row['created_by'], slug_of(row['label'])), (row['slug'], 'system', row['slug']))
            self.assertGreaterEqual(len(row['definition']), 20)
            self.assertTrue(row['definition'].endswith('.'), row['definition'])
        self.assertEqual([slug for slug, _, _ in SEED_CLASSES], SIX)
        self.assertEqual(rows[3]['definition'], 'The same kind of information was written in different places or in different ways '
                                                 'across clients, projects or agents, or the same information was stored twice.')
        self.assertEqual(KIND_CLASSES, {'owner_complaint': 'owner_complaint', 'agent_failure': 'agent_failure',
                                        'tool_problem': 'tool_problem'})

    def test_the_slug_is_the_label_in_lowercase_with_underscores(self):
        for label, slug in (('Owner not asked first', 'owner_not_asked_first'), ('  Wasted   EFFORT! ', 'wasted_effort'),
                            ('Tool-problem (again)', 'tool_problem_again'), ('already_snake', 'already_snake'), ('???', '')):
            self.assertEqual(slug_of(label), slug, label)


class ListTests(ClassCase):
    def test_the_list_gives_every_class_with_its_counts_for_all_time_and_for_the_last_7_and_30_days(self):
        self.now = LATER - timedelta(days=40)
        self.file_point('Forty days ago, work was thrown away.', **{'class': 'wasted_effort'})
        self.now = LATER - timedelta(days=20)
        self.file_point('Twenty days ago a tool failed.', ctx=self.runtime.coordinator, **{'class': 'tool_problem'})
        self.now = LATER - timedelta(days=3)
        self.file_point('Three days ago a tool failed again.', **{'class': 'tool_problem'})
        self.now = LATER
        self.file_point('Today the owner complained.', **{'class': 'owner_complaint', 'kind': 'tool_pattern'})
        # An observation filed before classes existed, whose kind gave it none.
        with self.runtime.database.transaction() as uow:
            uow.repository('experience_observations').insert({
                'id': 'old', 'cluster_id': 'filed-by-agents', 'kind': 'other', 'subject': 'all agents', 'text': 'An old point.',
                'created_by': self.worker, 'created_at': '2026-11-01T00:00:00.000000Z'})
        listed = self.ok('experience_classes_list')
        counts = {item['slug']: (item['observations'], item['observations_last_7_days'], item['observations_last_30_days'])
                  for item in listed['classes']}
        self.assertEqual(counts, {'tool_problem': (2, 1, 2), 'wasted_effort': (1, 0, 0), 'owner_complaint': (1, 1, 1),
                                  'agent_failure': (0, 0, 0), 'inconsistent_recording': (0, 0, 0),
                                  'instruction_not_followed': (0, 0, 0)})
        # Most observations first; ties keep the order the classes were made in.
        self.assertEqual([item['slug'] for item in listed['classes']],
                         ['tool_problem', 'owner_complaint', 'wasted_effort', 'agent_failure', 'inconsistent_recording',
                          'instruction_not_followed'])
        self.assertEqual((listed['classes_total'], listed['observations_total'], listed['observations_without_class']), (6, 5, 1))
        first = listed['classes'][0]
        self.assertEqual((first['label'], first['created_by'], first['rank'], first['definition']),
                         ('Tool problem', 'system', 1, self.classes()[2]['definition']))
        self.assertNotIn('next_cursor', listed)

    def test_the_list_pages_with_a_cursor(self):
        first = self.ok('experience_classes_list', {'limit': 4})
        self.assertEqual(([item['slug'] for item in first['classes']], first['next_cursor']), (SIX[:4], '4'))
        last = self.ok('experience_classes_list', {'limit': 4, 'cursor': first['next_cursor']})
        self.assertEqual(([item['slug'] for item in last['classes']], [item['rank'] for item in last['classes']], 'next_cursor' in last),
                         (SIX[4:], [5, 6], False))


class AddTests(ClassCase):
    def test_a_new_class_gets_its_slug_from_the_label_is_returned_and_can_be_filed_under(self):
        added = self.ok('experience_class_add', {
            'label': '  Owner   not asked first ', 'definition': 'An agent went ahead on something that needed the owner\'s answer.'})
        name = self.classes()[-1]
        self.assertEqual(added, {'class': {
            'id': name['id'], 'slug': 'owner_not_asked_first', 'label': 'Owner not asked first',
            'definition': 'An agent went ahead on something that needed the owner\'s answer.', 'created_by': 'Overseer',
            'created_at': name['created_at'], 'observations': 0, 'observations_last_7_days': 0, 'observations_last_30_days': 0}})
        self.assertEqual((len(self.classes()), self.classes()[-1]['created_by']), (7, self.applier.principal_id))
        self.file_point('The agent sent the mail before asking.', **{'class': 'owner_not_asked_first'})
        self.assertEqual(self.observations()[0]['class_id'], name['id'])
        listed = {item['slug']: item['observations'] for item in self.ok('experience_classes_list')['classes']}
        self.assertEqual((listed['owner_not_asked_first'], len(listed)), (1, 7))

    def test_a_duplicate_slug_or_a_label_that_differs_only_in_case_and_spacing_is_refused(self):
        definition = 'A definition of the new class in a sentence.'
        for label, says in (('Wasted effort', 'exists already'), ('wasted   EFFORT', 'exists already'),
                            (' TOOL problem ', 'exists already'), ('Wasted-effort', 'the slug this label gives'),
                            ('wasted_effort', 'the slug this label gives')):
            message = self.refused('experience_class_add', {'label': label, 'definition': definition}, says=says)['message']
            self.assertIn('slug wasted_effort' if 'asted' in label else 'slug tool_problem', message, label)
        self.refused('experience_class_add', {'label': '???', 'definition': definition}, says='at least one letter or digit')
        self.assertEqual([row['slug'] for row in self.classes()], SIX)
        # A label that differs in more than case and spacing is a new class, and then it is a duplicate of itself.
        self.ok('experience_class_add', {'label': 'Wasted effort again', 'definition': definition})
        self.refused('experience_class_add', {'label': 'WASTED EFFORT  AGAIN', 'definition': definition}, says='exists already')
        self.assertEqual(len(self.classes()), 7)

    def test_a_class_names_a_label_and_a_definition_of_some_length(self):
        for args in ({'label': 'Ok label'}, {'definition': 'A definition of the new class.'}, {'label': 'ab', 'definition': 'A fine definition.'},
                     {'label': 'A label', 'definition': 'short'}, {'label': 'A label', 'definition': 'x' * 1001},
                     {'label': 'A label', 'definition': 'A definition.', 'slug': 'mine'}):
            self.refusal('experience_class_add', args)
        self.assertEqual(len(self.classes()), 6)


class AccessTests(ClassCase):
    def test_only_the_learning_applier_lists_and_adds_classes(self):
        for operation, args in (('experience_classes_list', {}),
                                ('experience_class_add', {'label': 'A label', 'definition': 'A definition of it.'})):
            self.assertIn(operation, EXPERIENCE_WORK)
            self.assertNotIn(operation, EXPERIENCE_READS | EXPERIENCE_FILING)
            for role, expected in (('learning-applier', 'allow'), ('ordubashy', 'deny'), ('global-worker', 'deny'), (None, 'deny')):
                self.assertEqual(self.decision(operation, role), expected, (operation, role))
            # Nobody gives it to another role, and a deny is respected.
            self.assertEqual(self.decision(operation, 'ordubashy', overrides={operation: 'allow'}), 'deny')
            self.assertEqual(self.decision(operation, 'learning-applier', defaults={operation: 'deny'}), 'deny')
            for ctx in (self.runtime.coordinator, self.runtime.worker):
                self.refused(operation, args, ctx=ctx, code='forbidden', says='belongs to the Learning Applier')
            self.refused(operation, args, ctx=self.runtime.owner, code='forbidden')
        self.assertEqual(len(self.classes()), 6)

    def decision(self, name, role, *, defaults=None, overrides=None):
        return resolve_operation_policy(name, defaults or {}, overrides or {}, self.runtime.registry, role_id=role,
                                        scope='global').mode


class SubmitTests(ClassCase):
    def test_an_extraction_observation_names_its_class_and_its_events_and_keeps_its_kind(self):
        run = self.start('extraction')
        filed = self.file(run, self.observation(new_cluster={'label': 'Work reported done that is not done'},
                                                **{'class': 'instruction_not_followed', 'events': [EVENT, OTHER]}),
                          self.observation('A tool failed twice.', kind='tool_problem', **{'class': 'tool_problem'},
                                           new_cluster={'label': 'A tool fails'}))
        self.assertEqual([item['class'] for item in filed['observations']], ['instruction_not_followed', 'tool_problem'])
        stored = {row['text']: row for row in self.observations()}
        first, second = stored[self.observation()['text']], stored['A tool failed twice.']
        self.assertEqual((first['kind'], first['class_id'], json.loads(first['events_json'])),
                         ('agent_failure', 'instruction_not_followed', [EVENT, OTHER]))
        self.assertEqual((second['kind'], second['class_id'], json.loads(second['events_json'])), ('tool_problem', 'tool_problem', [EVENT]))

    def test_the_class_and_at_least_one_event_are_required_and_an_event_id_is_32_hex_characters(self):
        run = self.start('extraction')
        base = self.observation(new_cluster={'label': 'A problem'})
        for name in ('class', 'events'):
            args = {key: value for key, value in base.items() if key != name}
            self.refusal('experience_observations_submit', {'run_id': run, 'observations': [args]}, says=name)
        for events in ([], ['abc'], [EVENT.upper()], [EVENT, EVENT], [EVENT + '0'], [123], 'not a list'):
            self.refusal('experience_observations_submit', {'run_id': run, 'observations': [{**base, 'events': events}]}, says='events')
        self.refusal('experience_observations_submit', {'run_id': run, 'observations': [{**base, 'class': ''}]}, says='class')
        self.assertEqual(self.observations(), [])

    def test_an_unknown_class_files_nothing_and_the_refusal_lists_the_slugs_and_names_the_tool_that_adds_one(self):
        run = self.start('extraction')
        good = self.observation(new_cluster={'label': 'A problem'})
        bad = self.observation('Another problem.', new_cluster={'label': 'Another'}, **{'class': 'no_such_class'})
        error = self.refused('experience_observations_submit', {'run_id': run, 'observations': [good, bad]},
                             says='Observation 2: no class has the slug "no_such_class"')
        for slug in SIX:
            self.assertIn(slug, error['message'])
        self.assertIn('experience_class_add', error['message'])
        self.assertEqual((self.observations(), self.count_clusters()), ([], 0))
        # After the class is added, the same call files.
        self.ok('experience_class_add', {'label': 'No such class', 'definition': 'A class that was not there at first.'})
        self.assertEqual(self.file(run, good, bad)['filed'], 2)

    def count_clusters(self):
        with self.runtime.database.read() as uow:
            return uow.connection.execute('SELECT count(*) FROM experience_clusters').fetchone()[0]


class ReadTests(ClassCase):
    def test_a_cluster_and_a_proposal_show_each_observation_s_class_and_events_and_an_old_one_shows_none(self):
        run = self.start('extraction')
        filed = self.file(run, self.observation(new_cluster={'label': 'Work reported done that is not done'},
                                                **{'class': 'wasted_effort', 'events': [EVENT, OTHER]}))
        cluster = filed['observations'][0]['cluster']['id']
        with self.runtime.database.transaction() as uow:
            uow.repository('experience_observations').insert({
                'id': 'old', 'cluster_id': cluster, 'kind': 'other', 'subject': 'Ordubashy', 'text': 'An old observation.',
                'created_by': self.worker, 'created_at': '2026-11-01T00:00:00.000000Z'})
        shown = {item['id']: item for item in self.ok('experience_cluster_get', {'cluster_id': cluster},
                                                       ctx=self.runtime.coordinator)['observations']}
        new = shown[filed['observations'][0]['id']]
        self.assertEqual((new['kind'], new['class'], new['events']), ('agent_failure', 'wasted_effort', [EVENT, OTHER]))
        self.assertEqual((shown['old']['kind'], shown['old']['class'], shown['old']['events']), ('other', None, []))
        # The owner reads the same view.
        self.assertEqual(self.ok('experience_cluster_get', {'cluster_id': cluster}, ctx=self.runtime.owner)['observations'], list(
            shown.values()))
        # And so does a delta proposal that names the observations.
        self.ok('experience_run_finish', {'run_id': run, 'summary': 'Read one day.'})
        self.now += timedelta(hours=3)
        review = self.start('review')
        made = self.ok('agentic_delta_proposal_submit', {
            'run_id': review, 'title': 'Check the record first', 'problem': 'Work was reported done and was not.',
            'change': 'In the brief, require reading the record before reporting.', 'target_kind': 'core',
            'observation_ids': [filed['observations'][0]['id'], 'old']})['proposal']
        by_id = {item['id']: item for item in made['observations']}
        self.assertEqual((by_id[filed['observations'][0]['id']]['class'], by_id[filed['observations'][0]['id']]['events'],
                          by_id['old']['class'], by_id['old']['events']), ('wasted_effort', [EVENT, OTHER], None, []))


class DescriptionTests(ClassCase):
    def test_the_tool_texts_say_what_a_class_is_and_when_to_add_one(self):
        for name in ('experience_classes_list', 'experience_class_add', 'experience_observations_submit'):
            text = DESCRIPTIONS[name]
            self.assertIn('a class says what kind of problem an observation is', text.lower(), name)
            self.assertIn('not a cluster', text, name)
            self.assertEqual(self.runtime.registry.get(name).description, text)
        self.assertIn('Retired', DESCRIPTIONS['experience_observation_file'])
        self.assertIn('flare_raise', DESCRIPTIONS['experience_observation_file'])
        self.assertIn('Add a class only when none of the existing ones fits', DESCRIPTIONS['experience_class_add'])
        self.assertIn('experience_class_add', DESCRIPTIONS['experience_observations_submit'])
        self.assertIn('Learning Applier only', DESCRIPTIONS['experience_classes_list'])
        self.assertIn('Learning Applier only', DESCRIPTIONS['experience_class_add'])
        schema = self.runtime.registry.get('experience_observations_submit').input_schema
        item = schema['properties']['observations']['items']
        self.assertEqual(sorted(set(item['required']) - {'text', 'kind', 'subject', 'evidence'}), ['class', 'events'])



if __name__ == '__main__':
    unittest.main()
