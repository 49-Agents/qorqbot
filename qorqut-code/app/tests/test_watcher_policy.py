"""The Watcher's rule set (docs/WATCHER.md §2): a read-only copy of Ordubashy, plus its two own operations.

The Watcher's role package and the ``qorqut.watcher`` operations are not loaded here, and the Trace tools are
registered by the service runtime rather than declared in the built-in catalog. A name the built-in catalog does not hold
is therefore declared here with the metadata the contract gives it, so the rules are judged on the names they must decide.
The last test drives a contract extension's read through the real engine and policy resolver for a Watcher caller.
"""
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal, new_id, plain
from qorqut_operations.policy.resolver import AgentPolicyBasis, PolicyResolver

from qorqut import spend_approval
from qorqut.composition import policy
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.composition.catalog import builtin_registry
from qorqut.composition.policy import (HOST_POLICY_RULES, ORDUBASHY_WITHHELD, TRACE_READS, WATCHER_HANDLER_REFUSED,
                                       WATCHER_WORK, resolve_operation_policy)

from private_thread_runtime import build_runtime

MCP = frozenset({'mcp'})
# The operations the built-in catalog does not declare here: the watcher's own, the Trace reads (the service
# runtime) and Ordubashy's role-keyed reads (their services).
DECLARED = {name: 'read' for name in TRACE_READS}
DECLARED.update({'watcher_run_get': 'read', 'watcher_window_read': 'read', 'watcher_promises_list': 'read',
                 'watcher_stalled_list': 'read', 'watcher_ask_check': 'read', 'watcher_report_send': 'records',
                 'conversation_history_search': 'read', 'conversation_history_get': 'read',
                 'settings_get': 'read', 'extensions_list': 'read'})
DECLARED.update({name: 'read' for name in WATCHER_HANDLER_REFUSED})
DECLARED.update({name: 'read' if name in ('schedules_list', 'schedules_get', 'schedules_history') else 'records'
                 for name in policy.SCHEDULES_OPERATIONS})


def registry(*, spend=False, plugin=None):
    """The built-in catalog with those names declared; ``plugin`` registers a read tool of that plugin package."""
    catalog = builtin_registry()
    for name, kind in DECLARED.items():
        if not catalog.known(name):
            catalog.declare(CatalogEntry(name, False, kind, MCP))
    if spend:
        spend_approval.register(catalog)
    if plugin is not None:
        catalog.register(OperationDescriptor(plugin, schema({}), effect_kind='read', supports_signoff=False,
                                             plugin_requirement='some-plugin', read=lambda *arguments: {}))
    return catalog


