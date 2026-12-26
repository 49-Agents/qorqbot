import logging, time, uuid

from qorqut.agents.global_scope import active_global
from qorqut.bootstrap import browser
from qorqut.management.identity import installation_owner
from qorqut_operations.contracts import DomainError

from . import agent_browsers, managed_chrome

logger = logging.getLogger(__name__)

SETUP_STATES = {"missing", "stopped", "target_missing"}
BACKOFF_BASE, BACKOFF_LIMIT = 240, 3600  # seconds
LOOP_WAIT, CHROME_WAIT = 120, 10
BROWSER_BACKOFF, CHROME_BACKOFF = "browser", "managed-chrome"
# In the same record: this service already restarted the browser for its start options, which it does at most once.
OPTIONS_RESTARTED = "options-restarted"
LAST_FAILURE = {}  # "code" of the latest failed setup, whoever ran it
GOOGLE_CHROME_NEEDED = "google_chrome_needed"
RETRY = "Press Retry setup."
RETRY_AFTER = "press Retry setup."
RESTART = "If it keeps happening, restart Qorqbot."
FAILURE_TEXT = {
    GOOGLE_CHROME_NEEDED: managed_chrome.GOOGLE_CHROME_NEEDED,
    "browser_capability_missing": "Chrome or the browser tool wasn't ready on this computer. Qorqbot tries again by itself, or " + RETRY_AFTER,
    "browser_chrome_missing": "The Chrome the agents' browser was set up with is no longer installed on this computer. Install it "
                              f"again (Google Chrome: google.com/chrome), then {RETRY_AFTER} Website sign-ins are kept.",
    "browser_not_ready": f"Chrome started but didn't respond in time. {RETRY} {RESTART}",
    "browser_management_busy": "Browser setup is already running. This card updates by itself.",
    "browser_in_use": "An agent is using the browser right now. Press Retry setup when it finishes.",
    "browser_state_unverified": "A browser process is running that Qorqbot can't identify, so it left it alone. Restart this computer, then " + RETRY_AFTER,
    "maintenance": "Qorqbot is paused for maintenance. Press Retry setup in a minute.",
}
STATE_TEXT = {
    "missing": "The browser hasn't been set up yet. " + RETRY,
    "stopped": f"The browser isn't running. {RETRY} {RESTART}",
    "target_missing": "The browser isn't connected to every agent yet. " + RETRY,
    "unsupported": "Qorqbot can't create the browser until Chrome and the browser tool are ready. It tries again by itself, or " + RETRY_AFTER,
    "busy": "The browser is in use or being set up. This card updates by itself.",
    "conflict": f"The browser's saved settings don't match. {RETRY} Website sign-ins are kept.",
    "invalid": f"The browser's saved settings can't be read. {RETRY} Website sign-ins are kept.",
    "unavailable": "Qorqbot couldn't check the browser. " + RESTART,
}


def explanation(state, *, stop_requested=False, failure_code=None):
    if state == "healthy":
        return ""
    if stop_requested and state == "stopped":
        return "The browser was stopped on purpose, so Qorqbot left it off. Press Retry setup to start it again."
    if failure_code and state != "busy":
        return FAILURE_TEXT.get(failure_code, f"Browser setup didn't finish. {RETRY} {RESTART}")
    return STATE_TEXT.get(state, f"The browser isn't ready. {RETRY} {RESTART}")


def for_agent(text):
    for owner, agent in ((managed_chrome.GOOGLE_CHROME_NEEDED, managed_chrome.GOOGLE_CHROME_NEEDED_FOR_AGENT),
                         ("Press Retry setup", "Use action=ensure"), ("press Retry setup", "use action=ensure"),
                         ("This card updates by itself.", "Check again with action=status.")):
        text = text.replace(owner, agent)
    return text


def targets(runtime):
    with runtime.database.read() as uow:
        return installation_owner(uow), [{"agent_id": agent_id, "name": name, "role": role} for agent_id, name, role
                                         in agent_browsers.permanent_agents(uow.connection, active_global)]


def host(runtime):
    own_chrome = managed_chrome.view(runtime.paths.runtime)
    chrome = managed_chrome.chrome_available(runtime.paths.runtime)
    try:
        browser.runtime_executable(runtime.browser_access.runtime_directory())
        tool = True
    except (browser.BrowserError, OSError, ValueError):
        tool = False
    return {"tool_installed": tool, "chrome_installed": chrome, "managed_chrome": own_chrome}


def owner_action(runtime, owner, action, **options):
    return runtime.browser_manager.manage(owner, {"action": action}, owner_control=True, **options)


