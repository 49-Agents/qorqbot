import json, logging, re
from urllib.parse import urlsplit

from qorqut.atomic_write import atomic_write
from qorqut_operations.contracts import DomainError, utc_now

from . import control, live, setup, tab_reference
from .agent_browsers import SHARED_ID, _read_json, agent_state
from .control import call, connect

logger = logging.getLogger(__name__)
SITES_FILE = "sign-ins.json"


def parse(value):
    text = value.strip() if isinstance(value, str) else ""
    url = text if "://" in text else "https://" + text
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        valid = (0 < len(text) <= 300 and parts.scheme in {"http", "https"} and not parts.username and not parts.password
                 and re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*", host) and ("." in host or host == "localhost"))
    except ValueError:
        valid = False
    if not valid:
        raise DomainError("validation_error", "Enter a website address, such as notion.so.")
    return host.removeprefix("www."), url


def covers(cookie_domain, site):
    domain = cookie_domain.lstrip(".").lower()
    return domain == site or domain.endswith("." + site) or site.endswith("." + domain)


def _state(runtime):
    return agent_state(runtime.browser_manager.paths, SHARED_ID)


def _read_sites(runtime):
    try:
        data = json.loads((_state(runtime) / SITES_FILE).read_text())
    except (OSError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("site"), str)] if isinstance(data, list) else []


def _write_sites(runtime, sites):
    atomic_write(_state(runtime) / SITES_FILE, json.dumps(sites).encode(), mode=0o600)


def other_sites(runtime, site):
    return [item for item in _read_sites(runtime) if item["site"] != site]


def _record_site(runtime, site):
    _write_sites(runtime, [*other_sites(runtime, site), {"site": site, "added_at": utc_now()}])


def _meta(runtime):
    meta = _read_json(_state(runtime) / "meta.json")
    if not meta or meta.get("mode") != "managed":
        raise DomainError("browser_not_ready", "The browser isn't set up yet. Wait until it shows Ready, then try again.")
    return meta


def run(address, calls):
    with connect(address) as socket:
        return [call(socket, number, *each) for number, each in enumerate(calls, 1)]


def _cdp(port, calls):
    pages = [item for item in control.devtools_json(port, "/json/list") if item.get("type") == "page"]
    if not pages:
        raise OSError("no page")
    return run(pages[0]["webSocketDebuggerUrl"], calls)


def _cookies(port):
    return _cdp(port, [("Network.getAllCookies", {})])[0].get("cookies", [])


def _open_tab(port, url):
    # On the browser itself: an agent-browser command would navigate the tab some agent is working in.
    address = control.devtools_json(port, "/json/version")["webSocketDebuggerUrl"]
    return run(address, [("Target.createTarget", {"url": url})])[0]["targetId"]


def accounts(runtime):
    """``session_saved`` is None where the browser's cookies could not be read."""
    sites, cookies = _read_sites(runtime), None
    if sites:
        try:
            cookies = _cookies(_meta(runtime)["managed"]["port"])
        except Exception:
            pass
    return {"sites": [{"site": item["site"], "added_at": item.get("added_at"),
                       "session_saved": None if cookies is None else any(covers(c.get("domain", ""), item["site"]) for c in cookies)}
                      for item in sites]}


def open_in_live_view(runtime, principal_id, site, url):
    port = live.shared_port(runtime)
    try:
        tab = _open_tab(port, url)
    except Exception:
        logger.exception("Could not open %s in the browser", site)
        raise DomainError("browser_not_ready", "Qorqbot couldn't open the sign-in page in the browser. Check it with "
                                               "agent_browser_manage (action status), then try again.") from None
    try:
        _record_site(runtime, site)
    except OSError:
        logger.warning("Could not record the sign-in to %s", site, exc_info=True)
    name = next((agent["name"] for agent in setup.targets(runtime)[1] if agent["agent_id"] == principal_id), "Ordubashy")
    opened = {"opened": site, "where": "live_view", "agent": name}
    named = tab_reference.reference(principal_id, tab) if isinstance(tab, str) else None
    try:
        same = named is not None and live.port(runtime, principal_id) == port
    except Exception:
        same = False
    if same:
        page = tab_reference.describe(port, tab)
        return {**opened, "reference": named, "title": page.get("title", ""), "url": page.get("url", url),
                "next": f"{site}'s sign-in page is open in a new tab of the Shared browser. Ask the owner to sign in there with a browser-action Signoff: signoffs_input_create with "
                        "form kind browser_action, selection_mode none, tab set to this reference's id, an explanation of "
                        "what to do in the page, and source naming the Task that waits. Agents using Shared Chrome share this sign-in. "
                        "When the owner answers Done, open the site in Shared Chrome and check "
                        "that the account is signed in; if they could not, read their note, and ask for the password or code "
                        "only if they cannot use the tab."}
    return {**opened,
            "next": f"{site}'s sign-in page is open in the Shared browser. Tell the owner to open "
                    f"{name}'s Browser view in the dashboard and sign in on the {site} page. "
                    "Agents using Shared Chrome share this sign-in. Qorqbot cannot see when they are done: wait until they say so, "
                    "then open the site in Shared Chrome and check that the account is signed "
                    "in. If they cannot use the live view, ask for the password or code instead."}


def agent_call(runtime, principal_id, arguments):
    from qorqut.management.identity import configured_ordubashy
    with runtime.database.read() as uow:
        if configured_ordubashy(uow) != principal_id:
            raise DomainError("forbidden", "Only Ordubashy can open website sign-in.")
    action = arguments.get("action")
    if action == "status":
        return accounts(runtime)
    if action == "sign_out":
        return sign_out(runtime, arguments.get("site"))
    site, url = parse(arguments.get("site"))
    if urlsplit(url).scheme != "https" and site not in {"localhost", "127.0.0.1"}:
        raise DomainError("validation_error", "Use the site's https address, so the owner's password is never sent unencrypted.")
    return open_in_live_view(runtime, principal_id, site, url)


def sign_out(runtime, value):
    site, _ = parse(value)
    try:
        port = _meta(runtime)["managed"]["port"]
        matching = [cookie for cookie in _cookies(port) if covers(cookie.get("domain", ""), site)]
        hosts = {site, f"www.{site}", *(cookie["domain"].lstrip(".") for cookie in matching)}
        _cdp(port, [*(("Network.deleteCookies", {key: cookie[key] for key in ("name", "domain", "path")}) for cookie in matching),
                    *(("Storage.clearDataForOrigin", {"origin": f"https://{host}", "storageTypes": "all"})
                      for host in sorted(hosts))])
    except DomainError:
        raise
    except Exception:
        raise DomainError("browser_not_ready", "The browser isn't running, so Qorqbot couldn't sign out. "
                          "Wait until it shows Ready, then try again.") from None
    _write_sites(runtime, other_sites(runtime, site))
    return accounts(runtime)