class WatcherPolicy(unittest.TestCase):
    def setUp(self):
        self.catalog = registry()

    def decision(self, name, role='watcher', *, scope='global', defaults=None, overrides=None, catalog=None):
        return resolve_operation_policy(name, defaults or {}, overrides or {}, catalog or self.catalog,
                                        role_id=role, scope=scope)

    def test_its_own_operations_are_allowed_and_nobody_elses(self):
        self.assertEqual(WATCHER_WORK, frozenset({'watcher_run_get', 'watcher_window_read', 'watcher_promises_list',
                                                  'watcher_stalled_list', 'watcher_ask_check',
                                                  'watcher_report_send'}))
        for name in sorted(WATCHER_WORK):
            self.assertEqual(self.decision(name).mode, 'allow', name)
            for role in ('ordubashy', 'learning-applier', 'session', None):
                for defaults, overrides in (({}, {}), ({}, {name: 'allow'}), ({name: 'allow'}, {})):
                    self.assertEqual(self.decision(name, role, defaults=defaults, overrides=overrides).mode, 'deny',
                                     (name, role, defaults, overrides))

    def test_every_other_operation_that_is_not_a_read_is_denied(self):
        for entry in self.catalog.entries():
            if entry.effect_kind == 'read' or entry.name in WATCHER_WORK or entry.name == spend_approval.OPERATION:
                continue
            self.assertEqual(self.decision(entry.name).mode, 'deny', entry.name)
        # A role file or profile override cannot widen it either.
        for name in ('tasks_create', 'management_message_send', 'tables_create'):
            self.assertEqual(self.decision(name, defaults={name: 'allow'}, overrides={name: 'allow'}).mode, 'deny', name)

    def test_a_plugins_tool_is_refused(self):
        catalog = registry(plugin='probe_read')
        decision = self.decision('probe_read', catalog=catalog)
        self.assertEqual((decision.mode, decision.provenance), ('deny', 'watcher_core_only'))
        # The rule changes nothing for another role: Ordubashy's own route still decides it.
        self.assertEqual(self.decision('probe_read', 'ordubashy', catalog=catalog).mode, 'allow')

    def test_the_trace_reads_are_allowed(self):
        self.assertEqual(TRACE_READS, frozenset({'trace_overview', 'trace_read', 'trace_open', 'trace_search', 'instruction_at'}))
        for name in sorted(TRACE_READS):
            self.assertEqual(self.decision(name).mode, 'allow', name)
        for role in ('ordubashy', 'session', None):
            self.assertEqual(self.decision('trace_read', role).mode, 'deny', role)

    def test_a_read_ordubashy_may_read_is_allowed(self):
        for name in ('tasks_list', 'crm_entries_list', 'agents_list'):
            self.assertEqual(self.decision(name).mode, 'allow', name)
            self.assertEqual(self.decision(name, scope='project').mode, 'allow', name)

    def test_a_read_whose_handler_refuses_it_is_denied_and_unchanged_for_ordubashy(self):
        for name in sorted(WATCHER_HANDLER_REFUSED):
            for scope in ('global', 'project'):
                decision = self.decision(name, scope=scope)
                self.assertEqual((decision.mode, decision.provenance), ('deny', 'watcher_handler_refused'), (name, scope))
                listed = self.decision(name, 'ordubashy', scope=scope)
                with mock.patch.object(policy, 'WATCHER_HANDLER_REFUSED', frozenset()):
                    self.assertEqual(self.decision(name, 'ordubashy', scope=scope), listed, (name, scope))
                    # Taking a name off the list is all it takes to give the Watcher the read.
                    self.assertEqual(self.decision(name, scope=scope).mode, 'allow', (name, scope))

    def test_the_watcher_gets_only_the_two_schedule_reads(self):
        # Policy lets schedules_list and schedules_get through; ScheduleOperations.watcher_reader narrows them to reminder
        # schedules (test_watcher_together). Every other schedules tool is denied.
        for name in sorted(policy.SCHEDULES_OPERATIONS):
            expected = 'allow' if name in ('schedules_list', 'schedules_get') else 'deny'
            self.assertEqual(self.decision(name).mode, expected, name)

    def test_a_withheld_or_owner_only_or_dashboard_read_is_denied(self):
        for name in sorted(ORDUBASHY_WITHHELD):
            self.assertEqual(self.decision(name).mode, 'deny', name)
        for name in ('document_history_get', 'project_archived_list', 'context_overview'):
            self.assertTrue(self.catalog.metadata(name).owner_only, name)
            self.assertEqual(self.decision(name).mode, 'deny', name)
        self.assertEqual(self.catalog.metadata('focus_get').exposure, frozenset({'dashboard'}))
        self.assertEqual(self.decision('focus_get').mode, 'deny')

    def test_a_role_file_cannot_widen_what_is_refused(self):
        self.assertEqual(self.decision('owner_session_bootstrap', overrides={'owner_session_bootstrap': 'allow'}).mode, 'deny')
        self.assertEqual(self.decision('learnings_review_get', defaults={'learnings_review_get': 'allow'}).mode, 'deny')

    def test_the_owner_contact_read_is_refused_by_name(self):
        decision = self.decision('request_user_input')
        self.assertEqual((decision.mode, decision.provenance), ('deny', 'watcher_no_owner_contact'))

    def test_its_rule_decides_before_the_role_keyed_rules(self):
        # Its point 5 reuses the coordinator's route, which these rules would otherwise refuse it: the rule must come
        # first, straight after the session restrictions (which decide the spend-approval rule's Signoff into a denial for a
        # session) and the spend-approval rule.
        rules = HOST_POLICY_RULES.before_override
        self.assertEqual((rules[0], rules[1], rules[2]), (policy._sessions, spend_approval.policy_rule, policy._watcher))
        for later in (policy._owner_sends, policy._extension_policy, policy._user_input, policy._ordubashy_reads,
                      policy._experience):
            self.assertGreater(rules.index(later), rules.index(policy._watcher), later)

    def test_the_paid_lookup_approval_keeps_its_own_rule(self):
        catalog = registry(spend=True)
        decision = self.decision(spend_approval.OPERATION, catalog=catalog)
        self.assertEqual((decision.mode, decision.provenance), ('signoff', 'spend_approval_owner'))
        # The Watcher rule passes the name through, so the spend-approval rule stays the only one that decides it.
        self.assertIsNone(policy._watcher(spend_approval.OPERATION, {}, {}, catalog, role_id='watcher', scope='global',
                                          resolve=None))
        self.assertLess(HOST_POLICY_RULES.before_override.index(spend_approval.policy_rule),
                        HOST_POLICY_RULES.before_override.index(policy._watcher))