def view(runtime):
    owner, agents = targets(runtime)
    result = {"kind": "built_in", **host(runtime), "diagnostic": "",
              "agents": [{"agent_id": agent["agent_id"], "name": agent["name"]} for agent in agents]}
    try:
        status = owner_action(runtime, owner, "status")
        state, chrome, code = status["state"], result["chrome_installed"], LAST_FAILURE.get("code")
        if not chrome and state == "unsupported":
            code = GOOGLE_CHROME_NEEDED
        elif chrome and code == GOOGLE_CHROME_NEEDED:
            code = None
        why = explanation(state, stop_requested=bool(status.get("stop_requested")), failure_code=code)
        notes = [f"{agent['name']}: {agent['problem']}" for agent in status["agents"] if agent.get("problem")]
        result.update(state=state, diagnostic=status["diagnostic"], agents=status["agents"],
                      explanation=" ".join(filter(None, [why, *notes])))
    except Exception as error:
        known = isinstance(error, DomainError)
        if not known:
            logger.exception("Could not read the status of the agent browser")
        result.update(state="unavailable", explanation=explanation("unavailable"),
                      diagnostic=str(error) if known else "The browser's status could not be read.")
    result["ready"] = result["tool_installed"] and bool(agents) and result["state"] == "healthy"
    return result


def loop_wait(card):
    return CHROME_WAIT if isinstance(card, dict) and card.get("chrome_installed") is False else LOOP_WAIT


def waiting(backoff, key, clock):
    failure = backoff.get(key) if backoff is not None else None
    return failure is not None and clock() < failure["next_attempt"]


def wait_longer(backoff, key, clock):
    failures = backoff.get(key, {}).get("failures", 0) + 1
    backoff[key] = {"failures": failures, "next_attempt": clock() + min(BACKOFF_BASE * 2 ** (failures - 1), BACKOFF_LIMIT)}


def prepare_chrome(runtime, backoff=None, clock=time.monotonic):
    if waiting(backoff, CHROME_BACKOFF, clock):
        return

    def finished(error):
        if backoff is not None:
            if error is None:
                backoff.pop(CHROME_BACKOFF, None)
            else:
                wait_longer(backoff, CHROME_BACKOFF, clock)

    managed_chrome.start(runtime.paths.runtime, finished, automatic=backoff is not None)


def ensure_all(runtime, backoff=None, clock=time.monotonic):
    """``backoff``, the background loop's failure record, makes this automatic setup. That also restarts, once and while
    nobody uses it, a browser still running with an earlier version's start options, so a change of them arrives."""
    automatic = backoff is not None
    prepare_chrome(runtime, backoff, clock)
    if not waiting(backoff, BROWSER_BACKOFF, clock):
        owner, _ = targets(runtime)
        try:
            status = owner_action(runtime, owner, "status")
            state, action = status["state"], None
            if state in SETUP_STATES and not (automatic and status.get("stop_requested")):
                action = "ensure"
            elif state in {"conflict", "invalid"} and not automatic:
                action = "repair"
            elif status.get("restart_due") and automatic and OPTIONS_RESTARTED not in backoff:
                action = "restart"
            if action:
                owner_action(runtime, owner, action,
                              idempotency_key=f"{'automatic' if automatic else 'owner'}-browser-{uuid.uuid4()}")
            if action == "restart":
                backoff[OPTIONS_RESTARTED] = True
            if action or state == "healthy":
                LAST_FAILURE.clear()
            if automatic:
                backoff.pop(BROWSER_BACKOFF, None)
        except Exception as error:
            LAST_FAILURE["code"] = error.code if isinstance(error, DomainError) else "unexpected"
            if not isinstance(error, (DomainError, OSError, ValueError)):
                logger.exception("Automatic setup of the agent browser failed")
            if automatic and LAST_FAILURE["code"] != GOOGLE_CHROME_NEEDED:
                wait_longer(backoff, BROWSER_BACKOFF, clock)
    return view(runtime)


def agent_manage(runtime, principal_id, arguments, idempotency_key=None):
    manager, action = runtime.browser_manager, arguments.get("action")
    if action != "status":
        manager.manage(principal_id, {"action": "status"})  # refuses anyone but Ordubashy before any effect
        if action in {"ensure", "repair"}:
            prepare_chrome(runtime)
    try:
        result = manager.manage(principal_id, arguments, idempotency_key)
    except DomainError as error:
        if action != "status":
            LAST_FAILURE["code"] = error.code
        raise
    healthy = result["state"] == "healthy"
    if action != "status" and healthy:
        LAST_FAILURE.clear()
    facts, code = host(runtime), LAST_FAILURE.get("code")
    own_chrome = facts.pop("managed_chrome")
    result["setup"] = {**facts, "own_chrome": {"state": own_chrome["state"], "explanation": for_agent(own_chrome["explanation"])},
                       **({"last_failure": for_agent(explanation(result["state"], failure_code=code))}
                          if code and not healthy else {})}
    return result
