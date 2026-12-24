"""Work an agent creates for itself is its own: the acting agent is recorded as the Task's Worker, so the Task reaches
that agent's Todo board. A call that names its own assignees or workers states the responsibility itself."""
from test_single_source import Fixture


class TaskOwnWorkerTests(Fixture):
    def assigned(self, task):
        return [row[0] for row in self.rows("SELECT to_id FROM relationships WHERE from_type='task' AND from_id=? "
                                            "AND role='assigned_to' ORDER BY to_id", task['id'])]

    def test_a_task_an_agent_creates_names_that_agent_as_its_worker(self):
        task = self.task(self.lead, 'One-time cleanup of every open Task')
        self.assertEqual(self.stored(task)['workers'], [self.lead])
        self.assertEqual(self.assigned(task), [self.lead])            # the Assignee the call always recorded stays
        self.assertEqual(self.board(self.lead), [task['id']])         # and the Task is now on that agent's Todo
        self.assertEqual(self.board(self.worker), [])

    def test_a_task_a_worker_creates_names_that_worker(self):
        task = self.task(self.worker, 'Wait for the supplier')
        self.assertEqual(self.stored(task)['workers'], [self.worker])
        self.assertEqual(self.board(self.worker), [task['id']])

    def test_an_explicit_worker_list_wins_even_when_it_is_empty(self):
        unowned = self.task(self.lead, 'Someday, with nobody named', worker_ids=[])
        self.assertEqual(self.stored(unowned)['workers'], [])
        self.assertEqual(self.board(self.lead), [])
        delegated = self.task(self.lead, 'For the worker', worker_ids=[self.worker])
        self.assertEqual(self.stored(delegated)['workers'], [self.worker])
        self.assertEqual(self.board(self.lead), [])
        self.assertEqual(self.board(self.worker), [delegated['id']])

    def test_naming_the_assignees_leaves_the_worker_to_the_call(self):
        task = self.task(self.lead, 'Owner decides on the contract', assignee_ids=[self.owner])
        self.assertEqual(self.stored(task)['workers'], [])
        self.assertEqual(self.assigned(task), [self.owner])
        self.assertEqual(self.board(self.lead), [])

    def test_an_owner_created_task_names_no_worker(self):
        task = self.task(self.owner, 'Decide on the contract')
        self.assertEqual(self.stored(task)['workers'], [])
        self.assertEqual(self.assigned(task), [])