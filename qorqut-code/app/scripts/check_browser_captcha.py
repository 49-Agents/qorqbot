"""Argv: chrome port, web port, solver port, runtime dir. Set XDG_RUNTIME_DIR to a short private folder."""
import http.server
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from qorqut.bootstrap import browser
from qorqut.browser import captcha, captcha_solver, idle_tabs

CHROME, WEB, SOLVER, RUNTIME = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4])
ENDPOINT = f"http://127.0.0.1:{CHROME}"
SITE, VENDOR = f"http://127.0.0.1:{WEB}", f"http://localhost:{WEB}"
GOOD_KEY, BROKE_KEY = "check-solver-key-0001", "check-solver-key-broke"
SITEKEY, V3KEY, TURNSTILE = "6Lcheck-site-key", "6Lcheck-v3-key", "0x4AAAAAAAcheck0123"

# A trusted click ticks the box only in mode=pass; mode=puzzle stands for a picture puzzle opening instead.
CHECKBOX = """<!doctype html><meta charset=utf-8><body style="margin:0;font:14px sans-serif">
<div id="{id}" role="checkbox" aria-checked="false" style="position:absolute;left:14px;top:25px;width:24px;height:24px;border:2px solid #888"></div>
<span style="position:absolute;left:52px;top:30px">I am human</span><script>
const box = document.getElementById('{id}');
box.addEventListener('click', (event) => {{
  if (!event.isTrusted || !/mode=pass/.test(location.href)) return;
  box.setAttribute('aria-checked', 'true');
  parent.postMessage({{captcha: '{kind}', token: 'CLICK-{kind}'}}, '*');
}});</script>"""
# Cloudflare draws its checkbox in a closed shadow tree.
HIDDEN_CHECKBOX = """<!doctype html><meta charset=utf-8><body style="margin:0"><div id="h"></div><script>
const root = document.getElementById('h').attachShadow({mode: 'closed'});
root.innerHTML = '<div id="c" style="position:absolute;left:16px;top:19px;width:24px;height:24px;border:2px solid #888"></div>';
root.getElementById('c').addEventListener('click', (event) => {
  if (!event.isTrusted || !/mode=pass/.test(location.href)) return;
  parent.postMessage({captcha: 'turnstile', token: 'CLICK-turnstile'}, '*');
});</script>"""

HEAD = """<!doctype html><meta charset=utf-8><title>{title}</title><body style="margin:0"><script>
window.results = {{callbacks: []}};
function onCaptcha(token) {{ results.callbacks.push(token); }}
addEventListener('message', (event) => {{
  if (!event.data || !event.data.captcha) return;
  const field = document.querySelector('[name="{field}"]');
  if (field) field.value = event.data.token;
  onCaptcha(event.data.token);
  {then}
}});
function read() {{ return JSON.stringify({{...results, fields: Object.fromEntries([...document.querySelectorAll('[name$="-response"]')].map(f => [f.name, f.value])),
  hcaptcha: (document.querySelector('iframe') || document.body).getAttribute('data-hcaptcha-response'),
  response: [window.grecaptcha, window.hcaptcha, window.turnstile].map(w => w && w.getResponse ? w.getResponse() : null).find(Boolean) || null, path: location.pathname}}); }}
</script><h1>{title}</h1>"""


def _head(title, field="none", then=""):
    return HEAD.format(title=title, field=field, then=then)


def recaptcha(mode, *, declared=True, enterprise=False):
    frame = f"{VENDOR}/recaptcha/{'enterprise' if enterprise else 'api2'}/anchor?ar=1&k={SITEKEY}&size=normal&mode={mode}"
    holder, script = f'<div class="g-recaptcha" data-sitekey="{SITEKEY}" data-callback="onCaptcha"', ""
    if not declared:
        holder = '<div id="w"'
        script = ("<script>window.grecaptcha = {getResponse: () => ''}; window.___grecaptcha_cfg = {clients: {0: {aa: {bb: "
                  "{sitekey: '%s', callback: (token) => results.callbacks.push('registered:' + token)}}, other: document.body}}};"
                  "</script>") % SITEKEY
    return (_head("recaptcha " + mode, "g-recaptcha-response") + script
            + f'<form onsubmit="return false">{holder} style="margin:20px 0 0 40px"><div><iframe src="{frame}" '
              'style="border:0;width:304px;height:78px"></iframe></div>'
              '<textarea name="g-recaptcha-response" style="display:none"></textarea></div></form>')


