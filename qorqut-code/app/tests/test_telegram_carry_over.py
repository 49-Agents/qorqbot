"""An installation made before Telegram came under the extension contract is carried over to it: the private configuration the
environment (or ``--config``) names and the bot token file it names are copied into Telegram's private folder with private
modes, the configuration with only its ``bot_token_file`` rewritten and its gateway socket path untouched, both are read back,
the new fingerprint must equal the old one, and the old selection entry goes last. It goes too when nothing could be carried,
because the service cannot start while it is there. No old file is changed or removed, the bridge's state folder is not
touched, nothing is written while its poller holds the lock, and a rerun or a different set-up already there leaves every
other file alone. Every value is synthetic, no token is real, and nothing here contacts Telegram.
"""
from contextlib import redirect_stderr, redirect_stdout
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import sys
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "telegram" / "code"))

from qorqut.bootstrap import telegram_carry_over as carry

INSTALLATION = '11111111-1111-4111-8111-111111111111'
OWNER_PRINCIPAL = '22222222-2222-4222-8222-222222222222'
AGENT = '33333333-3333-4333-8333-333333333333'
BOT, OWNER = 222222222, 111111111
CHAT = -1001000000001
THREADS = (1001, 1002, 1003)
SOCKET = "/run/user/1000/qorqut/telegram/notify.sock"
OTHER = {"factory": "qorqut_paper.extension:create", "config": {}}
OLD = {"factory": carry.TELEGRAM_FACTORY, "config": {}}


def token_text(bot=BOT):
    """A token of the right shape with a synthetic bot ID; no real token is ever used."""
    return f"{bot}:" + "A" * 35


def config_value(token, *, bot=BOT, chat=CHAT, threads=THREADS, installation=INSTALLATION, agent=AGENT):
    """A complete configuration the extension accepts: one forum supergroup with three topics, and the gateway the instance root
    watchdog posts to."""
    return {
        "version": 1, "enabled": True, "bot_token_file": str(token),
        "owner_telegram_user_id": OWNER, "expected_bot_id": bot,
        "expected_installation_id": installation, "expected_owner_principal_id": OWNER_PRINCIPAL,
        "dashboard_origin": "http://127.0.0.1:1071", "activation_at": "2026-01-01T00:00:00Z",
        "chats": {
            "ordubashy": {"chat_id": chat, "type": "supergroup", "message_thread_id": threads[0], "agent_id": agent},
            "signoffs": {"chat_id": chat, "type": "supergroup", "message_thread_id": threads[1]},
            "urgent": {"chat_id": chat, "type": "supergroup", "message_thread_id": threads[2]},
        },
        "program_gateway": {"enabled": True, "socket_path": SOCKET,
                            "producers": [{"producer_id": "outlook-watchdog", "secret_sha256": "a" * 64},
                                          {"producer_id": "local-programs", "secret_sha256": "b" * 64, "peer_uid": 1000}]},
    }


