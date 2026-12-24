"""Tasks that hold stored fields no definition names (older data) can still be written; undefined fields cannot be set."""
import json
import unittest

from test_single_source import Fixture

LEGACY = {'_migration_source': {'table': 'old_tasks', 'row': 7}, 'background': 'Earlier context', 'next_step': None}


class LegacyFieldTests(Fixture):
    def legacy_task(self):
        task = self.task(self.owner, 'Old work')
        with self.db.transaction() as uow:
            uow.connection.execute('UPDATE tasks SET fields_json=? WHERE id=?', (json.dumps(LEGACY), task['id']))
        return task

    def stored(self, task):
        return self.rows('SELECT fields_json FROM tasks WHERE id=?', task['id'])[0][0]

    def test_status_change_keeps_legacy_fields(self):
        task = self.legacy_task()
        before = self.stored(task)
        self.ok(self.update(self.owner, task, {'status': 'cancelled'}))
        self.assertEqual(self.stored(task), before)
        self.assertEqual(json.loads(self.stored(task)), LEGACY)

    def test_other_edits_keep_legacy_fields(self):
        task = self.legacy_task()
        self.ok(self.update(self.owner, task, {'title': 'Old work, renamed'}))
        self.assertEqual(json.loads(self.stored(task)), LEGACY)

    def test_setting_an_undefined_field_is_refused(self):
        task = self.legacy_task()
        self.refused(self.update(self.owner, task, {'fields': {**LEGACY, 'background': 'Changed'}}), 'Unknown custom task field: background')
        self.refused(self.update(self.owner, task, {'fields': {**LEGACY, 'invented': 'x'}}), 'Unknown custom task field: invented')
        self.assertEqual(json.loads(self.stored(task)), LEGACY)

    def test_undefined_field_on_a_normal_task_is_refused(self):
        task = self.task(self.owner, 'Normal work')
        self.refused(self.update(self.owner, task, {'fields': {'invented': 'x'}}), 'Unknown custom task field: invented')
        self.refused(self.invoke(self.owner, 'tasks_create', {'title': 'Other', 'fields': {'invented': 'x'}}),
                     'Unknown custom task field: invented')

    def test_normal_task_is_unaffected(self):
        task = self.task(self.owner, 'Normal work')
        self.ok(self.update(self.owner, task, {'status': 'cancelled'}))
        self.assertEqual(json.loads(self.stored(task)), {})

    def test_old_plan_attributes_and_workers_read_and_complete(self):
        """An old Task row holding plan, plan_template, queue_rank and Workers naming another agent reads and closes."""
        task = self.task(self.owner, 'Old delegated work')
        legacy_typed = {
            '$task': {
                'task_type': 'task',
                'plan': ['First step', {'text': 'Second step', 'notify': 'done'}],
                'plan_template': 'house-plans/old-template',
                'queue_rank': 12.5,
            }
        }
        with self.db.transaction() as uow:
            uow.connection.execute(
                'UPDATE tasks SET fields_json=?, worker_ids_json=? WHERE id=?',
                (json.dumps(legacy_typed), json.dumps([self.worker]), task['id']))
        read = self.ok(self.invoke(self.owner, 'tasks_get', {'task_id': task['id']}))['task']
        self.assertEqual(list(read['worker_ids']), [self.worker])
        self.assertEqual([worker['id'] for worker in read['workers']], [self.worker])
        for retired in ('plan', 'plan_template', 'queue_rank', 'plan_steps'):
            self.assertNotIn(retired, read)
        closed = self.ok(self.invoke(self.owner, 'tasks_complete', {'task_id': task['id']}))['task']
        self.assertEqual(closed['status'], 'done')
        self.assertEqual(list(closed['worker_ids']), [self.worker])
        for retired in ('plan', 'plan_template', 'queue_rank', 'plan_steps'):
            self.assertNotIn(retired, closed)
        # New Tasks do not write or expose the retired plan attributes.
        fresh = self.task(self.owner, 'New work')
        for retired in ('plan', 'plan_template', 'queue_rank', 'plan_steps'):
            self.assertNotIn(retired, fresh)
        self.assertEqual(json.loads(self.stored(fresh)), {})


if __name__ == '__main__':
    unittest.main()
