import json

from qorqut_operations.contracts import DomainError

from .providers import ProviderError, call_cost, usage_of


def _record(control, model, raw_usage):
    usage = usage_of(raw_usage)
    control.record_usage(model, usage, float(call_cost(model, usage['hit'], usage['miss'], usage['out'])))
    return usage


class ModelCalls:
    def __init__(self, factory):
        self.factory = factory

    def ask(self, control, system, user, *, json_object=False, max_tokens=40000, thinking=None, model=None,
            empty_retries=1):
        if self.factory is None:
            raise DomainError('operation_unavailable', 'Background model provider is not configured')
        try:
            client = self.factory(control.project_id)
        except ProviderError as exc:
            raise DomainError(exc.code, str(exc)) from exc
        model = model or client.config.model
        for attempt in range(empty_retries + 1):
            control.check()
            prompt = user + ('\nAnswer directly; keep reasoning short.' if attempt else '')
            try:
                message, raw = client.chat(
                    [{'role': 'system', 'content': system}, {'role': 'user', 'content': prompt}],
                    model=model, max_tokens=max_tokens, thinking=thinking,
                    response_format={'type': 'json_object'} if json_object else None,
                    temperature=0.1 if json_object else 0.3, timeout_budget=control.remaining_seconds(),
                    check_cancelled=control.check)
            except ProviderError as exc:
                if exc.usage is not None:
                    _record(control, exc.model or model, exc.usage)
                raise DomainError(exc.code, str(exc)) from exc
            usage = _record(control, model, raw or {})
            control.check()
            content = (message or {}).get('content')
            if not isinstance(content, str) or not content.strip():
                continue
            if not json_object:
                return content.strip(), usage
            try:
                value = json.loads(content)
            except (ValueError, TypeError) as exc:
                raise DomainError('invalid_model_output', 'Background model did not return valid JSON') from exc
            if not isinstance(value, dict):
                raise DomainError('invalid_model_output', 'Background model JSON must be an object')
            return value, usage
        raise DomainError('empty_model_output', 'Background model returned no usable answer')