def whole_chat_value(token):
    """A complete configuration whose chats are whole chats: a private owner chat, a group and a channel, with no topics."""
    return {"version": 1, "enabled": True, "bot_token_file": str(token), "owner_telegram_user_id": OWNER,
            "expected_bot_id": BOT, "expected_installation_id": INSTALLATION,
            "expected_owner_principal_id": OWNER_PRINCIPAL, "dashboard_origin": "https://qorqut.example",
            "activation_at": "2026-01-01T00:00:00Z",
            "chats": {"ordubashy": {"chat_id": OWNER, "type": "private", "agent_id": AGENT},
                      "signoffs": {"chat_id": -1001000000002, "type": "group"},
                      "urgent": {"chat_id": -1001000000003, "type": "channel"}}}


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = self.root / "instance"
        for folder in (self.instance, self.instance / "config", self.instance / "private"):
            folder.mkdir(mode=0o700, exist_ok=True)
            folder.chmod(0o700)
        self.selection = self.instance / "config/extensions.json"
        # As on an older installation: the old factory read ``config/telegram.json``; the environment names an older
        # private-files copy that differs from it and was never read.
        self.named_folder = self.instance / "config/private-files/files/.config/qorqut/telegram"
        self.named_folder.mkdir(mode=0o700, parents=True)
        self.named_folder.chmod(0o700)
        self.token_file = self.put(self.root / "telegram/bot-token", token_text())
        self.payload = config_value(self.token_file)
        self.source = self.put(self.instance / "config/telegram.json", json.dumps(self.payload, indent=2) + "\n")
        self.stray = self.put(self.named_folder / "config.json",
                              json.dumps(config_value(self.token_file, bot=555555555, chat=-1009000000001,
                                                      threads=(9001, 9002, 9003)), indent=2) + "\n")
        # A stray environment value must never leak into a test that names no configuration.
        patches = mock.patch.dict(os.environ, {carry.CONFIG_ENV: ""})
        patches.start()
        self.addCleanup(patches.stop)

    @property
    def folder(self):
        return self.instance / "private/extensions/telegram"

    def put(self, path, data, mode=0o600):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        path.chmod(mode)
        return path

    def write_selection(self, *entries, mode=0o600):
        self.selection.write_text(json.dumps({"extensions": list(entries)}, indent=2) + "\n")
        self.selection.chmod(mode)

    def entries(self):
        return json.loads(self.selection.read_text())["extensions"]

    def named(self, path=None):
        """Run with the environment naming this old configuration."""
        with mock.patch.dict(os.environ, {carry.CONFIG_ENV: str(path or self.source)}):
            return self.run_over()

    def run_over(self, config=None):
        out, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(errors):
            answer = carry.carry_over(self.instance, config=config)
        self.assertEqual(out.getvalue(), "", "a carry-over says nothing on standard output")
        return answer, errors.getvalue()

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def tree(self, folder=None):
        """Every file below the instance (or one folder) with its mode and bytes, and every folder with its mode."""
        folder = Path(folder or self.instance)
        found = {}
        for base, directories, files in os.walk(folder):
            for name in directories + files:
                path = Path(base) / name
                found[str(path.relative_to(folder))] = ((self.mode(path), None) if path.is_dir()
                                                        else (self.mode(path), path.read_bytes()))
        return found

    def written(self):
        """The configuration the private folder holds, decoded."""
        return json.loads((self.folder / "config.json").read_text())

    def lock_path(self, installation=INSTALLATION, bot=BOT):
        """The bridge's own lock file name: ``PollerLock`` hashes the installation and the bot."""
        key = hashlib.sha256(f"{installation}:{bot}".encode()).hexdigest()[:16]
        return self.instance / "extensions/telegram" / f"poller-{key}.lock"