def hcaptcha(mode):
    frame = (f"{VENDOR}/captcha/v1/0abc/static/hcaptcha.html?mode={mode}"
             f"#frame=checkbox&id=0x&host=127.0.0.1&sitekey={SITEKEY}&theme=light")
    fields = "".join(f'<textarea name="{name}-response" style="display:none"></textarea>' for name in ("h-captcha", "g-recaptcha"))
    return (_head("hcaptcha " + mode, "h-captcha-response") + "<script>window.hcaptcha = {getResponse: () => ''};</script>"
            + f'<form><div class="h-captcha" data-sitekey="{SITEKEY}" data-callback="onCaptcha" style="margin:30px">'
              f'<iframe src="{frame}" style="border:0;width:303px;height:78px"></iframe>{fields}</div></form>')


def turnstile(mode, *, title="turnstile", extra="", then=""):
    frame = f"{VENDOR}/cdn-cgi/challenge-platform/h/b/turnstile/if/ov2/av0/rcv/0/x1/{TURNSTILE}/light/normal/auto/?mode={mode}"
    return (_head(title, "cf-turnstile-response", then) + extra
            + f'<form><div class="cf-turnstile" data-sitekey="{TURNSTILE}" data-callback="onCaptcha" data-action="login" '
              'style="margin:25px"><div id="sh"></div><input type="hidden" name="cf-turnstile-response"></div></form><script>'
              f"document.getElementById('sh').attachShadow({{mode: 'closed'}}).innerHTML = '<iframe src=\"{frame}\" "
              "style=\"border:0;width:300px;height:65px\"></iframe>';</script>")


def cloudflare(mode):
    if mode == "auto":
        return (_head("Just a moment...") + "<script>window._cf_chl_opt = {cType: 'non-interactive'}; "
                "setTimeout(() => location.replace('/site/plain'), 1500);</script>")
    return turnstile("pass" if mode == "pass" else "puzzle", title="Just a moment...",
                     extra="<script>window._cf_chl_opt = {cType: 'managed'};</script>", then="location.replace('/site/plain');")


def _framed(title, above, source, margin, below=""):
    return (_head(title) + above + f'<iframe{source} style="margin-left:{margin}px;border:0;width:500px;height:260px"></iframe>'
            + below)


V3 = (_head("v3") + f'<script src="/recaptcha/api.js?render={V3KEY}"></script>'
      f"<button id=\"send\" onclick=\"grecaptcha.execute('{V3KEY}', {{action: 'apply'}}).then(onCaptcha)\">Send</button>"
      f'<iframe src="{VENDOR}/recaptcha/api2/anchor?ar=1&k={V3KEY}&size=invisible" '
      'style="position:fixed;right:0;bottom:0;border:0;width:256px;height:60px"></iframe>')
V3_API = "window.grecaptcha = {ready: (run) => run(), execute: (key, options) => Promise.resolve('PAGE-TOKEN')};"

PAGES = {
    **{f"/recaptcha/{api}/anchor": CHECKBOX.format(id="recaptcha-anchor", kind="recaptcha") for api in ("api2", "enterprise")},
    "/captcha/v1/0abc/static/hcaptcha.html": CHECKBOX.format(id="checkbox", kind="hcaptcha"),
    "/site/recaptcha-pass": recaptcha("pass"),
    "/site/recaptcha-puzzle": recaptcha("puzzle"),
    "/site/recaptcha-enterprise": recaptcha("puzzle", enterprise=True),
    "/site/recaptcha-registered": recaptcha("puzzle", declared=False),
    **{f"/site/{build.__name__}-{mode}": build(mode) for build in (hcaptcha, turnstile) for mode in ("pass", "puzzle")},
    **{f"/site/cloudflare-{mode}": cloudflare(mode) for mode in ("pass", "auto", "refuse")},
    "/site/v3": V3,
    # Far down, in a same-site frame: the click must add the frame's place to the widget's place.
    "/site/deep": _framed("deep", '<div style="height:2600px">far above</div>',
                          f' id="form" src="{SITE}/site/recaptcha-pass"', 120, '<div style="height:900px"></div>'),
    "/site/embedded": _framed("embedded", '<div style="height:70px">a shop</div>',
                              f' src="{VENDOR}/site/recaptcha-pass"', 90),
    "/site/plain": "<!doctype html><title>plain</title><h1>plain</h1><script>window.results = {callbacks: []}; "
                   "function read() { return JSON.stringify({...results, path: location.pathname}); }</script>",
}


