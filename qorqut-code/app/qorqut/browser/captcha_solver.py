import json, re, time
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from qorqut_operations.contracts import DomainError

KEY, PROVIDER = "CAPTCHA_SOLVER_API_KEY", "CAPTCHA_SOLVER_PROVIDER"
SERVICES = {"anticaptcha": "https://api.anti-captcha.com"}
SOLVE_LIMIT = 120  # seconds for one captcha
POLL = 3
REQUEST_LIMIT = 15  # seconds for one call
REASONS = {
    "captcha_solver_key_refused": "The captcha solver refused the key saved in Settings (CAPTCHA_SOLVER_API_KEY).",
    "captcha_solver_no_balance": "The captcha solver account has no money left.",
    "captcha_solver_unsolved": "The captcha solver could not solve this captcha.",
    "captcha_solver_unsupported": "The captcha solver does not solve this kind of captcha.",
    "captcha_solver_timeout": "The captcha solver did not answer in time.",
    "captcha_solver_unreachable": "The captcha solver could not be reached.",
    "captcha_solver_no_key": "No captcha solver key is saved in Settings (CAPTCHA_SOLVER_API_KEY).",
    "captcha_solver_unknown": "The captcha solver named in Settings (CAPTCHA_SOLVER_PROVIDER) is not one Qorqbot can use; "
                              "only anticaptcha is.",
}
ERRORS = {f"ERROR_{name}": f"captcha_solver_{reason}" for reason, names in {
    "key_refused": ("KEY_DOES_NOT_EXIST", "ACCOUNT_SUSPENDED", "IP_NOT_ALLOWED", "IP_BLOCKED"),
    "no_balance": ("ZERO_BALANCE",),
    "unsolved": ("CAPTCHA_UNSOLVABLE", "RECAPTCHA_TIMEOUT", "NO_SLOT_AVAILABLE", "FAILED_LOADING_WIDGET",
                 "RECAPTCHA_INVALID_SITEKEY", "RECAPTCHA_INVALID_DOMAIN", "TOKEN_EXPIRED"),
    "unsupported": ("TASK_NOT_SUPPORTED",),
}.items() for name in names}


def failure(reason):
    code = "captcha_solver_" + reason
    return DomainError(code, REASONS[code])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_arguments, **_options):
        return None


def _post(url, body, timeout):
    # The body carries the owner's key: it must not pass through a proxy of the environment or follow a redirect.
    request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        return json.loads(response.read(65536))


def task(kind, url, sitekey, *, invisible=False, enterprise=False, action=None, cdata=None):
    hidden = {"isInvisible": True if invisible else None}
    if kind == "recaptcha_v3":
        name, details = "RecaptchaV3", {"minScore": 0.7, "isEnterprise": bool(enterprise), "pageAction": action or None}
    elif kind == "turnstile":
        name, details = "Turnstile", {"action": action or None, "turnstileCData": cdata or None}
    elif kind == "hcaptcha":
        name, details = "HCaptcha", hidden
    elif kind == "recaptcha":
        name, details = ("RecaptchaV2Enterprise", {}) if enterprise else ("RecaptchaV2", hidden)
    else:
        raise failure("unsupported")
    return {"websiteURL": url, "websiteKey": sitekey, "type": name + "TaskProxyless",
            **{field: value for field, value in details.items() if value is not None}}


def solve(described, *, key, provider=None, wait=SOLVE_LIMIT, post=None, clock=time.monotonic, sleep=time.sleep):
    """``(token, cost or None)``. No failure may quote the service or an exception, which could carry the key; only an error
    code in capital letters is named, which no key is."""
    if not key:
        raise failure("no_key")
    base = SERVICES.get((provider or "anticaptcha").strip().lower())
    if base is None:
        raise failure("unknown")
    deadline = clock() + wait

    def remaining():
        left = deadline - clock()
        if left <= 0:
            raise failure("timeout")
        return min(REQUEST_LIMIT, left)

    def ask(method, **body):
        timeout = remaining()
        try:
            reply = (post or _post)(f"{base}/{method}", {"clientKey": key, **body}, timeout)
        except Exception:
            raise failure("unreachable") from None
        if not isinstance(reply, dict):
            raise failure("unreachable")
        if reply.get("errorId"):
            code = reply.get("errorCode")
            code = code if isinstance(code, str) and re.fullmatch("[A-Z][A-Z_]{2,59}", code) else "ERROR_UNKNOWN"
            if code in ERRORS:
                raise DomainError(ERRORS[code], REASONS[ERRORS[code]])
            raise DomainError("captcha_solver_error", f"The captcha solver answered with an error ({code}).")
        return reply

    number = ask("createTask", task=described).get("taskId")
    if isinstance(number, bool) or not isinstance(number, (int, str)) or not number:
        raise failure("unreachable")
    while True:
        remaining()
        sleep(POLL)
        reply = ask("getTaskResult", taskId=number)
        if reply.get("status") != "ready":
            continue
        solution = reply.get("solution") if isinstance(reply.get("solution"), dict) else {}
        token = solution.get("gRecaptchaResponse") or solution.get("token")
        if not isinstance(token, str) or not token:
            raise failure("unsolved")
        cost = str(reply.get("cost", ""))
        return token, float(cost) if re.fullmatch(r"\d{1,6}(\.\d{1,8})?", cost) else None