class CarryTest(Base):
    def test_the_named_configuration_and_its_token_are_carried_and_the_old_entry_goes(self):
        self.write_selection(OTHER, OLD)
        before = (self.source.read_bytes(), self.mode(self.source), self.token_file.read_bytes(),
                  self.mode(self.token_file), self.stray.read_bytes())
        answer, errors = self.named()
        self.assertEqual((answer, errors), (True, ""))
        # Modes: the folder and its parents 0700, both files 0600.
        for folder in (self.folder, self.folder.parent, self.folder.parent.parent):
            self.assertEqual(self.mode(folder), 0o700, folder)
        self.assertEqual(self.mode(self.folder / "config.json"), 0o600)
        self.assertEqual(self.mode(self.folder / "bot.token"), 0o600)
        # The token is exactly the old file's bytes, copied.
        self.assertEqual((self.folder / "bot.token").read_bytes(), self.token_file.read_bytes())
        # The configuration is the old one with only its token path rewritten; the gateway's socket path does not change.
        text = (self.folder / "config.json").read_text()
        self.assertEqual(self.written(), {**self.payload, "bot_token_file": str(self.folder / "bot.token")})
        self.assertEqual(text, json.dumps({**self.payload, "bot_token_file": str(self.folder / "bot.token")},
                                          indent=2) + "\n")
        self.assertIn(f'"{SOCKET}"', text)
        self.assertEqual(self.written()["program_gateway"], self.payload["program_gateway"])
        self.assertEqual(self.written()["activation_at"], self.payload["activation_at"])
        self.assertEqual(self.written()["chats"], self.payload["chats"])
        # The fingerprint of what was written is the old one.
        self.assertEqual(carry._fingerprint(carry._validated(self.written())),
                         carry._fingerprint(carry._validated(self.payload)))
        # The old selection entry is gone, the other entry is kept as it was and the file keeps its mode and format.
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual(self.selection.read_text(), json.dumps({"extensions": [OTHER]}, indent=2) + "\n")
        self.assertEqual(self.mode(self.selection), 0o600)
        # No old file was changed, moved or removed.
        self.assertTrue(self.source.is_file())
        self.assertEqual((self.source.read_bytes(), self.mode(self.source), self.token_file.read_bytes(),
                          self.mode(self.token_file), self.stray.read_bytes()), before)
        # The bridge's state folder is not made or touched.
        self.assertFalse((self.instance / "extensions").exists())

    def test_config_telegram_json_wins_over_the_environment(self):
        # The old factory gave its bridge config/telegram.json, so the bridge never read the file the environment names.
        self.write_selection(OLD)
        answer, errors = self.named(self.stray)
        self.assertEqual((answer, errors), (True, ""))
        self.assertEqual(self.written()["expected_bot_id"], BOT)
        self.assertEqual(self.written()["chats"], self.payload["chats"])
        self.assertEqual(self.written()["bot_token_file"], str(self.folder / "bot.token"))
        self.assertEqual((self.folder / "bot.token").read_text(), token_text())
        self.assertEqual(json.loads(self.stray.read_text())["expected_bot_id"], 555555555)

    def test_without_config_telegram_json_the_environment_names_the_file(self):
        # An older installation has no config/telegram.json; its bridge read the file the environment named.
        self.source.unlink()
        self.put(self.stray, json.dumps(config_value(self.put(self.root / "older/token", token_text(555555555)),
                                                     bot=555555555, chat=-1009000000001, threads=(9001, 9002, 9003)),
                                        indent=2) + "\n")
        self.write_selection(OLD)
        answer, errors = self.named(self.stray)
        self.assertEqual((answer, errors), (True, ""))
        self.assertEqual(self.written()["expected_bot_id"], 555555555)
        self.assertEqual((self.folder / "bot.token").read_text(), token_text(555555555))

    def test_the_config_option_wins_over_the_environment(self):
        chosen = self.put(self.root / "chosen/config.json",
                          json.dumps(config_value(self.put(self.root / "chosen/token", token_text(444444444)),
                                                  bot=444444444, chat=-1004000000001, threads=(4001, 4002, 4003)),
                                     indent=2) + "\n")
        self.write_selection(OLD)
        with mock.patch.dict(os.environ, {carry.CONFIG_ENV: str(self.source)}):
            answer, errors = self.run_over(config=chosen)
        self.assertEqual((answer, errors), (True, ""))
        self.assertEqual(self.written()["expected_bot_id"], 444444444)
        self.assertEqual((self.folder / "bot.token").read_text(), token_text(444444444))

    def test_the_command_reads_the_config_option_and_always_exits_zero(self):
        chosen = self.put(self.root / "chosen/config.json",
                          json.dumps(config_value(self.put(self.root / "chosen/token", token_text(444444444)),
                                                  bot=444444444), indent=2) + "\n")
        self.write_selection(OTHER, OLD)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(carry.main(["--instance-root", str(self.instance), "--config", str(chosen)]), 0)
            with mock.patch.object(carry, "carry_over", side_effect=RuntimeError(token_text())):
                self.assertEqual(carry.main(["--instance-root", str(self.instance)]), 0)
        self.assertEqual(self.written()["expected_bot_id"], 444444444)
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual(errors.getvalue().strip(), carry.TELEGRAM_CARRY_FAILED)
        self.assertNotIn(token_text(), errors.getvalue())

    def test_the_old_selection_entry_is_removed_last(self):
        self.write_selection(OTHER, OLD)
        written, real = [], carry.atomic_write

        def observe(path, content, *, mode):
            written.append(Path(path).name)
            return real(path, content, mode=mode)
        with mock.patch.object(carry, "atomic_write", observe):
            self.assertEqual(self.named(), (True, ""))
        self.assertEqual(written, ["bot.token", "config.json", "extensions.json"])

    def test_a_second_run_has_nothing_left_to_do(self):
        self.write_selection(OTHER, OLD)
        self.named()
        before = self.tree()
        self.assertEqual(self.named(), (False, ""))
        self.assertEqual(self.tree(), before)

    def test_an_installation_without_this_telegram_is_left_untouched(self):
        self.write_selection(OTHER)
        before = self.tree()
        self.assertEqual(self.run_over(), (False, ""))
        self.assertEqual(self.tree(), before)
        self.assertEqual(carry.carry_over(self.instance / "absent"), False)

    def test_a_disconnected_installation_is_not_carried_back(self):
        # The owner disconnected Telegram: its private configuration is gone while the environment line still names the old
        # file. No old entry is selected, so the old set-up is not carried back and nothing is said.
        self.write_selection(OTHER)
        before = self.tree()
        self.assertEqual(self.named(), (False, ""))
        self.assertEqual(self.tree(), before)

    def test_the_same_setup_already_there_only_loses_the_old_entry(self):
        self.write_selection(OTHER, OLD)
        self.folder.mkdir(mode=0o700, parents=True)
        self.folder.chmod(0o700)
        self.put(self.folder / "bot.token", self.token_file.read_bytes())
        self.put(self.folder / "config.json",
                 json.dumps({**self.payload, "bot_token_file": str(self.folder / "bot.token")}, indent=2) + "\n")
        kept = (self.tree(self.folder), self.source.read_bytes(), self.token_file.read_bytes())
        answer, errors = self.named()
        self.assertEqual((answer, errors), (True, ""))
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual((self.tree(self.folder), self.source.read_bytes(), self.token_file.read_bytes()), kept)

    def test_a_different_setup_already_there_is_left_alone(self):
        self.write_selection(OTHER, OLD)
        self.folder.mkdir(mode=0o700, parents=True)
        self.folder.chmod(0o700)
        other = config_value(self.put(self.root / "other/token", token_text(777777777)), bot=777777777,
                             chat=-1007000000001, threads=(7001, 7002, 7003))
        self.put(self.folder / "bot.token", token_text(777777777))
        self.put(self.folder / "config.json", json.dumps(other, indent=2) + "\n")
        kept, old = self.tree(self.folder), (self.source.read_bytes(), self.token_file.read_bytes())
        answer, errors = self.named()
        self.assertEqual((answer, errors.strip()), (True, carry.TELEGRAM_CARRY_CONFLICT))
        self.assertEqual(self.tree(self.folder), kept)
        self.assertEqual((self.source.read_bytes(), self.token_file.read_bytes()), old)
        self.assertEqual(self.entries(), [OTHER])

    def test_no_named_configuration_says_so_and_only_the_old_entry_goes(self):
        # Telegram was selected and never set up. The service cannot start while the old entry is there.
        self.source.unlink()
        self.write_selection(OTHER)
        wanted = self.tree()
        self.write_selection(OTHER, OLD)
        self.assertEqual(self.run_over(), (True, carry.TELEGRAM_CARRY_UNNAMED + "\n"))
        self.assertEqual(self.tree(), wanted)
        self.assertEqual(self.run_over(), (False, ""))