class _Quiet(http.server.BaseHTTPRequestHandler):
    def reply(self, status, header, value, data):
        self.send_response(status)
        self.send_header(header, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class Pages(_Quiet):
    def do_GET(self):
        path = urlsplit(self.path).path
        kind = "text/html; charset=utf-8"
        if path == "/recaptcha/api.js":
            body, kind = V3_API, "text/javascript"
        elif "/cdn-cgi/challenge-platform/" in path:
            body = HIDDEN_CHECKBOX
        else:
            body = PAGES.get(path)
        self.reply(200 if body else 404, "Content-Type", kind, (body or "").encode())


class Solver(_Quiet):
    tasks, asked, bodies = [], {}, []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Solver.bodies.append((self.path, body))
        if body.get("clientKey") == BROKE_KEY:
            reply = {"errorId": 1, "errorCode": "ERROR_ZERO_BALANCE", "errorDescription": "Account has zero balance"}
        elif body.get("clientKey") != GOOD_KEY:
            reply = {"errorId": 1, "errorCode": "ERROR_KEY_DOES_NOT_EXIST",
                     "errorDescription": "Account authorization key not found"}
        elif self.path == "/createTask":
            Solver.tasks.append(body["task"])
            reply = {"errorId": 0, "taskId": len(Solver.tasks)}
        else:
            number = body["taskId"]
            Solver.asked[number] = Solver.asked.get(number, 0) + 1
            name = "token" if Solver.tasks[number - 1]["type"].startswith("Turnstile") else "gRecaptchaResponse"
            reply = ({"errorId": 0, "status": "processing"} if Solver.asked[number] < 2 else
                     {"errorId": 0, "status": "ready", "cost": "0.00095", "solution": {name: f"SOLVER-TOKEN-{number}"}})
        data = json.dumps(reply).encode()
        self.reply(200, "Content-Length", str(len(data)), data)


def _local():
    return build_opener(ProxyHandler({}))


def to_stand_in(url, body, timeout):
    assert url.startswith("https://api.anti-captcha.com/"), url
    request = Request(f"http://127.0.0.1:{SOLVER}/" + url.rsplit("/", 1)[1], data=json.dumps(body).encode(), method="POST")
    with _local().open(request, timeout=timeout) as response:
        return json.loads(response.read())


failures, said = [], []


def check(what, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {what}" + (f"  ({detail})" if detail else ""))
    if not ok:
        failures.append(what)


def main():
    for handler, port in ((Pages, WEB), (Solver, SOLVER)):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    captcha_solver._post = to_stand_in
    captcha_solver.POLL = 0.3
    scratch = Path(tempfile.mkdtemp(prefix="captcha-check-"))
    target = (ENDPOINT, browser.runtime_executable(str(RUNTIME)))

    def installation(name, key):
        root = scratch / name
        root.mkdir()
        if key:
            (root / ".env").write_text(f'{captcha_solver.KEY}="{key}"\n{captcha_solver.PROVIDER}=anticaptcha\n')
        return SimpleNamespace(root=root, paths=SimpleNamespace(runtime=root / "runtime"))

    runtimes = [installation(name, key) for name, key in
                (("with-key", GOOD_KEY), ("without-key", None), ("broke", BROKE_KEY))]
    with_key, without_key, broke = runtimes
    for runtime in runtimes:
        runtime.paths.runtime.mkdir()
    counter, opened = iter(range(1000)), []

    def drive(where, *command):
        workspace, pinned = where
        return browser.run(workspace, list(command), target=target, capture=True, pinned=pinned)

    def session(page=None, *, pinned=True):
        where = scratch / f"agent-{next(counter)}", pinned
        if page:
            code, out, errors = drive(where, "goto", SITE + page)
            assert code == 0, out + errors
        opened.append(where)
        return where

    def tidy():
        """With about seven sessions attached, pages with cross-site frames time out, so sessions and tabs are closed."""
        while opened:
            where = opened.pop()
            bound = idle_tabs.note_use(browser.session_name(where[0], ENDPOINT))
            drive(where, "detach")
            if bound:
                try:
                    _local().open(f"{ENDPOINT}/json/close/{bound}", timeout=5).read()
                except OSError:     # an unpinned session may have taken over another session's closed tab
                    pass

    def run_captcha(where, runtime=with_key):
        workspace, pinned = where
        started = time.monotonic()
        code, out, errors = captcha.runner(runtime, "check-agent")(workspace, ["captcha"], target=target, capture=True,
                                                                   pinned=pinned)
        said.append(out + errors)
        return {**json.loads(out), "code": code, "seconds": round(time.monotonic() - started, 1)}

    def read(where):
        value = json.loads(drive(where, "eval", "() => read()")[1].strip().splitlines()[-1])
        return json.loads(value) if isinstance(value, str) else value

    def expect(what, result, page, *, status, method=None, kind=None, **page_facts):
        facts = {name: page.get(name) for name in page_facts}
        by = f" by {result.get('method')}" if result.get("method") else ""
        check(f"{what}: {result['captcha']}{by} in {result['seconds']} s",
              result["captcha"] == status and result.get("method") == method and (kind is None or result.get("type") == kind)
              and facts == page_facts and result["code"] == (0 if status == "solved" else 1), f"{result} {facts}")

    def attempt(path):
        tab = session(path)
        result, page = run_captcha(tab), read(tab)
        return result, page, f"SOLVER-TOKEN-{len(Solver.tasks)}"

    def task_check(what, ok):
        check(what, ok, str(Solver.tasks[-1]))

    for kind in ("recaptcha", "hcaptcha", "turnstile"):
        name, token = kind + "-pass", "CLICK-" + kind
        tab = session("/site/" + name)
        before = len(Solver.tasks)
        expect(f"{name}: the checkbox is clicked, the solver is not asked", run_captcha(tab), read(tab), status="solved",
               method="click", kind=kind, callbacks=[token])
        check(f"{name}: no solver task", len(Solver.tasks) == before)
        if kind == "recaptcha":
            expect("the same page again: already answered, nothing clicked", run_captcha(tab), read(tab), status="solved",
                   method="already", callbacks=[token])
        tidy()
    result, page, token = attempt("/site/recaptcha-puzzle?visitor=jane@example.com")
    expect("recaptcha-puzzle: solver, field and declared callback", result, page, status="solved", method="solver",
           kind="recaptcha", callbacks=[token], fields={"g-recaptcha-response": token})
    task_check("the solver got the type, the site key and the address without its query",
               Solver.tasks[-1] == {"type": "RecaptchaV2TaskProxyless", "websiteURL": SITE + "/site/recaptcha-puzzle",
                                    "websiteKey": SITEKEY})
    tidy()
    result, page, _ = attempt("/site/recaptcha-enterprise")
    expect("recaptcha-enterprise: solver", result, page, status="solved", method="solver")
    check("an enterprise widget is sent as the enterprise task",
          Solver.tasks[-1]["type"] == "RecaptchaV2EnterpriseTaskProxyless")
    tidy()
    result, page, token = attempt("/site/recaptcha-registered")
    expect("recaptcha-registered: the callback given to render() is found and getResponse answers", result, page,
           status="solved", method="solver", callbacks=["registered:" + token], response=token)
    tidy()
    result, page, token = attempt("/site/hcaptcha-puzzle")
    expect("hcaptcha-puzzle: solver, both fields, the frame's attribute, the callback", result, page, status="solved",
           method="solver", kind="hcaptcha", callbacks=[token],
           fields={"h-captcha-response": token, "g-recaptcha-response": token}, hcaptcha=token, response=token)
    task_check("hcaptcha task",
               Solver.tasks[-1]["type"] == "HCaptchaTaskProxyless" and Solver.tasks[-1]["websiteKey"] == SITEKEY)
    tidy()
    result, page, token = attempt("/site/turnstile-puzzle")
    expect("turnstile-puzzle (frame in a closed shadow tree): solver, field, callback", result, page, status="solved",
           method="solver", kind="turnstile", callbacks=[token], fields={"cf-turnstile-response": token})
    task_check("turnstile task carries the site key from the frame's address and the page's action",
               Solver.tasks[-1] == {"type": "TurnstileTaskProxyless", "websiteURL": SITE + "/site/turnstile-puzzle",
                                    "websiteKey": TURNSTILE, "action": "login"})
    tidy()
    tab = session("/site/deep")
    result = run_captcha(tab)
    out = drive(tab, "eval", "() => document.getElementById('form').contentWindow.read() + ' ' + (scrollY > 1500)")[1]
    check("deep: a widget far down, in a frame of the same site, is scrolled to and clicked: "
          f"{result['captcha']} by {result.get('method')}",
          result.get("method") == "click" and "CLICK-recaptcha" in out and "true" in out, f"{result} {out[-200:]}")
    tidy()
    result = run_captcha(session("/site/embedded"))
    check(f"embedded: a widget inside a frame of another site is clicked: {result['captcha']} by {result.get('method')}",
          result["captcha"] == "solved" and result.get("method") == "click", str(result))
    tidy()
    tab = session("/site/v3")
    expect("v3 before the page asked for a score: come again", run_captcha(tab), read(tab), status="again",
           kind="recaptcha_v3", callbacks=[])
    drive(tab, "click", "#send")
    result = run_captcha(tab)
    token = f"SOLVER-TOKEN-{len(Solver.tasks)}"
    for _ in range(2):
        drive(tab, "click", "#send")
    time.sleep(0.3)
    expect("v3 after it asked: the next request gets the solver's answer, once", result, read(tab), status="solved",
           method="solver", callbacks=["PAGE-TOKEN", token, "PAGE-TOKEN"])
    task = Solver.tasks[-1]
    task_check("v3 task carries the action the page used",
               task.get("pageAction") == "apply" and task["websiteKey"] == V3KEY and task["type"] == "RecaptchaV3TaskProxyless")
    tidy()
    for mode, wanted, method in (("pass", "solved", "click"), ("auto", "solved", "waited"), ("refuse", "failed", "click")):
        tidy()
        tab = session("/site/cloudflare-" + mode)
        before = len(Solver.tasks)
        result = run_captcha(tab)
        path = read(tab)["path"]
        check(f"cloudflare-{mode}: {result['captcha']} by {result.get('method')} in {result['seconds']} s, no solver",
              result["captcha"] == wanted and result.get("method") == method and len(Solver.tasks) == before
              and (path == "/site/plain") == (wanted == "solved"), f"{result} {path}")
    tidy()
    tab = session("/site/plain")
    expect("a page without a captcha", run_captcha(tab), read(tab), status="not_found", callbacks=[])
    result = run_captcha(session())
    check("a session without a tab is told to open one, and no tab is opened for it",
          result["captcha"] == "not_found" and "no tab" in result["next"], str(result))
    tidy()
    tab = session("/site/recaptcha-pass")
    expect("no key saved: the click still works", run_captcha(tab, without_key), read(tab), status="solved", method="click",
           callbacks=["CLICK-recaptcha"])
    tidy()
    result = run_captcha(session("/site/recaptcha-puzzle"), without_key)
    check("no key saved: the solver step fails in words that name the setting",
          result["captcha"] == "failed" and captcha_solver.KEY in result["reason"]
          and result["reason"].startswith("Clicking the checkbox did not pass it.") and result["next"] == captcha.ASK_OWNER,
          str(result))
    tidy()
    result = run_captcha(session("/site/hcaptcha-puzzle"), broke)
    check("an empty solver account is reported as that",
          result["captcha"] == "failed" and "no money" in result["reason"], str(result))
    tidy()
    first, second = session("/site/recaptcha-pass"), session("/site/hcaptcha-pass")
    result = run_captcha(first)
    check("pinned sessions: the command acts on its own agent's tab only",
          result.get("type") == "recaptcha" and read(first)["callbacks"] == ["CLICK-recaptcha"]
          and read(second)["callbacks"] == [], str(result))
    own = session("/site/turnstile-pass", pinned=False)
    expect("an unpinned session's tab is found the same way", run_captcha(own), read(own), status="solved", method="click",
           callbacks=["CLICK-turnstile"])
    tidy()
    entries = [json.loads(line) for line in (with_key.paths.runtime / captcha.LOG).read_text().splitlines()]
    check(f"every attempt is in the log ({len(entries)} lines) with host, type, method, outcome and duration",
          all({"at", "agent", "captcha", "seconds"} <= set(entry) for entry in entries)
          and any(entry.get("method") == "solver" and entry.get("cost") == 0.00095 and entry["host"] == "127.0.0.1"
                  for entry in entries))
    everything = "".join(said) + "".join(path.read_text() for runtime in runtimes for path in runtime.paths.runtime.iterdir())
    check("no key and no solver token in any reply or log",
          not any(secret in everything for secret in (GOOD_KEY, BROKE_KEY, "SOLVER-TOKEN")))
    check("the address sent to the solver never carried the query",
          not any("jane" in json.dumps(body) for _, body in Solver.bodies))
    print(f"\n{len(failures)} failed" if failures else "\nAll as expected.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
