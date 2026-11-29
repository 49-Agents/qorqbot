"""Saved website sign-ins (``qorqut.saved_sign_ins``): the site rule, the matching rule, and the private store on a real
temporary folder."""

import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import unittest

from qorqut_operations.contracts import DomainError

from qorqut import saved_sign_ins
from qorqut.saved_sign_ins import Store, matches, normalize_site

CANARY = "Canary-pw-7f3a9c!"


class SiteTest(unittest.TestCase):
    def test_a_bare_host_or_a_pasted_address_becomes_the_lowercase_host(self):
        for given, site in (("google.com", "google.com"), ("Google.COM", "google.com"), ("  google.com  ", "google.com"),
                            ("https://accounts.google.com/signin/v2?continue=x#y", "accounts.google.com"),
                            ("www.example.com:8443/login", "example.com"), ("http://Example.org", "example.org"),
                            ("the-internet.herokuapp.com/login", "the-internet.herokuapp.com"), ("bücher.de", "xn--bcher-kva.de"),
                            ("google.com.", "google.com")):
            with self.subTest(given):
                self.assertEqual(normalize_site(given), site)

    def test_anything_that_is_not_a_host_with_a_dot_is_refused_without_echoing_it(self):
        for given in ("", "   ", "localhost", "com", "ftp://example.com", "javascript:alert(1)", "a b.com", "user:pw@example.com",
                      "-bad.com", "bad-.com", "exa_mple.com", "x" * 301, "exa\nmple.com", None, 42):
            with self.subTest(given):
                with self.assertRaises(DomainError) as refused:
                    normalize_site(given)
                self.assertEqual(refused.exception.code, "validation_error")
                self.assertEqual(refused.exception.message, saved_sign_ins.ENTER_SITE)


class MatchTest(unittest.TestCase):
    def test_the_site_and_its_subdomains_over_https_match(self):
        for url in ("https://google.com/", "https://accounts.google.com/v3/signin", "https://a.b.google.com",
                    "https://ACCOUNTS.Google.com/x", "https://google.com:8443/login"):
            with self.subTest(url):
                self.assertTrue(matches("google.com", url))

    def test_look_alikes_plain_http_and_other_schemes_never_match(self):
        for url in ("https://evilgoogle.com/", "https://google.com.evil.com/", "https://accounts.google.com.evil.com/",
                    "https://google.co/", "https://oogle.com/", "http://google.com/", "http://accounts.google.com/",
                    "https://google.com@evil.com/", "javascript:https://google.com", "file:///google.com", "", None,
                    "data:text/html,https://google.com"):
            with self.subTest(url):
                self.assertFalse(matches("google.com", url))

    def test_a_subdomain_site_does_not_match_its_parent(self):
        self.assertFalse(matches("accounts.google.com", "https://google.com/"))
        self.assertTrue(matches("accounts.google.com", "https://accounts.google.com/"))


class StoreCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.instance = Path(os.path.realpath(folder.name))
        self.store = Store(self.instance)

    def files(self):
        return sorted(self.store.path.glob("*.json"))


