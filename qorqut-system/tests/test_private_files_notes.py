"""The answers the Windows layer gives about an access list, from a list built here by hand.

Every case builds the note the layer's checks read, so it runs wherever the module imports; the one case that needs a
real file's own access list is in ``test_windows_private_files.py`` and runs on Windows.

The list forms covered: a null list (everyone, full access), an empty one (nobody), an entry that could not be read, an
entry of a type this version does not parse, an object entry whose identifier follows the optional type names, and a
deny entry, which never grants anything.
"""

from __future__ import annotations

import ctypes
import os
import struct
import tempfile
import unittest
from unittest import mock

from qorqut_system import private_files_windows as windows

USER = "S-1-5-21-1"
EVERYONE = "S-1-1-0"
SYSTEM = windows.SYSTEM_SID
ADMINISTRATORS = windows.ADMINISTRATORS_SID
CREATOR_OWNER = windows.CREATOR_OWNER_SID

FULL = 0x1F01FF
READ = 0x1
WRITE = 0x2


def identifier(authority, *parts):
    """The bytes of a security identifier, as the system lays one out in an access entry."""
    data = bytes([1, len(parts)]) + int(authority).to_bytes(6, "big")
    for part in parts:
        data += int(part).to_bytes(4, "little")
    return data


def identifier_text(pointer):
    """The text of an identifier, read from its own bytes; what the system's own conversion answers."""
    address = pointer.value if isinstance(pointer, ctypes.c_void_p) else pointer
    head = ctypes.string_at(address, 8)
    parts = [int.from_bytes(ctypes.string_at(address + 8 + 4 * index, 4), "little") for index in range(head[1])]
    return "S-1-%d%s" % (int.from_bytes(head[2:8], "big"), "".join("-%d" % part for part in parts))


def entry(ace_type, mask, sid, *, object_flags=0, type_names=b""):
    """One access entry in the layout the system keeps: its header, its rights, and then its identifier."""
    body = struct.pack("<I", mask)
    if ace_type in (windows._ALLOWED_OBJECT_ACE, windows._DENIED_OBJECT_ACE):
        body += struct.pack("<I", object_flags) + type_names
    body += sid
    return ctypes.create_string_buffer(struct.pack("<BBH", ace_type, 0, 4 + len(body)) + body)


def pointer_of(buffer):
    return ctypes.cast(buffer, ctypes.c_void_p).value


class AccessEntryTests(unittest.TestCase):
    """One entry of a list, read exactly or refused."""

    def setUp(self):
        patcher = mock.patch.object(windows, "_sid_text", side_effect=identifier_text)
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, buffer):
        return windows._ace(pointer_of(buffer))

    def test_a_simple_allow_entry_names_its_identifier_and_grants_its_rights(self):
        self.assertEqual(self.read(entry(windows._ALLOWED_ACE, FULL, identifier(5, 21, 1))), (USER, FULL, True))

    def test_a_simple_deny_entry_never_grants(self):
        self.assertEqual(self.read(entry(windows._DENIED_ACE, FULL, identifier(1, 0))), (EVERYONE, FULL, False))

    def test_an_object_entry_is_read_after_the_type_names_it_holds(self):
        self.assertEqual(self.read(entry(windows._ALLOWED_OBJECT_ACE, WRITE, identifier(5, 21, 9),
                                         object_flags=windows._OBJECT_TYPE_PRESENT | windows._INHERITED_OBJECT_TYPE_PRESENT,
                                         type_names=b"\0" * 32)),
                         ("S-1-5-21-9", WRITE, True))
        self.assertEqual(self.read(entry(windows._DENIED_OBJECT_ACE, FULL, identifier(1, 0),
                                         object_flags=windows._OBJECT_TYPE_PRESENT, type_names=b"\1" * 16)),
                         (EVERYONE, FULL, False))

    def test_an_entry_of_a_type_this_version_does_not_parse_raises(self):
        with self.assertRaises(ValueError):
            self.read(entry(0x11, READ, identifier(1, 0)))     # a mandatory label: a rule about integrity, not access

    def test_an_entry_too_short_for_its_own_form_raises(self):
        with self.assertRaises(ValueError):
            self.read(entry(windows._ALLOWED_OBJECT_ACE, READ, b"",
                            object_flags=windows._OBJECT_TYPE_PRESENT, type_names=b"\0" * 16))

    def test_an_identifier_that_cannot_be_read_raises(self):
        with mock.patch.object(windows, "_sid_text", side_effect=OSError("the identifier cannot be converted")):
            with self.assertRaises(OSError):
                self.read(entry(windows._ALLOWED_ACE, READ, identifier(1, 0)))


