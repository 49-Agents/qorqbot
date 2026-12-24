"""Signing in as a second way to set up a ``key`` extension (docs/EXTENSION-CONTRACT.md, section 10): the manifest's
``setup.sign_in``, the sign-in adapter of ``KeySetup``, the one pending sign-in it keeps, and the card actions that
start and finish one. The adapter here is a stand-in: nothing is contacted."""
from types import SimpleNamespace
import unittest

from qorqut import extension_connections
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import ExtensionSetups, KeySetup
from qorqut.extensions import SetupStatus
from qorqut_operations.contracts import DomainError

from test_extension_setups import KeyedCase, KEYED, keyed

RETURN = "https://dashboard.example.test:1096/"
ELSEWHERE = "https://other.example.test:1096/"
EXPIRED = "This sign-in has expired. Start it again."
GOOD_CODE = "code-from-the-service-1"


def check(values):
    """Accepts any value that begins with ``good-``, so a pasted key and a key from a sign-in can differ."""
    if not values["token"].startswith("good-"):
        raise DomainError("validation_error", "Keyed did not accept this token.")


class Adapter:
    """What an extension gives ``KeySetup`` for a sign-in: ``start`` makes the address and the pending part, ``finish``
    trades the code for the field values. It is told every call and contacts nothing."""

    def __init__(self):
        self.started, self.finished = [], []

    def start(self, return_url):
        self.started.append(return_url)
        return f"https://service.example.test/auth?back={return_url}&n={len(self.started)}", f"pending-{len(self.started)}"

    def finish(self, code, pending, return_url):
        self.finished.append((code, pending, return_url))
        if code == "refused-by-service":
            raise DomainError("validation_error", "The service did not accept this sign-in.")
        if code == "bad-key-from-service":
            return {"token": "wrong-token-canary"}
        return {"token": "good-from-sign-in"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SignInCase(KeyedCase):
    sign_in = True

    def setUp(self):
        super().setUp()
        self.place_keyed((lambda data: data["setup"].update(sign_in=True)) if self.sign_in else None)
        self.found = self.start()
        self.folder = PrivateFolder(self.paths.instance_root, "keyed")
        self.adapter, self.clock = Adapter(), Clock()
        self.handler = KeySetup(self.folder, keyed.FIELDS, check, sign_in=self.adapter, clock=self.clock)
        self.setups = ExtensionSetups(self.found, {"keyed": self.handler}.get)

    def saved(self):
        return self.handler.values()

    def refused(self, call, *arguments, message=None):
        with self.assertRaises(DomainError) as refusal:
            call(*arguments)
        if message is not None:
            self.assertEqual(refusal.exception.message, message)
        return refusal.exception


class SignInTest(SignInCase):
    def test_start_gives_the_address_and_holds_setting_up(self):
        entry, address = self.setups.sign_in_start("keyed", RETURN)
        self.assertEqual((entry.status, entry.note), ("setting_up", None))
        self.assertEqual(address, f"https://service.example.test/auth?back={RETURN}&n=1")
        self.assertEqual(self.adapter.started, [RETURN])
        # The address goes to the owner's browser only: it is stored nowhere and the entry has no place for it.
        self.assertEqual(self.files_holding(address), [])
        self.assertNotIn(address, repr(self.found.get("keyed")))
        self.assertFalse(hasattr(entry, "open_url"))

    def test_finish_saves_the_key_and_the_extension_is_ready(self):
        self.setups.sign_in_start("keyed", RETURN)
        entry = self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN)
        self.assertEqual((entry.status, entry.note), ("ready", None))
        self.assertEqual(self.saved(), {"token": "good-from-sign-in"})
        self.assertEqual(self.adapter.finished, [(GOOD_CODE, "pending-1", RETURN)])
        self.assertEqual(self.found.get("keyed").status, "ready")

    def test_a_finish_from_another_origin_is_refused_and_saves_nothing(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, ELSEWHERE, message=EXPIRED)
        self.assertIsNone(self.saved())
        self.assertEqual(self.adapter.finished, [])
        self.assertEqual(self.found.get("keyed").status, "setting_up")
        # Any finish attempt consumes the sign-in: the right origin can no longer finish it.
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertIsNone(self.saved())

    def test_a_sign_in_older_than_fifteen_minutes_is_refused(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.clock.now += 15 * 60 + 1
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertIsNone(self.saved())
        self.assertEqual(self.adapter.finished, [])

    def test_a_sign_in_of_exactly_fifteen_minutes_still_finishes(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.clock.now += 15 * 60
        self.assertEqual(self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN).status, "ready")

    def test_a_second_finish_is_refused_and_leaves_the_key(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN)
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertEqual(self.saved(), {"token": "good-from-sign-in"})
        self.assertEqual(len(self.adapter.finished), 1)

    def test_a_finish_with_no_sign_in_started_is_refused(self):
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertEqual(self.adapter.finished, [])

    def test_a_code_must_be_eight_to_2048_characters_without_spaces(self):
        for code in ("short", "x" * 2049, "has a space inside", " leading-space-1", "tab\tinside-code", 12345678, None, ""):
            with self.subTest(code=code):
                self.setups.sign_in_start("keyed", RETURN)
                self.refused(self.setups.sign_in_finish, "keyed", code, RETURN)
                self.assertIsNone(self.saved())
                # The attempt consumed the sign-in.
                self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertEqual(self.adapter.finished, [])
        for code in ("x" * 8, "x" * 2048):
            with self.subTest(code=len(code)):
                self.setups.sign_in_start("keyed", RETURN)
                self.assertEqual(self.setups.sign_in_finish("keyed", code, RETURN).status, "ready")
                self.handler.disconnect()

    def test_the_service_refusing_the_code_saves_nothing_and_ends_the_sign_in(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.refused(self.setups.sign_in_finish, "keyed", "refused-by-service", RETURN,
                     message="The service did not accept this sign-in.")
        self.assertIsNone(self.saved())
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)

    def test_a_key_the_extension_check_refuses_is_not_saved(self):
        self.setups.sign_in_start("keyed", RETURN)
        entry = self.setups.sign_in_finish("keyed", "bad-key-from-service", RETURN)
        self.assertEqual((entry.status, entry.note), ("needs_attention", "Keyed did not accept this token."))
        self.assertIsNone(self.saved())
        self.assertEqual(self.files_holding("wrong-token-canary"), [])

    def test_a_second_start_replaces_the_first(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.setups.sign_in_start("keyed", RETURN)
        self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN)
        self.assertEqual(self.adapter.finished, [(GOOD_CODE, "pending-2", RETURN)])

    def test_a_pasted_key_ends_a_sign_in_that_is_still_open(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.assertEqual(self.setups.accept("keyed", {"token": "good-pasted"}).status, "ready")
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertEqual(self.saved(), {"token": "good-pasted"})
        self.assertEqual(self.adapter.finished, [])

    def test_a_refused_pasted_key_leaves_the_sign_in_open(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.assertEqual(self.setups.accept("keyed", {"token": "not-good"}).status, "needs_attention")
        self.assertEqual(self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN).status, "ready")

    def test_a_disconnect_ends_a_sign_in_that_is_still_open(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.setups.disconnect("keyed")
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertIsNone(self.saved())
        self.assertEqual(self.adapter.finished, [])

    def test_a_cancel_ends_a_sign_in_that_is_still_open(self):
        self.setups.sign_in_start("keyed", RETURN)
        self.assertEqual(self.setups.cancel("keyed").status, "not_set_up")
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertIsNone(self.saved())

    def test_a_late_callback_cannot_replace_a_key_set_another_way(self):
        self.setups.accept("keyed", {"token": "good-pasted"})
        self.setups.sign_in_start("keyed", RETURN)
        self.setups.disconnect("keyed")
        self.setups.accept("keyed", {"token": "good-pasted-again"})
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN, message=EXPIRED)
        self.assertEqual(self.saved(), {"token": "good-pasted-again"})

    def test_a_ready_extension_keeps_its_key_and_status_when_the_new_values_are_refused(self):
        self.setups.accept("keyed", {"token": "good-first"})
        for values in ({"token": "not-good"}, {"token": "also-not-good"}):
            with self.subTest(values=values):
                refusal = self.refused(lambda values: self.setups.accept("keyed", values, keep_ready=True), values)
                self.assertEqual((refusal.code, refusal.message), ("extension_key_refused", "Keyed did not accept this token."))
                self.assertEqual((self.found.get("keyed").status, self.found.get("keyed").note), ("ready", None))
                self.assertEqual(self.saved(), {"token": "good-first"})

    def test_a_ready_extension_keeps_its_key_when_a_sign_in_brings_a_key_that_is_refused(self):
        self.setups.accept("keyed", {"token": "good-first"})
        self.setups.sign_in_start("keyed", RETURN)
        self.assertEqual(self.found.get("keyed").status, "ready")
        refusal = self.refused(self.setups.sign_in_finish, "keyed", "bad-key-from-service", RETURN)
        self.assertEqual(refusal.code, "extension_key_refused")
        self.assertEqual((self.found.get("keyed").status, self.saved()), ("ready", {"token": "good-first"}))

    def test_an_extension_that_is_not_ready_gets_needs_attention_as_before(self):
        for keep_ready in (False, True):
            with self.subTest(keep_ready=keep_ready):
                entry = self.setups.accept("keyed", {"token": "not-good"}, keep_ready=keep_ready)
                self.assertEqual((entry.status, entry.note), ("needs_attention", "Keyed did not accept this token."))

    def test_a_hand_in_of_ordubashy_is_judged_as_before_on_a_ready_extension(self):
        # Without ``keep_ready`` (his ``give``) a refused check still gives needs_attention, with the saved values kept.
        self.setups.accept("keyed", {"token": "good-first"})
        entry = self.setups.accept("keyed", {"token": "not-good"})
        self.assertEqual((entry.status, entry.note), ("needs_attention", "Keyed did not accept this token."))
        self.assertEqual(self.saved(), {"token": "good-first"})

    def test_the_key_from_a_sign_in_is_never_in_a_note_a_log_or_an_error(self):
        secret = "good-secret-canary-91"
        self.adapter.finish = lambda code, pending, return_url: {"token": secret}

        def refuse_quoting_the_value(values):
            raise DomainError("validation_error", "Not accepted: " + values["token"])
        self.handler.check = refuse_quoting_the_value
        self.setups.sign_in_start("keyed", RETURN)
        with self.assertNoLogs(level="DEBUG"):
            entry = self.setups.sign_in_finish("keyed", GOOD_CODE, RETURN)
        self.assertEqual(entry.status, "needs_attention")
        self.assertNotIn(secret, repr(entry))
        self.assertEqual(self.files_holding(secret), [])


class ExtensionKeyTest(SignInCase):
    """``settings_set`` ``extension_key`` with the real set-up handler: a value from Global Settings is checked and saved by
    the extension's own check, and a value it refuses leaves the key that was saved."""

    def setUp(self):
        super().setUp()
        from qorqut.domains.settings_tools import SettingsTools
        self.variables = {"KEY": "good-from-settings"}
        # The example's code part is loaded in this process as far as the registry is concerned: its id is in ``loaded``.
        registry = SimpleNamespace(loaded=frozenset({"keyed"}), get=self.found.get)
        runtime = SimpleNamespace(application=None, selection=SimpleNamespace(extensions=()), extension_registry=registry,
                                  extension_setups=self.setups)
        self.tools = SettingsTools(runtime, environment=self.variables.get)

    def give(self, name="KEY"):
        return self.tools._set_extension_key("owner", {"extension": "keyed", "environment_key": name})

    def test_a_value_from_global_settings_is_saved_and_the_extension_is_ready(self):
        self.assertEqual(self.give(), {"status": "ready"})
        self.assertEqual((self.saved(), self.found.get("keyed").status), ({"token": "good-from-settings"}, "ready"))

    def test_a_refused_check_leaves_the_old_key_and_the_ready_status(self):
        self.give()
        self.variables["KEY"] = "not-good"
        refusal = self.refused(self.give)
        self.assertEqual((refusal.code, refusal.message), ("extension_key_refused", "Keyed did not accept this token."))
        self.assertEqual((self.saved(), self.found.get("keyed").status), ({"token": "good-from-settings"}, "ready"))
        self.assertNotIn("not-good", refusal.message)

    def test_a_refused_check_on_an_extension_that_is_not_ready_is_refused_and_saves_nothing(self):
        self.variables["KEY"] = "not-good"
        refusal = self.refused(self.give)
        self.assertEqual((refusal.code, refusal.message), ("extension_key_refused", "Keyed did not accept this token."))
        self.assertIsNone(self.saved())

    def test_remove_disconnects(self):
        self.give()
        done = self.tools._set_extension_key("owner", {"extension": "keyed", "remove": True})
        self.assertEqual((done, self.saved()), ({"status": "not_set_up"}, None))

    def test_a_missing_variable_changes_nothing(self):
        refusal = self.refused(self.give, "NO_SUCH")
        self.assertEqual(refusal.code, "not_found")
        self.assertIsNone(self.saved())


class WithoutSignInTest(SignInCase):
    sign_in = False

    def test_a_manifest_without_sign_in_refuses_both_actions(self):
        self.refused(self.setups.sign_in_start, "keyed", RETURN)
        self.refused(self.setups.sign_in_finish, "keyed", GOOD_CODE, RETURN)
        self.assertEqual(self.adapter.started, [])

    def test_a_key_set_up_without_an_adapter_has_no_sign_in(self):
        plain = KeySetup(self.folder, keyed.FIELDS, check)
        with self.assertRaises(DomainError) as refusal:
            plain.sign_in_start(RETURN)
        self.assertEqual(refusal.exception.code, "operation_unavailable")
        self.assertEqual(plain.accept({"token": "good-a"}), SetupStatus("ready"))


class AdapterShapeTest(SignInCase):
    def test_an_adapter_needs_start_and_finish(self):
        for adapter in (object(), SimpleNamespace(start=lambda url: None), SimpleNamespace(finish=lambda *a: None)):
            with self.assertRaises(DomainError):
                KeySetup(self.folder, keyed.FIELDS, check, sign_in=adapter)

    def test_a_start_that_does_not_answer_an_address_and_a_pending_part_is_not_a_sign_in(self):
        for answer in (None, "https://service.example.test/", ("", "pending"), (5, "pending"), ("https://x.example.test/",)):
            with self.subTest(answer=answer):
                self.adapter.start = lambda return_url, answer=answer: answer
                with self.assertRaises(DomainError):
                    self.handler.sign_in_start(RETURN)

    def test_the_address_must_be_http_or_https(self):
        self.adapter.start = lambda return_url: ("javascript:alert(1)", "pending")
        with self.assertRaises(DomainError):
            self.setups.sign_in_start("keyed", RETURN)


class CardActionsTest(SignInCase):
    def run_action(self, request, origin=RETURN.rstrip("/")):
        runtime = SimpleNamespace(database=self.database, extension_registry=self.found, extension_setups=self.setups)
        return extension_connections.act(runtime, None, "keyed", request, origin=origin)

    def test_the_card_entry_says_the_extension_can_sign_in(self):
        [entry] = self.read(lambda connection: extension_connections.items(self.found, connection))
        self.assertEqual(entry["setup"], {"kind": "key", "fields": [{"id": "token", "label": "Token", "secret": True}],
                                          "sign_in": True})

    def test_the_actions_are_checked_for_their_shape(self):
        parse = extension_connections.parse_action
        self.assertEqual(parse({"action": "sign_in"}), {"action": "sign_in"})
        self.assertEqual(parse({"action": "sign_in_finish", "values": {"code": GOOD_CODE}}),
                         {"action": "sign_in_finish", "code": GOOD_CODE})
        for body in ({"action": "sign_in", "values": {}}, {"action": "sign_in_finish"}, {"action": "sign_in_finish", "code": "x"},
                     {"action": "sign_in_finish", "values": {}}, {"action": "sign_in_finish", "values": {"code": 5}},
                     {"action": "sign_in_finish", "values": {"code": "a", "other": "b"}},
                     {"action": "sign_in_finish", "values": "code"}):
            with self.assertRaises(DomainError):
                parse(body)

    def test_start_answers_the_entry_and_the_address(self):
        answer = self.run_action({"action": "sign_in"})
        self.assertEqual(answer["status"], "setting_up")
        self.assertEqual(answer["open_url"], f"https://service.example.test/auth?back={RETURN}&n=1")
        self.assertEqual(self.adapter.started, [RETURN])
        # The address is in the answer to the card route only: a later read of the entry has none.
        self.assertNotIn("open_url", extension_connections.current(
            SimpleNamespace(database=self.database, extension_registry=self.found), "keyed"))

    def test_finish_answers_the_entry_with_no_address(self):
        self.run_action({"action": "sign_in"})
        answer = self.run_action({"action": "sign_in_finish", "code": GOOD_CODE})
        self.assertEqual(answer["status"], "ready")
        self.assertNotIn("open_url", answer)
        self.assertEqual(self.adapter.finished, [(GOOD_CODE, "pending-1", RETURN)])

    def test_a_card_that_types_new_values_on_a_ready_extension_keeps_its_key_and_status(self):
        self.run_action({"action": "accept", "values": {"token": "good-first"}})
        refusal = self.refused(self.run_action, {"action": "accept", "values": {"token": "not-good"}})
        self.assertEqual((refusal.code, refusal.message), ("extension_key_refused", "Keyed did not accept this token."))
        self.assertEqual((self.found.get("keyed").status, self.saved()), ("ready", {"token": "good-first"}))
        self.assertEqual(self.run_action({"action": "accept", "values": {"token": "good-second"}})["status"], "ready")
        self.assertEqual(self.saved(), {"token": "good-second"})

    def test_the_return_address_is_the_dashboard_origin_and_a_slash(self):
        self.run_action({"action": "sign_in"}, origin="https://dashboard.example.test:1096")
        self.assertEqual(self.adapter.started, ["https://dashboard.example.test:1096/"])

    def test_a_finish_from_another_origin_than_the_start_is_refused(self):
        self.run_action({"action": "sign_in"})
        self.refused(self.run_action, {"action": "sign_in_finish", "code": GOOD_CODE}, "https://other.example.test:1096",
                     message=EXPIRED)
        self.assertIsNone(self.saved())

    def test_without_the_dashboards_own_address_both_actions_are_refused(self):
        for request in ({"action": "sign_in"}, {"action": "sign_in_finish", "code": GOOD_CODE}):
            refusal = self.refused(self.run_action, request, None)
            self.assertEqual((refusal.code, refusal.message),
                             ("operation_unavailable", "Sign-in needs the dashboard's own address."))
        self.assertEqual((self.adapter.started, self.adapter.finished), ([], []))

    def test_a_card_whose_manifest_has_no_sign_in_refuses_the_action(self):
        folder = self.downloaded / "keyed"
        self.manifest(folder, lambda data: data["setup"].pop("sign_in"))
        self.found = self.start()
        self.setups = ExtensionSetups(self.found, {"keyed": self.handler}.get)
        self.refused(self.run_action, {"action": "sign_in"})
        self.assertEqual(self.adapter.started, [])


class FixtureTest(unittest.TestCase):
    def test_the_example_without_the_flag_reads_as_before(self):
        from qorqut import extension_contract as contract
        manifest = contract.load_manifest(KEYED)
        self.assertIs(manifest.setup_sign_in, False)
        self.assertEqual(contract.check_folder(KEYED), [])


if __name__ == "__main__":
    unittest.main()
