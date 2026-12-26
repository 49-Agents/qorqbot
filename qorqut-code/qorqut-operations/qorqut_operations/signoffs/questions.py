"""The questionnaire, version 2 of an input form: up to ten questions that the owner answers together."""

from jsonschema import Draft202012Validator

from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import canonical_bytes
from qorqut_operations.errors import require

TEXT = {"type": "string", "minLength": 1, "maxLength": 8000, "pattern": r"\S"}
TITLE = {**TEXT, "maxLength": 200}
IDENTIFIER = {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,40}$"}
MAXIMUM_CHOICES = 26
CHOICE = schema({"id": IDENTIFIER, "label": {"type": "string", "maxLength": 80, "pattern": r"^\S+(?:\s+\S+)?$"}, "explanation": TEXT},
                ("id", "label", "explanation"))
QUESTION = schema({"id": IDENTIFIER, "prompt": TITLE, "explanation": TEXT, "selection_mode": {"enum": ["none", "single", "multiple"]},
                   "required": {"type": "boolean"}, "notes_required": {"type": "boolean"},
                   "choices": {"type": "array", "items": CHOICE, "maxItems": MAXIMUM_CHOICES}}, ("id", "prompt", "selection_mode"))
FORM = schema({"schema_version": {"type": "integer", "const": 2}, "kind": {"const": "question"}, "title": TITLE, "explanation": TEXT,
               "response_policy": {"const": "owner_only"},
               "questions": {"type": "array", "items": QUESTION, "minItems": 1, "maxItems": 10}},
              ("schema_version", "kind", "title", "explanation", "questions"))
ANSWER = schema({"question_id": IDENTIFIER,
                 "selected_choices": {"type": "array", "items": IDENTIFIER, "uniqueItems": True, "maxItems": MAXIMUM_CHOICES},
                 "notes": {"type": "string", "maxLength": 8000}, "not_now": {"type": "boolean"}},
                ("question_id", "selected_choices", "notes"))
_FORM, _ANSWER = Draft202012Validator(FORM), Draft202012Validator(ANSWER)
MAX_BYTES = 65536


def is_questionnaire(form):
    return isinstance(form, dict) and form.get("schema_version") == 2


def unique_ids(items):
    return len({item["id"] for item in items}) == len(items)


def validate_form(form):
    """The form as it is stored, with every default filled in."""
    require(_FORM.is_valid(form), "Invalid version-2 question form")
    asked = [{"required": True, "notes_required": False, "choices": [], **question} for question in form["questions"]]
    for index, question in enumerate(asked):
        require(unique_ids(asked[:index + 1]), "Question IDs must be unique")
        choices = question["choices"]
        require(unique_ids(choices), "Choice IDs must be unique within each question")
        require(not choices if question["selection_mode"] == "none" else len(choices) >= 2, "Question selection mode and choices disagree")
    result = {**form, "response_policy": "owner_only", "questions": asked}
    require(len(canonical_bytes(result)) <= MAX_BYTES, "Question form must fit within 64 KiB")
    return result


def _fault(question, answer, written):
    selected = answer["selected_choices"]
    filled = bool(written or selected)
    if answer.get("not_now"):
        return "Not now cannot be combined with an answer." if filled else None
    if {*selected} - {choice["id"] for choice in question["choices"]} or question["selection_mode"] == "single" and len(selected) > 1:
        return "Select only choices belonging to this question."
    if question["required"] and not filled:
        return "Choose an option or write an answer."
    return "A written answer is required." if filled and question["notes_required"] and not written else None


def validate_answers(form, answers):
    """The answers as they are stored, in the order of the questions. ``form`` is a validated one."""
    questions, given = form["questions"], {}
    require(isinstance(answers, list) and len(answers) == len(questions),
            "Supply one answer for every question, including optional questions")
    for answer in answers:
        require(_ANSWER.is_valid(answer), "Each answer needs a question ID, unique choice IDs and notes of at most 8000 characters")
        require(answer["question_id"] not in given, "Question answers must not be repeated")
        given[answer["question_id"]] = answer
    require(given.keys() == {question["id"] for question in questions}, "Answer only the questions in this Signoff")
    errors, result = {}, []
    for question in questions:
        answer = given[question["id"]]
        notes, selected, written = answer["notes"], sorted(answer["selected_choices"]), answer["notes"].strip()
        if fault := _fault(question, answer, written):
            errors[question["id"]] = fault
        if answer.get("not_now"):
            notes, status = "", "not_now"
        else:
            status = "answered" if written or selected else "skipped"
        result.append({"question_id": question["id"], "selected_choices": selected, "notes": notes, "status": status})
    require(not errors, "Complete the required answers before submitting", details={"field_errors": errors})
    require(sum(len(answer["notes"]) for answer in result) <= 32000 and len(canonical_bytes(result)) <= MAX_BYTES,
            "Combined answers must contain at most 32000 characters of notes and fit within 64 KiB")
    return result


def answer_messages(form, answers):
    """One text for the conversation per question, of validated answers."""
    messages = []
    for question, answer in zip(form["questions"], answers):
        parts = {"skipped": ["Not answered (optional)."], "not_now": ["Not now."]}.get(answer["status"])
        if parts is None:
            labels = ", ".join(choice["label"] for choice in question["choices"] if choice["id"] in answer["selected_choices"])
            parts = [labels and "Selected: " + labels, answer["notes"] if answer["notes"].strip() else ""]
        messages.append("\n\n".join(filter(None, [question["prompt"], *parts])))
    return messages
