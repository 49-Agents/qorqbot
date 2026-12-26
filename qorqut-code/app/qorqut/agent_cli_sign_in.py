from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from urllib.parse import urlsplit
import webbrowser

from qorqut import account_state
from qorqut_system import platform as _platform
from qorqut_system import private_files as _private_files
from qorqut_system import processes as _processes

PROVIDERS = ("claude", "codex")
# all times are in seconds
SIGN_IN_TIMEOUT = 600
CLI_TIMEOUT = 15
KEYCHAIN_ITEM_NOT_FOUND = 44  # exit status of `security`
CLI_STATUS_TTL = 60
CLI_STATUS_FAILURE_TTL = 300  # a failed run is the one that can sign the owner out, so it is not retried sooner
CODEX_REQUEST_TIMEOUT = 30
CODEX_START_TIMEOUT = 120
STOP_GRACE = 3
STOP_ALL_BUDGET = 4
OUTPUT_LINE_LIMIT = 4096  # bytes
OUTPUT_LIMIT = 65536  # bytes
OUTPUT_POLL = 0.2
REASON_LIMIT = 200
CODE_LIMIT = 512
CODEX_METHODS = ("browser", "device_code")
DEVICE_CODE_LIMIT = 64

# variables that sign the CLI in from the environment: answered from there, the CLI is not asked
API_KEY_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
TOKEN_VARIABLES = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
                   "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "ANTHROPIC_IDENTITY_TOKEN", "ANTHROPIC_IDENTITY_TOKEN_FILE")
BACKEND_VARIABLES = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                     "CLAUDE_CODE_USE_GATEWAY", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
                     "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE")
# these move the credential store or the server, so the default store says nothing
STORE_VARIABLES = ("CLAUDE_CODE_HOST_CREDS_FILE", "CLAUDE_CODE_HOST_AUTH_ENV_VAR", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
                   "CLAUDE_CODE_FORCE_WINDOWS_CREDMAN", "USE_STAGING_OAUTH", "USE_LOCAL_OAUTH",
                   "CLAUDE_CODE_CUSTOM_OAUTH_URL")
AUTH_OVERRIDE_VARIABLES = API_KEY_VARIABLES + TOKEN_VARIABLES + BACKEND_VARIABLES + STORE_VARIABLES