class ContractExtensionTool(unittest.TestCase):
    """A tool of an installed contract extension is refused to the Watcher by the engine's own not-in-effect gate
    (docs/WATCHER.md §2.3). The extension registry is stood in for: it declares ``probe_read`` and is not on for him."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        self.registry = runtime.application.registry
        for name in ('probe_read', 'probe_core_read'):
            self.registry.register(OperationDescriptor(
                name, schema({'scope': {'const': 'global'}}), effect_kind='read', supports_signoff=False,
                scope_kinds=frozenset({'global'}), global_capability='read_global_context',
                resolve_namespace=lambda ctx, args: 'global', read=lambda ctx, args, options, uow, name=name: {'read': name}))
        self.watcher = new_id()
        with runtime.database.transaction() as uow:
            uow.repository('principals').insert({'id': self.watcher, 'kind': 'agent', 'display_name': 'Watcher'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': self.watcher, 'principal_id': self.watcher, 'name': 'watcher', 'workspace': '/watcher',
                'status': 'active', 'profile_json': {'name': 'watcher', 'status': 'active', 'role': {'id': 'watcher'},
                                                     'runtime': 'claude-code',
                                                     'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
        runtime.application.policy = PolicyResolver(self.registry, self.resolver('probe_read'), rules=HOST_POLICY_RULES)
        self.context = InvocationContext(Principal(self.watcher, 'agent'), source='mcp', profile_revision=1,
                                         global_capabilities={'read_global_context'})

    @staticmethod
    def resolver(extension_tool):
        """The agent resolver the engine asks, with the state a real extension registry would report: the extension
        declares this tool and is not on for the caller."""
        class Resolver:
            extensions = SimpleNamespace(extension_of=lambda name: 'probe' if name == extension_tool else None,
                                         is_on=lambda *arguments, **keywords: False,
                                         open_setup_tools=lambda *arguments, **keywords: frozenset())
            operation_available = AgentConfigResolver.operation_available

            @staticmethod
            def policy_basis(context, uow):
                return AgentPolicyBasis(defaults={}, overrides={}, role={'id': 'watcher'}, revision=1)

            @staticmethod
            def plugin_declares(*arguments):
                return True

            @staticmethod
            def refresh_invocation_context(context, uow):
                return context
        return Resolver()

    def call(self, operation):
        return self.runtime.application.invoke(self.context, operation, {'scope': 'global'}, InvocationOptions())

    def test_a_contract_extension_read_is_refused_and_a_core_read_is_not(self):
        refused = self.call('probe_read')
        self.assertEqual((refused.status, plain(refused.error)['code']), ('error', 'policy_denied'))
        allowed = self.call('probe_core_read')
        self.assertEqual(allowed.status, 'ok', allowed.error and plain(allowed.error))
        self.assertEqual(plain(allowed.data), {'read': 'probe_core_read'})

    def test_the_existing_not_in_effect_gate_is_what_refuses_it(self):
        with self.runtime.database.read() as uow:
            decision = self.runtime.application.policy.resolve(self.context, self.registry.get('probe_read'), (), uow)
        self.assertEqual((decision.mode, decision.provenance), ('deny', 'not_in_effect'))


if __name__ == '__main__':
    unittest.main()
