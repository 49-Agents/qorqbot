"""What a snooze wake says beside the title, and what a write that snoozes past the due date answers."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from task_harness import Harness

HANDOVER = 'Handoff: '


def ahead(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).strftime('%Y-%m-%dT%H:%M:%SZ')


class WakeTests(Harness):
    def setUp(self):
        super().setUp()
        self.tasks.ports = replace(self.tasks.ports, handovers=NS(
            among=lambda uow, notes: {note['id'] for note in notes if note['body'].startswith(HANDOVER)}))
        self.snoozes = 0
        with self.db.transaction() as uow:      # the tests move time by ageing what was written
            for (name,) in uow.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('tasks','thread_messages')").fetchall():
                uow.connection.execute(f'DROP TRIGGER {name}')

    def age(self, hours):
        earlier = "strftime('%Y-%m-%dT%H:%M:%fZ',created_at,?)"
        with self.db.transaction() as uow:
            for table in ('thread_messages', 'tasks'):
                uow.connection.execute(f'UPDATE {table} SET created_at={earlier}', (f'-{hours} hours',))

    def mine(self, **extra):
        """A Task whose wakes reach the coordinator, who is its creator."""
        return self.task(self.alpha, who=self.lead, **extra)

    def write(self, task, **changes):
        return self.ok(self.update(self.lead, task, changes))

    def put_off(self, task, **changes):
        self.snoozes += 1
        task = self.write(task, snoozed_until=ahead(days=1, seconds=self.snoozes), **changes)
        self.age(2)
        return task

    def note(self, task, text):
        result = self.invoke(self.lead, 'tasks_comment', {'task_id': task['id'], 'text': text}, task['project_id'])
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.age(2)

    def wake(self):
        """The newest wake, as its event keeps it, once every snooze so far has passed."""
        with self.db.transaction() as uow:
            woken = self.tasks.reconcile_snoozes(uow, now=ahead(days=2))
        self.assertEqual(len(woken), 1)
        kept = self.rows('SELECT visibility_json FROM inbox_events WHERE id=?', woken[0]['event_id'])[0]
        return json.loads(kept['visibility_json']).get('wake', {})

    def test_the_wake_says_where_the_task_stands_and_how_old_that_is(self):
        task = self.mine(next_step='Call the printer', status_line='Waiting for the proof', due='2020-01-31')
        self.age(72)
        task = self.put_off(task)
        self.assertEqual(self.wake(), {'status_line': 'Waiting for the proof', 'status_line_age': '5d',
                                       'next_step': 'Call the printer', 'next_step_age': '5d', 'due_passed': '2020-01-31'})

    def test_put_offs_with_nothing_new_are_counted_and_news_starts_them_again(self):
        task = self.mine(next_step='Call the printer')
        task = self.put_off(task)
        task = self.put_off(task, next_step='Ring the printer')         # other words are no news
        self.note(task, HANDOVER + 'unchanged.')                        # nor is a handover note
        task = self.put_off(task)
        self.assertEqual(self.wake()['put_off_with_nothing_new'], 3)
        self.note(task, 'They sent the proof.')
        task = self.put_off(task)
        self.assertNotIn('put_off_with_nothing_new', self.wake())
        task = self.put_off(task)
        self.assertEqual(self.wake()['put_off_with_nothing_new'], 2)
        below = self.mine(title='Order paper', parent_id=task['id'])    # a subtask change is news
        self.age(2)
        task = self.put_off(task)
        task = self.put_off(task)
        below = self.write(below, next_step='Ask for a price')          # but not its rewording
        self.age(2)
        task = self.put_off(task)
        self.assertEqual(self.wake()['put_off_with_nothing_new'], 3)
        self.write(below, status='working')
        self.age(2)
        task = self.put_off(task)
        self.assertNotIn('put_off_with_nothing_new', self.wake())

    def test_a_note_written_with_the_snooze_makes_it_no_put_off(self):
        task = self.mine()
        for _ in range(2):
            task = self.put_off(task)
        self.snoozes += 1
        result = self.invoke(self.lead, 'tasks_update', {'task_id': task['id'], 'note': 'Asked again today.', 'changes': {
            'snoozed_until': ahead(days=1, seconds=self.snoozes)}}, task['project_id'])
        self.ok(result)
        self.assertNotIn('put_off_with_nothing_new', self.wake())

    def test_an_archived_task_says_so(self):
        task = self.put_off(self.mine())
        self.write(task, archived=True)
        self.assertIs(self.wake()['archived'], True)

    def test_only_a_write_that_snoozes_past_the_due_date_says_so(self):
        due = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
        task = self.mine(due=due)
        before = self.update(self.lead, task, {'snoozed_until': ahead(days=1)})
        self.assertNotIn('snoozed_past_due', before.data)
        task = self.ok(before)
        past = self.update(self.lead, task, {'snoozed_until': ahead(days=10)})
        self.assertEqual((past.status, past.data['snoozed_past_due']), ('ok', due))
        task = self.ok(past)
        self.assertNotIn('snoozed_past_due', self.update(self.lead, task, {'next_step': 'Wait'}).data)
        created = self.invoke(self.lead, 'tasks_create', {'title': 'Late at birth', 'due': due,
                                                          'snoozed_until': ahead(days=10)}, self.alpha)
        self.assertEqual(created.data['snoozed_past_due'], due)


if __name__ == '__main__':
    unittest.main()
