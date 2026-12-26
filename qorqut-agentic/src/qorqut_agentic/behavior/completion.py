from .instructions import extension_notes

REVIEW = "work-review"
CORRECTION_LIMIT = 2500  # characters
NOTES_SEPARATOR = "\n\n"


def review_required(*, coordinator, dirty_sequence, reviewed):
    return bool(dirty_sequence) and not coordinator and not reviewed


def closes(key, issues, reviewed):
    if key in issues:
        return False
    return not key.startswith(REVIEW) or reviewed or any(issue.startswith(REVIEW) for issue in issues)


def result(instructions, issues, saved, claimed, state, *, notes=(), rest_file=None, spilled=()):
    """``claimed`` are the host's own messages; ``notes`` and ``spilled`` are as ``extension_notes`` takes them."""
    correction = "\n".join(dict.fromkeys(claimed))[:CORRECTION_LIMIT] if claimed else None
    answer = {"state": state, "outstanding_count": len(saved), "issues": [
        {"code": issue["code"], "message": issue["message"],
         "correction_attempted": bool(saved.get(key, {}).get("claimed_at"))} for key, issue in issues.items()],
        "correction": correction}
    if notes or spilled:
        answer["correction"], rest, answer["notes_shown"] = extension_notes(
            instructions, correction, notes, CORRECTION_LIMIT, rest_file, separator=NOTES_SEPARATOR, spilled=spilled)
        if rest is not None:
            answer["correction_rest"] = {"path": rest_file, "text": rest}
    return answer
