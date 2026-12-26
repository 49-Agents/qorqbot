from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import time
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULT_MODEL = 'deepseek-v4-flash'
DEFAULT_BASE_URL = 'https://api.deepseek.com'
# USD per million tokens (cache hit, miss, output) at peak; half that off peak. Deployed estimates, not live prices.
RATES = {'deepseek-v4-flash': (0.014, 0.44, 1.32), 'deepseek-v4-pro': (0.044, 1.32, 3.96)}
PEAK_WINDOWS = ((1, 4), (6, 10))  # UTC hours on weekdays
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class ProviderError(Exception):
    def __init__(self, code, message, *, retryable=False, status=None, usage=None, model=None):
        super().__init__(message)
        self.code, self.retryable, self.status, self.usage, self.model = code, retryable, status, usage, model


def _finite(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _misconfigured(message):
    return ProviderError('provider_not_configured', message)


def _invalid_request(message):
    return ProviderError('invalid_request', message)


@dataclass(frozen=True)
class ProviderConfig:
    api_key: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: float = 180
    attempts: int = 2
    retry_delay: float = 3

    def __post_init__(self):
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise _misconfigured('Background provider key is missing.')
        if '\r' in self.api_key or '\n' in self.api_key:
            raise _misconfigured('Background provider key is invalid.')
        try:
            url = urlsplit(self.base_url)
            valid = (url.scheme in {'http', 'https'} and url.hostname and not url.username and not url.password
                     and not url.query and not url.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise _misconfigured('Background provider URL is invalid.')
        if (not isinstance(self.model, str) or not self.model.strip()
                or not _finite(self.timeout) or self.timeout <= 0
                or not _finite(self.retry_delay) or self.retry_delay < 0):
            raise _misconfigured('Background provider settings are invalid.')
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or not 1 <= self.attempts <= 3:
            raise _misconfigured('Background provider attempts must be 1 to 3.')

    @classmethod
    def from_environment(cls, values: Mapping[str, str]) -> ProviderConfig:
        return cls(api_key=values.get('DEEPSEEK_API_KEY', ''),
                   base_url=values.get('DEEPSEEK_BASE_URL', DEFAULT_BASE_URL),
                   model=values.get('QORQUT_BACKGROUND_MODEL', DEFAULT_MODEL))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the key must not follow a redirect


def _completion(data):
    if not isinstance(data, dict):
        raise ProviderError('invalid_response', 'Background response must be an object.')
    choices = data.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProviderError('invalid_response', 'Background response has no completion.')
    message, usage = choices[0].get('message'), data.get('usage') or {}
    if not isinstance(message, dict) or not isinstance(usage, dict):
        raise ProviderError('invalid_response', 'Background completion shape is invalid.')
    return {**message, '_finish': choices[0].get('finish_reason')}, dict(usage)


class BackgroundModelClient:
    def __init__(self, config: ProviderConfig, *, opener: Callable | None = None,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic):
        self.config = config
        self._open = opener or urllib.request.build_opener(_NoRedirect()).open
        self._sleep, self._monotonic = sleep, monotonic

    def chat(self, messages: Sequence[Mapping[str, Any]], model: str | None = None,
             tools: Sequence[Mapping[str, Any]] | None = None, max_tokens: int = 40000,
             thinking: bool | None = None, *, response_format: Mapping[str, Any] | None = None,
             temperature: float = 0.3, timeout_budget: float | None = None,
             check_cancelled: Callable[[], None] | None = None) -> tuple[dict, dict]:
        """``timeout_budget`` (seconds) spans all retries."""
        if not messages or isinstance(messages, (str, bytes)):
            raise _invalid_request('A background prompt is required.')
        if any(not isinstance(item, Mapping) for item in messages):
            raise _invalid_request('Background messages must be objects.')
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            raise _invalid_request('The output token limit must be positive.')
        if thinking is not None and not isinstance(thinking, bool):
            raise _invalid_request('Thinking must be a boolean or unset.')
        if not _finite(temperature) or not 0 <= temperature <= 2:
            raise _invalid_request('Temperature must be a finite number from 0 to 2.')
        if response_format is not None and response_format not in ({'type': 'json_object'}, {'type': 'text'}):
            raise _invalid_request('Background response format must be json_object or text.')
        if timeout_budget is not None and not _finite(timeout_budget):
            raise _invalid_request('Background timeout budget must be a finite number.')
        if check_cancelled is not None and not callable(check_cancelled):
            raise _invalid_request('Background cancellation check must be callable.')
        deadline = None if timeout_budget is None else self._monotonic() + timeout_budget
        check = check_cancelled or (lambda: None)

        def capped(seconds):
            if deadline is None:
                return seconds
            left = deadline - self._monotonic()
            if left <= 0:
                raise ProviderError('provider_timeout', 'Background provider exhausted the job time budget.')
            return min(seconds, left)

        def pause():
            check()
            self._sleep(capped(self.config.retry_delay))
            check()
            capped(0)

        capped(0)
        body = {'model': model or self.config.model, 'messages': [dict(item) for item in messages],
                'max_tokens': max_tokens, 'temperature': temperature}
        if response_format is not None:
            body['response_format'] = dict(response_format)
        if tools:
            body.update(tools=[dict(item) for item in tools], tool_choice='auto')
        if thinking is not None:
            body['thinking'] = {'type': 'enabled' if thinking else 'disabled'}
        attempt = 0
        while True:
            check()
            try:
                encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
            except (TypeError, ValueError) as exc:
                raise _invalid_request('Background request is not valid JSON.') from exc
            request = urllib.request.Request(
                self.config.base_url.rstrip('/') + '/chat/completions', data=encoded,
                headers={'Authorization': f'Bearer {self.config.api_key}', 'Content-Type': 'application/json'})
            attempt += 1
            can_retry = attempt < self.config.attempts
            try:
                with self._open(request, timeout=capped(self.config.timeout)) as response:
                    data = json.load(response)
                break
            except urllib.error.HTTPError as exc:
                try:
                    error_body = exc.read(4096).decode('utf-8', errors='replace')
                except OSError:
                    error_body = ''
                finally:
                    exc.close()
                check()
                capped(0)
                # A model that rejects the thinking option is asked again without it.
                if can_retry and exc.code == 400 and 'thinking' in body and 'thinking' in error_body.lower():
                    del body['thinking']
                    continue
                retryable = exc.code in RETRYABLE_STATUSES
                if can_retry and retryable:
                    pause()
                    continue
                raise ProviderError('provider_http_error', f'Background provider returned HTTP {exc.code}.',
                                    retryable=retryable, status=exc.code) from None
            except OSError:
                check()
                capped(0)
                if can_retry:
                    pause()
                    continue
                raise ProviderError('provider_unreachable', 'Background provider is unavailable.',
                                    retryable=True) from None
            except ValueError as exc:
                capped(0)
                raise ProviderError('invalid_response', 'Background provider returned invalid JSON.') from exc
        message, usage = _completion(data)
        try:
            capped(0)
        except ProviderError as exc:
            # The late answer is unusable, but its reported usage is billable.
            exc.usage, exc.model = usage, body['model']
            raise
        return message, usage


def usage_of(raw_usage):
    raw = raw_usage or {}

    def count(key):
        try:
            value = int(raw.get(key) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProviderError('invalid_usage', 'Background provider token usage is invalid.') from exc
        if value < 0:
            raise ProviderError('invalid_usage', 'Background provider token usage is negative.')
        return value

    if 'prompt_cache_hit_tokens' in raw or 'prompt_cache_miss_tokens' in raw:
        hit, miss = count('prompt_cache_hit_tokens'), count('prompt_cache_miss_tokens')
    else:
        hit, miss = 0, count('prompt_tokens')
    return {'hit': hit, 'miss': miss, 'out': count('completion_tokens')}


def is_peak(when=None):
    when = when or datetime.now(timezone.utc)
    if when.tzinfo is None:
        raise ValueError('Cost timestamps must include a timezone.')
    utc = when.astimezone(timezone.utc)
    hour = utc.hour + utc.minute / 60 + utc.second / 3600
    return utc.weekday() < 5 and any(start <= hour < end for start, end in PEAK_WINDOWS)


def call_cost(model: str, hit: int, miss: int, out: int, when: datetime | None = None,
              *, rates: Mapping[str, tuple[float, float, float]] | None = None):
    """USD."""
    rates = RATES if rates is None else rates
    rate = rates.get(model, rates.get(DEFAULT_MODEL))
    if rate is None:
        raise ValueError('No configured rate exists for the model or fallback.')
    counts = (hit, miss, out)
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        raise ValueError('Token counts must be nonnegative integers.')
    multiplier = 1.0 if is_peak(when) else 0.5
    return round(sum(n * price for n, price in zip(counts, rate)) * multiplier / 1_000_000, 8)
