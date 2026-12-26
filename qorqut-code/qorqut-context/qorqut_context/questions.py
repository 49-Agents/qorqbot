from .schema import RECORD_KINDS, encode, ensure, links, utf8


def question(body, related=None):
    utf8(body, "question text")
    return {"text": body, "related": links(
        [] if related is None else related, ("event", *RECORD_KINDS), "question related must be a list of references",
        "A question reference requires exactly kind event/node/edge/note and id")}


def entries(values, limit=None):
    ensure(isinstance(values, list), "Question output must be a list")
    result = []
    for item in values:
        ensure(isinstance(item, dict) and set(item) == {"text", "related"},
               "A question requires exactly text and related")
        result.append(question(item["text"], item["related"]))
    ensure(limit is None or len(encode(result)) <= limit, "Question output exceeds the configured byte limit")
    return result
