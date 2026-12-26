"""The differences between two answers of a read (``transport.differences``): applied by a small reader, they lead to exactly the later
answer."""
import json
import unittest

from qorqut_operations.contracts import canonical_hash

from qorqut.transport.differences import Answer

KEYS = {"items": "id"}


def applied(held, message, keys=KEYS):
    """What a reader does with a message: ``held`` is its answer, or None. The reference for the dashboard's own."""
    if "full" in message:
        return message["full"]
    result = {name: value for name, value in held.items() if name not in message.get("unset", ())}
    result.update(message["set"])
    for name, change in message["lists"].items():
        items = {item[keys[name]]: item for item in (*held[name], *change["items"])}
        result[name] = [items[one] for one in change.get("order", [item[keys[name]] for item in held[name]])]
    return result


def item(name, text="as it was, and long enough that a difference is worth it", **more):
    return {"id": name, "text": text, **more}


class DifferenceTests(unittest.TestCase):
    def test_a_list_of_changes_leads_to_each_full_answer(self):
        one, two, three, four = (item(name) for name in "abcd")
        steps = {
            "nothing": {"items": [one, two, three], "count": 3, "note": "n"},
            "added": {"items": [four, one, two, three], "count": 4, "note": "n"},
            "changed": {"items": [four, one, {**two, "text": "new ü \u2028"}, three], "count": 4, "note": "n"},
            "removed": {"items": [four, one, three], "count": 3, "note": "n"},
            "reordered": {"items": [three, four, one], "count": 3, "note": "n"},
            "a null": {"items": [three, four, one], "count": None, "note": "n"},
            "a field gone": {"items": [three, four, one], "count": None},
            "a list without ids": {"items": [three, {"text": "x"}, one], "count": None},
            "the same id twice": {"items": [three, three, one], "count": None},
            "ids again": {"items": [three, four, one], "count": None},
            "no items": {"items": [], "count": 0},
            "a list gone": {"count": 0}}
        held = sent = None
        for name, data in steps.items():
            with self.subTest(name):
                answer = Answer(data, KEYS)
                message = json.loads(answer.since(sent))
                self.assertEqual((message["base"], message["tag"]), (sent and sent.tag, answer.sent.tag))
                held, sent = applied(held, message), answer.sent
                self.assertEqual(held, data)

    def test_only_what_changed_is_sent_and_the_whole_answer_when_that_is_more_than_half(self):
        items = [item(str(number)) for number in range(10)]
        before = Answer({"items": items, "count": 10}, KEYS)
        after = Answer({"items": [*items[1:], item("new")], "count": 10}, KEYS)
        message = json.loads(after.since(before.sent))
        self.assertEqual(message["set"], {})
        self.assertEqual(message["lists"], {"items": {"items": [item("new")], "order": [*map(str, range(1, 10)), "new"]}})
        other = Answer({"items": [item(str(number), "another text for each of them") for number in range(10)], "count": 10}, KEYS)
        self.assertIn("full", json.loads(other.since(before.sent)))

    def test_the_tag_is_that_of_the_content(self):
        data = {"b": [item("a", more={"z": 1.5, "a": None})], "items": [item("b"), item("ü")], "a": (True, "\u2028")}
        self.assertEqual(Answer(data, KEYS).sent.tag, canonical_hash(data))
        self.assertEqual(Answer({"a": 1, "items": []}, KEYS).sent.tag, Answer({"items": [], "a": 1}, {}).sent.tag)
        self.assertNotEqual(Answer({"items": [item("a"), item("b")]}, KEYS).sent.tag,
                            Answer({"items": [item("b"), item("a")]}, KEYS).sent.tag)


if __name__ == "__main__":
    unittest.main()