class FailureTest(Base):
    def refused(self):
        """Nothing was carried: the line says so and how to go on, only the old entry went and no old file changed."""
        self.write_selection(OTHER)
        wanted = self.tree()
        old = (self.token_file.read_bytes(), self.mode(self.token_file))
        self.write_selection(OTHER, OLD)
        self.assertEqual(self.named(), (True, carry.TELEGRAM_CARRY_LOST + "\n"))
        self.assertEqual(self.tree(), wanted)
        self.assertEqual((self.token_file.read_bytes(), self.mode(self.token_file)), old)

    def test_a_write_that_fails_removes_what_was_written_and_the_entry_goes(self):
        self.write_selection(OTHER, OLD)
        real = carry.atomic_write

        def fail_on_the_configuration(path, content, *, mode):
            if Path(path).name == carry.CONFIG:
                raise OSError(errno.EIO, "injected")
            return real(path, content, mode=mode)
        with mock.patch.object(carry, "atomic_write", fail_on_the_configuration):
            answer, errors = self.named()
        self.assertEqual((answer, errors.strip()), (True, carry.TELEGRAM_CARRY_LOST))
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual([path.name for path in self.folder.iterdir()], [])

    def test_a_private_folder_others_can_read_carries_nothing_and_the_entry_goes(self):
        self.folder.parent.mkdir()
        self.folder.parent.chmod(0o755)
        self.refused()

    def test_a_selection_that_cannot_be_written_keeps_the_entry_for_the_next_start(self):
        self.source.unlink()
        self.write_selection(OTHER, OLD)
        with mock.patch.object(carry, "atomic_write", side_effect=OSError(errno.ENOSPC, "injected")):
            answer, errors = self.run_over()
        self.assertEqual((answer, errors.splitlines()), (True, [carry.TELEGRAM_CARRY_UNNAMED, carry.TELEGRAM_CARRY_FAILED]))
        self.assertEqual(self.entries(), [OTHER, OLD])

    def test_a_fingerprint_that_does_not_match_removes_the_written_files(self):
        self.write_selection(OTHER, OLD)
        real = carry._fingerprint
        with mock.patch.object(carry, "_fingerprint", side_effect=[real(carry._validated(self.payload)), "0" * 64]):
            answer, errors = self.named()
        self.assertEqual((answer, errors.strip()), (True, carry.TELEGRAM_CARRY_LOST))
        self.assertEqual(self.entries(), [OTHER])
        self.assertEqual([path.name for path in self.folder.iterdir()], [])

    def test_a_configuration_the_extension_would_refuse_is_not_carried(self):
        base = config_value(self.token_file)
        cases = {
            "incomplete": {key: value for key, value in base.items() if key != "activation_at"},
            "unknown key": {**base, "extra": 1},
            "not a canonical installation": {**base, "expected_installation_id": "AAAAAAAA-1111-4111-8111-111111111111"},
            "an origin with a path": {**base, "dashboard_origin": "http://127.0.0.1:1071/x"},
            "an enabled gateway without producers": {**base, "program_gateway": {"enabled": True, "socket_path": SOCKET}},
            "a topic outside a supergroup": {**base, "chats": {**base["chats"],
                                                               "signoffs": {"chat_id": -1001000000001, "type": "group",
                                                                            "message_thread_id": 1002}}},
            "an agent on a chat that has none": {**base, "chats": {**base["chats"],
                                                                   "urgent": {**base["chats"]["urgent"],
                                                                              "agent_id": AGENT}}},
            "an activation before the first year": {**base, "activation_at": "0001-01-01T00:00:00+14:00"},
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                self.put(self.source, json.dumps(value, indent=2) + "\n")
                self.refused()

    def test_a_file_that_is_no_configuration_is_not_carried(self):
        for text in ("", "{not json", "[" * 60000):
            with self.subTest(text=text[:9]):
                self.put(self.source, text)
                self.refused()
        self.source.unlink()
        self.source.mkdir()
        self.refused()

    def test_a_duplicate_key_is_refused_as_the_extension_refuses_it(self):
        text = json.dumps(config_value(self.token_file), indent=2)
        self.put(self.source, text[:-2] + ', "version": 1}')
        self.refused()

    def test_the_token_must_belong_to_the_expected_bot(self):
        self.put(self.token_file, token_text(333333333))
        self.refused()

    def test_a_token_file_that_is_not_private_is_not_read(self):
        self.token_file.chmod(0o644)
        self.refused()

    def test_a_named_configuration_that_is_not_private_is_not_read(self):
        self.source.chmod(0o644)
        self.refused()

    def test_a_selection_that_cannot_be_read_carries_nothing_and_says_nothing(self):
        self.write_selection(OTHER, OLD)
        self.selection.write_text("{not json")
        self.assertEqual(self.named(), (False, ""))
        self.assertEqual(self.selection.read_text(), "{not json")
        self.assertFalse(self.folder.exists())


class LockTest(Base):
    def test_nothing_is_written_while_the_bridge_holds_its_poller_lock(self):
        import fcntl
        self.write_selection(OTHER, OLD)
        lock = self.put(self.lock_path(), b"")
        before = self.tree()
        descriptor = os.open(lock, os.O_RDWR)
        self.addCleanup(lambda: os.close(descriptor) if descriptor is not None else None)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        answer, errors = self.named()
        self.assertEqual((answer, errors.strip()), (True, carry.TELEGRAM_CARRY_RUNNING))
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.folder.exists())
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
        descriptor = None
        self.assertEqual(self.named(), (True, ""))
        self.assertEqual(self.entries(), [OTHER])
        self.assertTrue((self.folder / "config.json").is_file())

    def test_a_lock_file_no_poller_holds_does_not_stop_it(self):
        self.write_selection(OTHER, OLD)
        self.put(self.lock_path(), b"")
        self.assertEqual(self.named(), (True, ""))
        self.assertEqual(self.entries(), [OTHER])