class StoreTest(StoreCase):
    def test_nothing_is_created_until_the_first_save(self):
        self.assertEqual(self.store.entries(), ([], 0))
        self.assertFalse((self.instance / "private").exists())

    def test_a_saved_entry_is_one_private_file_in_private_folders(self):
        saved = self.store.save(site="https://accounts.google.com/x", username="ada@example.com", password=CANARY)
        self.assertEqual(set(saved), {"id", "site", "username", "created_at", "updated_at"})
        self.assertEqual((saved["site"], saved["username"]), ("accounts.google.com", "ada@example.com"))
        for directory in (self.instance / "private", self.store.path):
            self.assertEqual(stat.S_IMODE(os.lstat(directory).st_mode), 0o700)
        [path] = self.files()
        self.assertEqual(path.name, saved["id"] + ".json")
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)
        stored = json.loads(path.read_text())
        self.assertEqual(stored, {"version": 1, "id": saved["id"], "site": "accounts.google.com", "username": "ada@example.com",
                                  "password": CANARY, "created_at": saved["created_at"], "updated_at": saved["updated_at"]})
        self.assertEqual([name for name in os.listdir(self.store.path)], [path.name])     # no temporary file is left

    def test_the_owner_view_never_carries_a_password(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        view = saved_sign_ins.owner_view(self.instance)
        self.assertNotIn(CANARY, json.dumps(view))
        self.assertEqual([item["username"] for item in view["sign_ins"]], ["ada@example.com"])
        self.assertEqual(view["unreadable"], 0)

    def test_an_edit_without_a_password_keeps_the_saved_one_and_with_one_replaces_it(self):
        saved = self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        for empty in (None, ""):
            changed = self.store.save(site="google.com", username="ada.l@example.com", password=empty, entry_id=saved["id"])
            self.assertEqual(changed["created_at"], saved["created_at"])
        [entry], _ = self.store.entries()
        self.assertEqual((entry["username"], entry["password"]), ("ada.l@example.com", CANARY))
        self.store.save(site="google.com", username="ada.l@example.com", password="new-secret", entry_id=saved["id"])
        self.assertEqual(self.store.entries()[0][0]["password"], "new-secret")
        self.assertEqual(len(self.files()), 1)

    def test_one_site_and_username_is_saved_once(self):
        self.store.save(site="google.com", username="Ada@Example.com", password=CANARY)
        with self.assertRaises(DomainError) as refused:
            self.store.save(site="www.google.com", username="ada@example.com", password="other")
        self.assertEqual(set(refused.exception.field_errors), {"username"})
        self.store.save(site="google.com", username="grace@example.com", password="other")   # another account is fine
        self.assertEqual(len(self.files()), 2)

    def test_a_new_entry_needs_a_password_and_every_field_is_checked_without_echoing_it(self):
        bad = [dict(username="ada", password=None), dict(username="ada", password=""),
               dict(username="ada", password=CANARY + "\n"), dict(username="ada", password="x" * 1025),
               dict(username="", password=CANARY), dict(username="a\nb", password=CANARY), dict(username="a" * 321, password=CANARY)]
        for fields in bad:
            with self.subTest(fields=list(fields)):
                with self.assertRaises(DomainError) as refused:
                    self.store.save(site="google.com", **fields)
                self.assertEqual(refused.exception.code, "validation_error")
                self.assertNotIn(CANARY, json.dumps(refused.exception.to_dict()))
        self.assertEqual(self.files(), [])
        saved = self.store.save(site="google.com", username="a" * 320, password="p" * 1024)   # the limits themselves are fine
        self.assertEqual(len(saved["username"]), 320)

    def test_editing_or_deleting_an_unknown_entry_is_not_found(self):
        for entry_id in ("0" * 32, "../../etc/passwd", "", None):
            with self.subTest(entry_id):
                with self.assertRaises(DomainError) as refused:
                    self.store.delete(entry_id)
                self.assertEqual(refused.exception.code, "not_found")
        with self.assertRaises(DomainError) as refused:
            self.store.save(site="google.com", username="ada", password="x", entry_id="f" * 32)
        self.assertEqual(refused.exception.code, "not_found")

    def test_delete_removes_the_file(self):
        saved = self.store.save(site="google.com", username="ada", password=CANARY)
        self.assertEqual(self.store.delete(saved["id"]), {"deleted": saved["id"]})
        self.assertEqual(self.files(), [])
        self.assertEqual(self.store.entries(), ([], 0))


class UnreadableTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.kept = self.store.save(site="google.com", username="ada", password=CANARY)
        self.other = self.store.save(site="example.com", username="grace", password="second")
        self.path = self.store.path / (self.other["id"] + ".json")

    def assert_only_the_first_is_read(self):
        with self.assertLogs(saved_sign_ins.logger, logging.WARNING) as logged:
            entries, unreadable = self.store.entries()
        self.assertEqual(([entry["id"] for entry in entries], unreadable), ([self.kept["id"]], 1))
        self.assertNotIn("second", "\n".join(logged.output))
        self.assertNotIn(CANARY, "\n".join(logged.output))

    def test_a_symlink_is_refused_even_to_a_valid_entry(self):
        target = self.instance / "elsewhere.json"
        target.write_bytes(self.path.read_bytes())
        os.chmod(target, 0o600)
        self.path.unlink()
        self.path.symlink_to(target)
        self.assert_only_the_first_is_read()

    def test_bad_json_a_wrong_shape_and_an_oversize_file_are_refused(self):
        good = json.loads(self.path.read_text())
        for content in (b"{not json", b"[]", json.dumps({**good, "extra": 1}).encode(), json.dumps({**good, "version": 2}).encode(),
                        json.dumps({**good, "id": "0" * 32}).encode(), json.dumps({**good, "site": "Example.COM"}).encode(),
                        json.dumps({**good, "password": 5}).encode(), b" " * (saved_sign_ins.FILE_LIMIT + 1)):
            with self.subTest(content=content[:30]):
                self.path.write_bytes(content)
                os.chmod(self.path, 0o600)
                self.assert_only_the_first_is_read()

    def test_a_file_others_can_read_is_refused(self):
        os.chmod(self.path, 0o644)
        self.assert_only_the_first_is_read()

    def test_a_folder_others_can_read_or_a_symlinked_folder_refuses_the_whole_store(self):
        os.chmod(self.store.path, 0o755)
        with self.assertRaises(DomainError) as refused:
            self.store.entries()
        self.assertEqual(refused.exception.code, "invalid_configuration")
        self.assertIsNone(refused.exception.__cause__)
        os.chmod(self.store.path, 0o700)
        moved = self.instance / "moved"
        os.rename(self.store.path, moved)
        os.symlink(moved, self.store.path)
        with self.assertRaises(DomainError):
            self.store.entries()
        with self.assertRaises(DomainError):
            self.store.save(site="google.com", username="new", password="x")


class ForPageTest(StoreCase):
    def test_the_one_entry_for_the_page_is_found_and_look_alikes_find_nothing(self):
        saved = self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        entry, candidates = self.store.for_page("https://accounts.google.com/signin")
        self.assertEqual((entry["id"], len(candidates)), (saved["id"], 1))
        for url in ("https://evilgoogle.com/", "https://google.com.evil.com/", "http://accounts.google.com/"):
            self.assertEqual(self.store.for_page(url), (None, []))

    def test_several_accounts_need_the_username_to_pick_one(self):
        ada = self.store.save(site="google.com", username="ada@example.com", password="one")
        grace = self.store.save(site="google.com", username="grace@example.com", password="two")
        entry, candidates = self.store.for_page("https://accounts.google.com/")
        self.assertIsNone(entry)
        self.assertEqual(len(candidates), 2)
        self.assertEqual(self.store.for_page("https://accounts.google.com/", "Grace@Example.com")[0]["id"], grace["id"])
        self.assertEqual(self.store.for_page("https://accounts.google.com/", " ada@example.com ")[0]["id"], ada["id"])
        self.assertIsNone(self.store.for_page("https://accounts.google.com/", "nobody@example.com")[0])

    def test_of_the_same_username_the_most_specific_site_wins(self):
        self.store.save(site="google.com", username="ada", password="parent")
        child = self.store.save(site="accounts.google.com", username="ada", password="child")
        self.assertEqual(self.store.for_page("https://accounts.google.com/")[0]["id"], child["id"])
        self.assertEqual(self.store.for_page("https://mail.google.com/")[0]["password"], "parent")


if __name__ == "__main__":
    unittest.main()