class NoteTests(unittest.TestCase):
    """What the checks answer from a note, built here as the layer builds it."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="qorqut-notes-")
        self.addCleanup(os.rmdir, self.folder)
        self.stat = os.stat(self.folder)
        patcher = mock.patch.object(windows, "_user_sid", return_value=USER)
        patcher.start()
        self.addCleanup(patcher.stop)

    def note(self, entries=(), *, owner=USER, null=False, complete=True):
        return windows._Noted(self.stat, {"owner": owner, "protected": True, "null": null,
                                          "complete": complete, "entries": list(entries)})

    def test_a_null_list_lets_everyone_in_so_it_is_neither_private_nor_writable_by_nobody_else(self):
        note = self.note(null=True)
        self.assertFalse(windows.is_private(note))
        self.assertFalse(windows.is_private_and_mine(note))
        self.assertFalse(windows.is_owner_only_writable(note))
        self.assertTrue(windows.is_mine(note))

    def test_an_empty_list_lets_nobody_in_so_it_is_private(self):
        note = self.note()
        self.assertTrue(windows.is_private(note))
        self.assertTrue(windows.is_private_and_mine(note))
        self.assertTrue(windows.is_owner_only_writable(note))

    def test_a_list_that_could_not_be_read_in_full_proves_nothing(self):
        note = self.note([(USER, FULL, True)], complete=False)
        self.assertFalse(windows.is_private(note))
        self.assertFalse(windows.is_private_and_mine(note))
        self.assertFalse(windows.is_owner_only_writable(note))

    def test_a_plain_stat_carries_no_rules_so_it_is_neither_private_nor_mine(self):
        self.assertFalse(windows.is_private(self.stat))
        self.assertFalse(windows.is_mine(self.stat))
        self.assertFalse(windows.is_private_and_mine(self.stat))
        self.assertFalse(windows.is_owner_only_writable(self.stat))

    def test_an_owner_that_was_not_read_is_not_mine(self):
        self.assertFalse(windows.is_mine(self.note(owner=None)))
        self.assertFalse(windows.is_owner_only_writable(self.note(owner=None)))

    def test_a_deny_entry_never_makes_a_file_less_private(self):
        note = self.note([(USER, FULL, True), (EVERYONE, FULL, False)])
        self.assertTrue(windows.is_private(note))
        self.assertTrue(windows.is_owner_only_writable(note))

    def test_a_file_another_account_may_only_read_is_not_private_but_is_writable_by_nobody_else(self):
        note = self.note([(USER, FULL, True), (EVERYONE, READ, True)])
        self.assertFalse(windows.is_private(note))
        self.assertFalse(windows.is_private_and_mine(note))
        self.assertTrue(windows.is_owner_only_writable(note))

    def test_a_file_another_account_may_write_is_not_writable_by_nobody_else(self):
        for rights in (WRITE, FULL, windows._DELETE, windows._WRITE_DAC, windows._GENERIC_WRITE, windows._GENERIC_ALL):
            with self.subTest(rights=rights):
                note = self.note([(USER, FULL, True), (EVERYONE, rights, True)])
                self.assertFalse(windows.is_owner_only_writable(note))

    def test_a_rule_for_the_creator_owner_is_this_users_own_rule(self):
        # A profile folder that hands its rules down writes this rule; it names the file's owner, which is this user.
        note = self.note([(USER, FULL, True), (CREATOR_OWNER, FULL, True)])
        self.assertTrue(windows.is_owner_only_writable(note))

    def test_the_system_account_and_the_administrators_may_write_and_it_stays_private(self):
        note = self.note([(USER, FULL, True), (SYSTEM, FULL, True), (ADMINISTRATORS, FULL, True)])
        self.assertTrue(windows.is_private(note))
        self.assertTrue(windows.is_owner_only_writable(note))