class ServiceStartTest(Base):
    """The service's start runs Telegram's carry-over only while the selection names the old factory: its old configuration is
    named outside the instance, so no old file of the instance says an installation needs it."""

    def start(self):
        from qorqut.service.main import carry_over_converted
        with mock.patch.object(carry, "carry_over") as called:
            carry_over_converted(mock.Mock(instance_root=self.instance), None)
        return called

    def test_the_old_entry_alone_calls_it(self):
        self.write_selection(OTHER, OLD)
        called = self.start()
        called.assert_called_once_with(self.instance)

    def test_no_entry_that_stops_the_service_is_left(self):
        # The service reads the selection right after its carry-overs and does not start with the old entry in it.
        from qorqut.installation import extensions_configuration
        from qorqut.service.main import carry_over_converted
        for name, text in (("never set up", None), ("not finished", '{"version": 1}'), ("not readable", "{not json")):
            with self.subTest(name=name):
                self.source.unlink(missing_ok=True)
                if text is not None:
                    self.put(self.source, text)
                self.write_selection(OLD)
                errors = io.StringIO()
                with redirect_stderr(errors):
                    carry_over_converted(mock.Mock(instance_root=self.instance), None)
                self.assertEqual(extensions_configuration(self.selection)["extensions"], [])
                self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())

    def test_nothing_names_telegram_and_nothing_is_called(self):
        self.write_selection(OTHER)
        called = self.start()
        called.assert_not_called()

    def test_a_named_configuration_with_no_old_entry_is_not_called(self):
        # The disconnected case: the environment still names the old file, but nothing selects Telegram any more.
        self.write_selection(OTHER)
        with mock.patch.dict(os.environ, {carry.CONFIG_ENV: str(self.source)}):
            called = self.start()
        called.assert_not_called()


