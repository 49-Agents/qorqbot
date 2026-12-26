import json
import subprocess
import tempfile
import time

AGENT_MODEL = "claude-sonnet-5-5"
REVIEW_MODEL = "claude-opus-5-5"
CLI_TRIES, CLI_WAIT = 10, 30


class ModelError(RuntimeError):
    pass


def ask(system, prompt, model=AGENT_MODEL, timeout=1200):
    command = ["claude", "-p", "--model", model, "--output-format", "json", "--tools", "", "--setting-sources", "",
               "--strict-mcp-config", "--no-session-persistence", "--system-prompt", system]
    for attempt in range(CLI_TRIES):
        try:
            done = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=timeout,
                                  cwd=tempfile.gettempdir())
            reply = json.loads(done.stdout)
            break
        except OSError as error:            # the CLI is briefly missing while it updates itself
            if attempt == CLI_TRIES - 1:
                raise ModelError(f"the claude command cannot be started: {error}") from error
            time.sleep(CLI_WAIT)
        except (subprocess.TimeoutExpired, ValueError) as error:
            raise ModelError(f"{model}: {error}") from error
    if reply.get("is_error") or not isinstance(reply.get("result"), str):
        raise ModelError(f"{model}: {str(reply.get('result'))[:300]}")
    used = reply.get("modelUsage") or {}
    if not any(name.startswith(model) for name in used):
        raise ModelError(f"{model} was asked, {list(used)} answered")
    return reply["result"], float(reply.get("total_cost_usd") or 0)


def ask_json(system, prompt, model=AGENT_MODEL):
    text, cost = ask(system, prompt + "\n\nReply with the JSON only.", model)
    try:
        start = min(at for at in (text.find("{"), text.find("[")) if at >= 0)
        return json.loads(text[start:max(text.rfind("}"), text.rfind("]")) + 1]), cost
    except ValueError as error:
        raise ModelError(f"{model} did not return JSON: {text[:300]}") from error
