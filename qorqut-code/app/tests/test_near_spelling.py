"""Words spelled alike are offered when a search found nothing; ordinary words and unlike names are not."""

import unicodedata
import unittest

from qorqut_operations.near_spelling import near_spellings, stands


def offered(query, *texts):
    answer = near_spellings(query, enumerate(texts))
    return [(word["written"], word["in"]) for word in answer["words"]] if answer else []


class NearSpellingTests(unittest.TestCase):
    def test_other_spellings_of_a_name_are_found(self):
        for asked, written in (("Cagla", "Çağla"), ("Sahin", "Şahin"), ("Jemil", "Cəmil"), ("Orhan", "Orxan"), ("Katya", "Катя"),
                               ("Yuriy", "Юрий"), ("Mohamad", "Muhammed"), ("Kareem", "Kerim"), ("Gonzales", "González"),
                               ("Steven", "Stephen"), ("Kathryn", "Catherine"), ("Jana", "Яна"), ("Wellignton", "Wellington")):
            with self.subTest(asked=asked):
                self.assertEqual(offered(asked, "Rent and deposit", f"Call with {written} about the plan"), [(written, [1])])

    def test_the_start_of_a_name_is_enough_when_only_its_accents_differ(self):
        self.assertEqual(offered("Isk", "Call İskəndər"), [("İskəndər", [0])])

    def test_four_letters_may_differ_by_a_step_in_an_abbreviation_or_with_the_same_consonants(self):
        self.assertEqual(offered("norf", "Film about the NORT study"), [("NORT", [0])])
        self.assertEqual(offered("norf", "Film with Nort", "The ENOR study"), [])
        self.assertEqual(offered("Olka", "Lunch with Olik", "Lunch with Oslo"), [("Olik", [0])])

    def test_a_name_that_begins_with_the_sound_of_the_asked_one_is_found(self):
        self.assertEqual(offered("Alex", "Met Aleksandra", "They have aleksin at home"), [("Aleksandra", [0])])

    def test_ordinary_words_are_not_offered_for_a_name(self):
        texts = ("Please read the class notes", "Ask what they mean by the fork", "Three tiers of the goal, and their score")
        for name in ("Reid", "Klaus", "Fabrice", "Thierry", "Giulia", "Sakura"):
            with self.subTest(name=name):
                self.assertEqual(offered(name, *texts), [])
        self.assertEqual(offered("calender", "Put it in the calendar"), [("calendar", [0])])

    def test_the_closest_word_comes_first_and_equal_words_keep_the_order_of_the_records(self):
        self.assertEqual([word for word, _ in offered("Karin", "Met Karim", "Met Carin", "Met Karen")], ["Carin", "Karim", "Karen"])
        self.assertEqual([word for word, _ in offered("Karin", "Met Karen", "Met Karim")], ["Karen", "Karim"])

    def test_two_words_of_one_record_do_not_share_its_place(self):
        first, second = near_spellings("Chagri Demyr", [({"id": "a"}, "Call Çağrı Demir")])["words"]
        self.assertEqual((first["in"], second["in"]), ([{"id": "a"}], [{"id": "a"}]))
        self.assertIsNot(first["in"][0], second["in"][0])

    def test_nothing_is_said_of_a_word_that_stands_there_or_of_a_number(self):
        self.assertIsNone(near_spellings("mail A113", enumerate(["Mail review", "Room A112", "Main hall"])))
        self.assertTrue(stands("mail", "Mail review"))
        self.assertFalse(stands("mail", "Fastmail"))

    def test_separate_accents_and_unknown_scripts(self):
        self.assertEqual(offered("Cagla", unicodedata.normalize("NFD", "with Çağla")), [("Çağla", [0])])
        for asked in ("会议", "سلام", "שלום", "ь", "Q", "", "..."):
            with self.subTest(asked=asked):
                self.assertEqual(offered(asked, "合同 書", "محمد كتاب", "ספר", "a c", "", None), [])


if __name__ == "__main__":
    unittest.main()