class OutputTest(Base):
    def assertQuiet(self, text):
        self.assertNotIn(token_text(), text)
        self.assertNotIn(token_text(444444444), text)
        for number in (str(CHAT), *(str(thread) for thread in THREADS), str(BOT), str(OWNER)):
            self.assertNotIn(number, text)
        self.assertNotIn(str(self.instance), text)
        self.assertNotIn(str(self.source), text)
        self.assertNotIn("/", text)
        self.assertNotIn("config.json", text)
        self.assertNotIn("bot.token", text)

    def test_no_line_names_the_token_a_chat_or_a_path(self):
        self.write_selection(OTHER, OLD)
        kept = self.source.read_bytes()
        self.source.unlink()
        _, unnamed = self.run_over()                      # nothing named
        self.put(self.source, kept)
        self.folder.mkdir(mode=0o700, parents=True)
        self.put(self.folder / "config.json", "{}")
        self.write_selection(OTHER, OLD)
        _, conflict = self.named()                        # a different set-up
        (self.folder / "config.json").unlink()
        self.folder.rmdir()
        self.put(self.source, "{not json")
        self.write_selection(OTHER, OLD)
        _, failed = self.named()                          # a configuration that cannot be read
        for text in (unnamed, conflict, failed):
            self.assertNotEqual(text, "")
            self.assertQuiet(text)

    def test_the_fixed_lines_are_the_ones_the_start_looks_for(self):
        # Both lines name the conversion of the tables before the set-up, which is not possible without it.
        from qorqut.composition import retired_storage
        convert_first = ("To use Telegram, first convert its tables: stop Qorqbot, run python -m "
                         "qorqut.migration.telegram_tables inspect and then the same with apply (the guide "
                         "TELEGRAM-OWNER-BRIDGE.md has the full command). Then start Qorqbot and ask Ordubashy to set Telegram "
                         "up.")
        self.assertIn(retired_storage.adoption("telegram"), convert_first)
        self.assertEqual(carry.TELEGRAM_CARRY_UNNAMED,
                         "Telegram was selected but its old configuration file was not named; nothing was carried and "
                         "Telegram is off. " + convert_first)
        self.assertEqual(carry.TELEGRAM_CARRY_CONFLICT,
                         "a different Telegram set-up is already there; nothing was carried")
        self.assertEqual(carry.TELEGRAM_CARRY_LOST,
                         "Telegram's old set-up (its bot, owner and chats) could not be read or saved, so it was not carried "
                         "over and Telegram is off. The old files are unchanged. " + convert_first)
        self.assertNotIn("/", carry.TELEGRAM_CARRY_FAILED + carry.TELEGRAM_CARRY_RUNNING)