SIGN_IN_HOSTS = ("claude.ai", "claude.com", "anthropic.com")
_URL = re.compile(r"https://[^\s\"'<>\x00-\x1f\x7f-\x9f]+")
# group 1 is a terminal hyperlink's target (the CLI may print the page only there); also titles and colours
_TERMINAL_SEQUENCE = re.compile(r"\x1b\](?:8;[^;\x07\x1b]*;([^\x07\x1b]*)|[^\x07\x1b]*)(?:\x07|\x1b\\)"
                                r"|\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# must not match the CLI's usual hint "if the browser didn't open"
_BROWSER_FAILED = re.compile(r"(?:could\s*n[o']t|can\s*n[o']t|can't|unable to|failed to|did\s*n[o']t|didn't)\s+"
                             r"(?:automatically\s+)?(?:open|launch|start)\s+(?:a |an |the |your |any |default )?"
                             r"(?:web\s*)?browser|no\s+(?:web\s*)?browser", re.IGNORECASE)

_lock = threading.RLock()
_pending: dict = {}  # provider -> _Pending
_failed: dict = {}  # provider -> reason of the last failed sign-in
_cli_status_cache: dict = {}  # (path, HOME, CLAUDE_CONFIG_DIR) -> (monotonic expiry, result)
_cli_status_flight = threading.Lock()  # never two `claude auth status` at once
_completion_handler = None


class SignInError(Exception):
    """`message` is a sentence for the owner."""

    def __init__(self, message, code="validation_error"):
        super().__init__(message)
        self.message, self.code = message, code


def set_completion_handler(handler):
    """`handler(provider, switch)` runs in its own thread after a sign-in; None removes it."""
    global _completion_handler
    _completion_handler = handler


def _install():
    try:
        from qorqut import agent_cli_install
    except ModuleNotFoundError as error:
        if error.name != "qorqut.agent_cli_install":
            raise
        return None
    return agent_cli_install


def resolve_cli(provider, environ=None):
    install = _install()
    if install is not None:
        return install.resolve(provider, environ)
    path = shutil.which(provider, path=(os.environ if environ is None else environ).get("PATH"))
    return {"path": path, "source": "system", "version": None} if path else None


def install_status(provider, found=None, environ=None):
    install = _install()
    if install is not None:
        return install.status(provider, environ=environ)
    return {"phase": "ready" if found else "not_downloaded", "progress": None, "message": None,
            "version": (found or {}).get("version")}


def launch_environment(provider):
    install = _install()
    return dict(install.launch_environment(provider) or {}) if install is not None else {}


def launch_arguments(provider):
    arguments = getattr(_install(), "launch_arguments", None)
    return list(arguments(provider) or []) if arguments else []


def cli_environment(provider, environ=None):
    from qorqut.connectors import _probe_environment
    return {**_probe_environment(environ), **launch_environment(provider)}


SIGNED_OUT = {"signed_in": False, "account": None}


def _cli_path(provider, env):
    found = resolve_cli(provider, env)
    return found["path"] if found else None


def _run(run, command, env):
    try:
        return run(command, capture_output=True, text=True, timeout=CLI_TIMEOUT, stdin=subprocess.DEVNULL, env=env,
                   cwd=env.get("HOME") or "/")
    except (OSError, subprocess.SubprocessError):
        return None


def _json_object(text):
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _text(value):
    return value if isinstance(value, str) and value else None


def _signed_in(method, email=None, plan=None):
    return {"signed_in": True, "account": {"signed_in": True, "method": method, "email": email, "plan": plan}}


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return False


def _keychain_account(environ):
    name = environ.get("USER") or ""
    if not name:
        try:
            import getpass
            name = getpass.getuser()
        except Exception:
            pass
    return name if name and all(c.isalnum() or c in "._-" for c in name) else "claude-code-user"


def _credential(environ, config_dir, system, run):
    """The stored credential text; None when no store has one, False when a store cannot be read."""
    if system == "mac":  # the Keychain wins; the file is the CLI's fallback there
        suffix = ""
        if environ.get("CLAUDE_CONFIG_DIR"):
            suffix = "-" + hashlib.sha256(config_dir.encode()).hexdigest()[:8]
        done = _run(run, ["/usr/bin/security", "find-generic-password", "-a", _keychain_account(environ), "-w",
                          "-s", "Claude Code-credentials" + suffix], environ)
        if done is None or done.returncode not in (0, KEYCHAIN_ITEM_NOT_FOUND):
            return False  # a locked Keychain does not say the item is absent
        if done.returncode == 0:
            text = (done.stdout or "").strip()
            if re.fullmatch("(?:[0-9a-fA-F]{2})+", text):  # `security -w` prints non-plain values as hex
                try:
                    return bytes.fromhex(text).decode("utf-8")
                except ValueError:
                    return False
            return text
    return _read_text(Path(config_dir) / ".credentials.json")


def _stored_claude_sign_in(environ, system, run, now):
    """Signed in when the store holds an unexpired refresh token, else None (not known here)."""
    home = environ.get("HOME") or str(Path.home())
    config_dir = unicodedata.normalize("NFC", environ.get("CLAUDE_CONFIG_DIR") or str(Path(home) / ".claude"))
    oauth = (_json_object(_credential(environ, config_dir, system, run)) or {}).get("claudeAiOauth")
    if not isinstance(oauth, dict) or not _text(oauth.get("refreshToken")):
        return None
    expires = oauth.get("refreshTokenExpiresAt")  # milliseconds
    if type(expires) in (int, float) and expires <= now * 1000:
        return None
    text = (_read_text(Path(config_dir) / ".config.json")
            or _read_text(Path(environ.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json"))
    stored = (_json_object(text) or {}).get("oauthAccount")
    stored = stored if isinstance(stored, dict) else {}
    return _signed_in("claude.ai", _text(stored.get("emailAddress")), _text(oauth.get("subscriptionType")))


def _cli_claude_status(path, env, run):
    key = (path, env.get("HOME"), env.get("CLAUDE_CONFIG_DIR"))

    def remembered(stale=False):
        with _lock:
            cached = _cli_status_cache.get(key)
        return cached[1] if cached and (stale or time.monotonic() < cached[0]) else None

    if (answer := remembered()) is not None:
        return answer
    if not _cli_status_flight.acquire(blocking=False):
        return remembered(stale=True) or dict(SIGNED_OUT)
    try:
        if (answer := remembered()) is not None:
            return answer
        done = _run(run, [path, "auth", "status", "--json"], env)
        data = None if done is None else _json_object(done.stdout)
        account = None
        if data is not None:
            account = {"signed_in": data.get("loggedIn") is True, "method": _text(data.get("authMethod")),
                       "email": _text(data.get("email")), "plan": _text(data.get("subscriptionType"))}
        result = {"signed_in": bool(account and account["signed_in"]), "account": account}
        with _lock:
            ttl = CLI_STATUS_FAILURE_TTL if data is None else CLI_STATUS_TTL
            _cli_status_cache[key] = (time.monotonic() + ttl, result)
        return result
    finally:
        _cli_status_flight.release()


def claude_status(environ=None, cli_path=None, run=subprocess.run, system=None, now=None):
    env = cli_environment("claude", environ)
    for names, method in ((API_KEY_VARIABLES, "api_key"), (TOKEN_VARIABLES, "token"),
                          (BACKEND_VARIABLES, "third_party")):
        if any(map(env.get, names)):
            return _signed_in(method)
    if any(map(env.get, STORE_VARIABLES)):
        return dict(SIGNED_OUT)
    # The store first: `claude auth status` can rotate the tokens and exit without saving them, which signs the owner out.
    stored = _stored_claude_sign_in(env, system or _platform.family(), run, time.time() if now is None else now)
    if stored is not None:
        return stored
    if sign_in_state("claude")["state"] == "connecting":
        return dict(SIGNED_OUT)
    if cli_path is None:
        cli_path = _cli_path("claude", env)
    return _cli_claude_status(cli_path, env, run) if cli_path else dict(SIGNED_OUT)


def codex_status(environ=None, cli_path=None, run=subprocess.run):
    """From `codex login status`; only the method is taken, its text may name an account or part of a key."""
    env = cli_environment("codex", environ)
    if cli_path is None:
        cli_path = _cli_path("codex", env)
    done = _run(run, [cli_path, "login", "status"], env) if cli_path else None
    if done is None or done.returncode != 0:
        return dict(SIGNED_OUT)
    text = ((done.stdout or "") + (done.stderr or "")).lower()
    if "logged in" not in text or "not logged in" in text:
        return dict(SIGNED_OUT)
    return _signed_in("api_key" if "api key" in text else "chatgpt")


class _Pending:
    def __init__(self, provider):
        self.provider = provider
        # Claude: signal only the CLI, a browser it opened shares its group. Codex: the whole group.
        self.group = provider != "claude"
        self.cancelled = threading.Event()
        self.process = self.server = self.login_id = self.output = self.stdin = None
        self.page_url = self.user_code = self.method = self.previous = None
        self.accepts_code = self.code_submitted = self.switching = False
        self.env, self.started_at = {}, time.time()


def _popen(command, **options):
    return _processes.start_in_background(command, **options)


def _signal_tree(process, gentle=True, group=True):
    (_processes.terminate_process if gentle else _processes.kill_process)(process, group=group)


def _wait(process, timeout):
    try:
        process.wait(timeout=max(0.0, timeout))
    except subprocess.TimeoutExpired:
        return False
    return True


def _stop_process(process, group=True):
    if process is None or process.poll() is not None:
        return
    _signal_tree(process, group=group)
    if not _wait(process, STOP_GRACE):
        _signal_tree(process, gentle=False, group=group)
        _wait(process, STOP_GRACE)


def _iso(seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sign_in_details(provider):
    with _lock:
        pending = _pending.get(provider)
        if pending is None:
            return {"method": None, "page_url": None, "user_code": None, "accepts_code": False, "code_submitted": False,
                    "started_at": None, "expires_at": None, "switching": False, "previous_account": None}
        return {"method": pending.method, "page_url": pending.page_url, "user_code": pending.user_code,
                "accepts_code": pending.accepts_code, "code_submitted": pending.code_submitted,
                "started_at": _iso(pending.started_at), "expires_at": _iso(pending.started_at + SIGN_IN_TIMEOUT),
                "switching": pending.switching, "previous_account": pending.previous}


def default_method(provider, system=None):
    """Codex on Linux, taken to be a server, uses the device code."""
    if provider == "codex" and (system or _platform.family()) == "linux":
        return "device_code"
    return "browser"


def sign_in_state(provider):
    with _lock:
        if provider in _pending:
            return {"state": "connecting", "reason": None}
        return {"state": "failed" if provider in _failed else "idle", "reason": _failed.get(provider)}


def _finish(pending, reason=None, account=None):
    """Record the outcome unless the sign-in was replaced or cancelled; no `reason` means it completed."""
    with _lock:
        if _pending.get(pending.provider) is not pending:
            return
        del _pending[pending.provider]
        _failed.pop(pending.provider, None)
        if reason:
            _failed[pending.provider] = reason
        else:
            _cli_status_cache.clear()
    if not reason:
        _completed(pending, account)


def _current_account(env):
    try:
        status = _stored_claude_sign_in(env, _platform.family(), subprocess.run, time.time())
    except Exception:
        return None
    return {key: status["account"][key] for key in ("email", "plan")} if status else None


def _completed(pending, account):
    provider, previous, handler = pending.provider, pending.previous, _completion_handler
    if account is None and provider == "claude":
        account = _current_account(pending.env)
    email = previous and previous.get("email")
    entry = account_state.record_switch(
        provider, previous_account=previous, account=account,
        changed=not (email and email == (account or {}).get("email")),
        state="done" if handler is None else "restarting")
    account_state.forget_clients()
    if handler is not None:
        threading.Thread(target=_run_handler, args=(handler, provider, entry), daemon=True,
                         name=f"{provider}-sign-in-done").start()


def _run_handler(handler, provider, entry):
    try:
        handler(provider, entry)
    except Exception:
        account_state.update_switch(provider, state="done")


def _close_input(pending):
    stream, pending.stdin = pending.stdin, None
    if stream is not None:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _cancel_login(pending):
    if pending.server is not None and pending.login_id:
        pending.server.try_send({"id": 0, "method": "account/login/cancel", "params": {"loginId": pending.login_id}})


def _stop_pending(pending, cancel_login=True):
    pending.cancelled.set()
    _close_input(pending)
    if cancel_login:
        _cancel_login(pending)
    _stop_process(pending.process, pending.group)


def cancel_sign_in(provider):
    with _lock:
        pending = _pending.pop(provider, None)
        _failed.pop(provider, None)
    if pending is not None:
        _stop_pending(pending)
    return sign_in_state(provider)


def stop_all(budget=None):
    budget = STOP_ALL_BUDGET if budget is None else budget
    with _lock:
        stopping = [_pending.pop(provider) for provider in PROVIDERS if provider in _pending]
        _failed.clear()
    for pending in stopping:
        pending.cancelled.set()
        _cancel_login(pending)
        if pending.process is not None and pending.process.poll() is None:
            _signal_tree(pending.process, group=pending.group)
    deadline = time.monotonic() + budget
    for pending in stopping:
        if pending.process is not None and not _wait(pending.process, deadline - time.monotonic()):
            _signal_tree(pending.process, gentle=False, group=pending.group)
            _wait(pending.process, 1)


atexit.register(stop_all)


def _open_browser(url):
    return webbrowser.open(url)


def _fail_now(provider, reason):
    with _lock:
        _failed[provider] = reason
    return sign_in_state(provider)


def _reason(value, fallback):
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text[:REASON_LIMIT] or fallback


def _launch_claude(pending, path):
    # an unlinked file, not a pipe: a browser the CLI starts would hold a pipe open after the CLI is gone
    output = _private_files.temporary_file()
    try:
        pending.process = _popen([path, "auth", "login", "--claudeai"], stdin=subprocess.PIPE, stdout=output,
                                 stderr=subprocess.STDOUT, env=pending.env, cwd=pending.env.get("HOME") or "/")
    except BaseException:
        output.close()
        raise
    pending.output = output
    pending.stdin = getattr(pending.process, "stdin", None)  # for `submit_code`
    pending.accepts_code = pending.stdin is not None


def _launch_codex(pending, path):
    command = [path, "app-server", "--listen", "stdio://", *launch_arguments(pending.provider)]
    pending.server = _AppServer(command, pending.env, pending.env.get("HOME") or "/")
    pending.process = pending.server.process


def start_sign_in(provider, *, opener=None, environ=None, method=None, run=subprocess.run):
    """Start (replacing any pending one) and return at once; `method` is Codex's browser or device_code."""
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    claude = provider == "claude"
    name = "Claude Code" if claude else "Codex"
    if method not in (None, "auto", *CODEX_METHODS) or (claude and method == "device_code"):
        raise SignInError(f"{name} cannot sign in that way.")
    env = cli_environment(provider, environ)
    found = resolve_cli(provider, env)
    cancel_sign_in(provider)
    if not found:
        return _fail_now(provider, f"{name} is not downloaded yet. Download it first.")
    pending = _Pending(provider)
    pending.env = env
    if claude:
        pending.method = "browser"
        pending.previous = _current_account(env)
        pending.switching = (pending.previous is not None
                             or _stored_claude_sign_in(env, _platform.family(), run, time.time()) is not None)
    else:
        pending.method = method if method in CODEX_METHODS else default_method(provider)
        pending.switching = bool(codex_status(env, cli_path=found["path"], run=run)["signed_in"])
    try:
        (_launch_claude if claude else _launch_codex)(pending, found["path"])
    except OSError:
        return _fail_now(provider, f"{name} could not be started. Download it again.")
    with _lock:
        earlier = _pending.get(provider)  # a concurrent start
        _pending[provider] = pending
        _failed.pop(provider, None)
    if earlier is not None:
        _stop_pending(earlier)
    threading.Thread(target=_watch_claude if claude else _codex_flow, args=(pending, opener or _open_browser),
                     daemon=True, name=f"{provider}-sign-in").start()
    return sign_in_state(provider)


def _visible(text):
    def shown(sequence):
        target = sequence[1]
        return "" if target is None else f" {target} " if target else " "

    return _CONTROL.sub(" ", _TERMINAL_SEQUENCE.sub(shown, text))


def _sign_in_page(text):
    for url in _URL.findall(text):
        url = url.rstrip(".,;:!?)]}")
        try:
            parts = urlsplit(url)
            host, port = parts.hostname or "", parts.port
        except ValueError:
            continue
        if (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
                and any(host == domain or host.endswith("." + domain) for domain in SIGN_IN_HOSTS)):
            return url
    return None


def _read_claude_output(pending, opener):
    line, offset, url, unopened, opened = b"", 0, None, False, False

    def look():
        nonlocal line, url, unopened
        text = _visible(line[:OUTPUT_LINE_LIMIT].decode("utf-8", "replace"))
        line = b""
        url = url or _sign_in_page(text)
        if url and pending.page_url is None:
            with _lock:
                pending.page_url = url
        unopened = unopened or bool(_BROWSER_FAILED.search(text))

    try:
        while True:
            finished = pending.cancelled.is_set() or pending.process.poll() is not None
            room = OUTPUT_LIMIT - offset
            try:
                data = _private_files.read_at(pending.output.fileno(), room, offset) if room > 0 else b""
            except (OSError, ValueError):
                return
            offset += len(data)
            for piece in re.split(rb"(?<=\n)", data):
                line += piece
                if line.endswith(b"\n") or len(line) >= OUTPUT_LINE_LIMIT:
                    look()
            if finished and not data and line:
                look()
            if url and unopened and not opened and not pending.cancelled.is_set():
                opened = True
                try:
                    opener(url)
                except Exception:
                    pass
            if not data:
                if finished:
                    return
                time.sleep(OUTPUT_POLL)
    finally:
        try:
            pending.output.close()
        except OSError:
            pass


def _watch_claude(pending, opener=None):
    if pending.output is not None:
        threading.Thread(target=_read_claude_output, args=(pending, opener or _open_browser), daemon=True,
                         name="claude-sign-in-output").start()
    try:
        failure = None
        if pending.process.wait(timeout=SIGN_IN_TIMEOUT) != 0:
            failure = "Claude Code sign-in did not finish. Try again."
    except subprocess.TimeoutExpired:
        _stop_process(pending.process, pending.group)
        failure = "Claude Code sign-in was not finished in 10 minutes. Try again."
    _close_input(pending)
    if not pending.cancelled.is_set():
        _finish(pending, failure)


def _checked_code(code):
    code = code.strip() if isinstance(code, str) else ""
    if not code:
        raise SignInError("Paste the code the sign-in page shows.")
    if len(code) > CODE_LIMIT or not code.isprintable() or any(map(str.isspace, code)):
        raise SignInError("That does not look like the code from the sign-in page. Copy it again, all of it.")
    return code


def submit_code(provider, code):
    """Write the pasted code once to Claude's waiting CLI; it is not kept or logged."""
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    code = _checked_code(code)
    with _lock:
        pending = _pending.get(provider)
        if pending is None:
            raise SignInError("No sign-in is waiting. Start one first.")
        if not pending.accepts_code or pending.stdin is None:
            raise SignInError("This sign-in does not take a code here. Finish it on the sign-in page.")
        stream = pending.stdin  # another thread may close the input and clear it meanwhile
        try:
            stream.write(code.encode("utf-8") + b"\n")
            stream.flush()
        except (OSError, ValueError):
            raise SignInError("Claude Code is not waiting for a code any more. Start the sign-in again.") from None
        pending.code_submitted = True
    return sign_in_state(provider)


class _AppServer:
    """`codex app-server` over stdio: one JSON object per line each way, without a `jsonrpc` field."""

    def __init__(self, command, env, cwd):
        self.process = _popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=env, cwd=cwd, text=True, encoding="utf-8")
        self.messages, self.next_id, self.write_lock = queue.Queue(), 0, threading.Lock()
        threading.Thread(target=self._read, daemon=True, name="codex-app-server-reader").start()

    def _read(self):
        try:
            for line in iter(self.process.stdout.readline, ""):
                if (value := _json_object(line)) is not None:
                    self.messages.put(value)
        except (OSError, ValueError):
            pass
        self.messages.put(None)

    def try_send(self, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"
        try:
            with self.write_lock:
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def receive(self, deadline):
        """The next message or None at end of output; TimeoutError at the monotonic `deadline`."""
        try:
            return self.messages.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError from None

    def answer_request(self, value):
        self.try_send({"id": value["id"], "error": {"code": -32601, "message": "Unsupported request"}})

    def request(self, method, params, deadline, notifications=None, limit=None):
        self.next_id += 1
        if not self.try_send({"id": self.next_id, "method": method, "params": params}):
            raise OSError("Codex closed its input")
        while True:
            value = self.receive(min(deadline, time.monotonic() + (limit or CODEX_REQUEST_TIMEOUT)))
            if value is None:
                raise OSError("Codex stopped")
            if "method" in value:
                if "id" in value:
                    self.answer_request(value)
                elif notifications is not None:
                    notifications.append(value)  # a completion can precede the reply
            elif value.get("id") == self.next_id:
                if "error" in value:
                    error = value["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    raise OSError(_reason(message, "Codex refused the request"))
                return value["result"] if isinstance(value.get("result"), dict) else {}


def _codex_account(account):
    if isinstance(account, dict) and account.get("type") == "chatgpt":
        return {"email": _text(account.get("email")), "plan": _text(account.get("planType"))}
    return None


def _codex_login(pending, opener, deadline):
    """Log in on an initialized app-server: (why it failed or None, the confirmed account)."""
    server, early = pending.server, []
    device = pending.method == "device_code"

    def read_account():
        return _codex_account(server.request("account/read", {"refreshToken": False}, deadline).get("account"))

    server.try_send({"method": "initialized"})
    if pending.switching:
        try:  # only for the view: not knowing the replaced account never stops the sign-in
            pending.previous = read_account()
        except OSError:
            if pending.cancelled.is_set() or server.process.poll() is not None:
                raise
    login = server.request("account/login/start", {"type": "chatgptDeviceCode" if device else "chatgpt"},
                           deadline, early)
    url, pending.login_id = login.get("verificationUrl" if device else "authUrl"), login.get("loginId")
    if pending.cancelled.is_set():
        return "cancelled", None
    if not isinstance(url, str) or not url.startswith("https://"):
        return "Codex did not give a sign-in page. Try again.", None
    if device:
        code = login.get("userCode")
        if not (isinstance(code, str) and code.strip() and len(code) <= DEVICE_CODE_LIMIT and code.isprintable()):
            _stop_pending(pending)
            return "Codex did not give a sign-in code. Try again.", None
        with _lock:
            pending.page_url, pending.user_code = url, code.strip()
    else:
        with _lock:
            pending.page_url = url
        try:
            opened = opener(url)
        except Exception:
            opened = False
        if opened is False:
            _stop_pending(pending)
            return "Qorqbot could not open the Codex sign-in page in your browser.", None
    failure = _await_completion(server, pending, early, deadline)
    if failure or pending.cancelled.is_set():
        return failure or "cancelled", None
    account = read_account()
    return (None, account) if account else ("Codex could not confirm the ChatGPT sign-in. Try again.", None)


def _codex_flow(pending, opener):
    deadline = time.monotonic() + SIGN_IN_TIMEOUT
    reason, account, started = "Codex sign-in did not finish. Try again.", None, False
    try:
        # the first launch of the large binary can be slow to answer (macOS checks it)
        pending.server.request("initialize", {"clientInfo": {"name": "qorqbot", "title": "Qorqbot", "version": "1"}},
                               deadline, limit=CODEX_START_TIMEOUT)
        started = True
        reason, account = _codex_login(pending, opener, deadline)
    except TimeoutError:
        if not started:
            reason = "Codex did not start. Try again."
        elif time.monotonic() >= deadline - 0.05:
            reason = "Codex sign-in was not finished in 10 minutes. Try again."
        else:
            reason = "Codex did not answer in time. Try again."
    except OSError as error:
        reason = None if pending.cancelled.is_set() else _reason(str(error), reason)
    finally:
        _finish(pending, reason, account)
        _stop_pending(pending, cancel_login=reason is not None)


def _await_completion(server, pending, early, deadline):
    """Why this login did not complete; None on success or cancel."""
    while not pending.cancelled.is_set():
        value = early.pop(0) if early else server.receive(deadline)
        if value is None:
            return "Codex stopped before the sign-in finished. Try again."
        if "method" in value and "id" in value:
            server.answer_request(value)
        elif value.get("method") == "account/login/completed":
            params = value.get("params") if isinstance(value.get("params"), dict) else {}
            if params.get("loginId") in (None, pending.login_id):
                if params.get("success") is True:
                    return None
                return _reason(params.get("error"), "The ChatGPT sign-in was not completed. Try again.")
    return None
