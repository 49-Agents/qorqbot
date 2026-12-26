import re

from qorqut_operations.passages import excerpt

QUOTE_WIDTH = 60  # characters of the sentence quoted

# Look-behinds and a look-ahead that mark "always"/"never" as telling what did or does happen.
_OF_A_FACT = "".join(rf"(?<!{word} )" for word in (
    r"\bi", r"\bit", r"\bhe", r"\bshe", r"\bthey", r"\bwho", r"\bwhich", r"\bthat", r"\bthis", r"\bwas", r"\bwere", r"\bhas",
    r"\bhave", r"\bhad", r"'ve", r"\bit is", r"\bit's"))
_HAPPENED = (r"(?! (?:mind|been|did|was|were|had|got|saw|seen|heard|sent|said|told|knew|thought|came|made|gave|took|ran|left|"
             r"found|went|\w*[^e\W]ed|\w*[^s\W]s)\b)")
# Only words that say "also the next time"; a needless question costs more than a missed doubtful rule.
_RULES = re.compile("|".join((
    # The leading look-ahead keeps the other checks from running at every character.
    r"(?=always\b)" + _OF_A_FACT + r"(?<!\bas )(?<!\bnot )(?<!almost )(?<!nearly )\balways\b" + _HAPPENED,
    r"(?=never\b)" + _OF_A_FACT + r"(?<!\bis )(?<!\bare )\bnever\b" + _HAPPENED,
    r"\bi (?:always|never) (?:want|wanna|need|prefer)\b",
    r"\bfrom (?:now|here|then) on(?:wards?)?\b",
    r"\bhenceforth\b",
    r"(?<!is )(?<!are )(?<!be )(?<!it )\bgoing forward\b",
    r"\bin (?:the )?future(?=[,.!]|$)",
    r"\bfor (?:the )?future(?=[,.!:]|$)",
    r"\bfor future reference\b",
    r"\b(?:by default|as a (?:general )?rule|(?:new|standing) rule|make (?:it|this|that) a rule)\b",
    r"\b(?:assume|apply|follow|remember) (?:this|that) (?:as a )?rule\b",
    r"\b(?:every|each) time (?:you|i|we|someone|there)\b",
    r"\bwhenever (?:you|i|we|someone|there)\b",
    r"\b(?:don't|dont|do not) ever\b",
    r"(?:^|[.!?]\s*)ever[.!]",
    r"\b(?:don't|dont|do not|stop) (?:ask|asking|bother|bothering) me\b",
    r"\b(?:don't|dont|do not|stop) (?:talk|talking|message|messaging|ping|pinging|write|writing|text|texting) (?:to )?me "
    r"(?:in|on|by|via)\b",
    r"\bi (?:don't|dont|do not) (?:want|need) to be (?:asked|told|bothered|reported|notified|reminded|shown|pinged|sent|"
    r"messaged|disturbed)\b",
    r"(?<!why )(?<!did )(?<!didn't )(?<!don't )(?<!not )(?<!you )(?<!to )\bstop "
    r"(?:mentioning|asking|sending|adding|using|saying|putting|writing|reporting|reminding|showing|pinging)\b",
    r"(?:^|[.!?;:,]\s*|\bplease )no more\b(?! than\b)",
    r"\b(?:unless|until) [^.!?]{0,30}\b(?:say|says|tell|tells)\b[^.!?]{0,10}\botherwise\b",
    r"\b(?:no exceptions|under no circumstances)\b",
)), re.IGNORECASE)
# These hold a sentence to the one case ("for now" does not).
_THIS_ONCE = re.compile(r"\b(?:this time|just once|this once|only today|just today|today only|for today)\b", re.IGNORECASE)
# A question tells no rule unless it asks for something.
_ASKS_FOR = re.compile(r"\b(?:please|can you|could you|will you|would you)\b", re.IGNORECASE)
# Not the owner's own words: pasted text, quoted lines, the Telegram bridge's headers and a shared audio file's transcript
# (a voice note is the owner speaking).
_NOT_OWN = re.compile(
    r'<pasted_content id="([0-9a-fA-F]+)">.*?</pasted_content id="\1">'
    r"|^[ \t]*>[^\n]*"
    r"|^\[(?:In reply to|Request|Telegram message)\b[^\n]*"
    r"|^\[Audio file saved\b(?:(?!^\[Voice note).)*",
    re.DOTALL | re.MULTILINE)


def line(texts):
    words = quoted(texts)
    if words is None:
        return {}
    return {"lasting_rule": f'Lasting rule? The owner wrote "{words}". File it (preference_set, or a Project or Task decision) '
                            "and send its clause and kind with rule: {id}, or with rule: {one_time: true} if it is for this case "
                            "only."}


def filed(uow, identity):
    return uow.connection.execute(
        "SELECT 1 FROM timeline_entries WHERE id=:id AND kind='decision' AND action='add' UNION ALL "
        "SELECT 1 FROM signoffs WHERE id=:id AND operation_name IN ('preference_set','timeline_file')",
        {"id": identity}).fetchone() is not None


def quoted(texts):
    for text in texts:
        own = _NOT_OWN.sub("\n", text).replace("\u2019", "'")
        before = ""
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", own):
            found = _RULES.search(sentence)
            if (found and not _THIS_ONCE.search(sentence)
                    and (not sentence.rstrip().endswith("?") or _ASKS_FOR.search(sentence))):
                # A sentence of a word or two ("Ever.") needs the one before it.
                passage = sentence if len(sentence) > QUOTE_WIDTH // 4 else f"{before} {sentence}"[-QUOTE_WIDTH:].strip()
                return excerpt(passage, [found.group().strip(" .!?;:,").casefold()], QUOTE_WIDTH)
            before = sentence
    return None