class PinTest(unittest.TestCase):
    """The copied fingerprint (and the copied validation it reads) is the extension's own on the same data."""

    def extension(self):
        from qorqut_telegram import config as extension
        return extension

    def test_the_copied_fingerprint_is_the_extensions_own(self):
        extension = self.extension()
        for value in (config_value(Path("/x/bot-token")), whole_chat_value(Path("/x/bot-token"))):
            with self.subTest(chats=value["chats"]):
                self.assertEqual(carry._fingerprint(carry._validated(value)),
                                 extension.parse_config(value, require_complete=True).binding_fingerprint())

    def test_the_copied_fingerprint_does_not_change_when_only_the_activation_does(self):
        first = config_value(Path("/x/bot-token"))
        second = {**first, "activation_at": "2026-02-02T02:02:02+02:00", "enabled": False, "bot_token_file": "/y/token"}
        self.assertEqual(carry._fingerprint(carry._validated(first)), carry._fingerprint(carry._validated(second)))

    def test_the_copied_validation_refuses_what_the_extension_refuses(self):
        from qorqut_operations.contracts import DomainError
        extension = self.extension()
        base = config_value(Path("/x/bot-token"))
        cases = [
            {key: value for key, value in base.items() if key != "activation_at"},
            {**base, "extra": 1},
            {**base, "expected_installation_id": "AAAAAAAA-1111-4111-8111-111111111111"},
            {**base, "dashboard_origin": "http://127.0.0.1:1071/x"},
            {**base, "program_gateway": {"enabled": True, "socket_path": SOCKET}},
            {**base, "chats": {**base["chats"], "urgent": {**base["chats"]["urgent"], "agent_id": AGENT}}},
            {**base, "enabled": "yes"},
            {**base, "version": 2},
        ]
        for value in cases:
            with self.subTest(value=value):
                self.assertIsNone(carry._validated(value))
                with self.assertRaises(DomainError):
                    extension.parse_config(value, require_complete=True)


if __name__ == "__main__":
    unittest.main()