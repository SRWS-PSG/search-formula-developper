"""POST ESearch and EFetch with bounded retries and safe error messages."""
import os
import random
import re
import time
from typing import Callable, Optional, Tuple, Type
from urllib.parse import quote, quote_plus

import requests

ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"


def _transient_request_errors() -> Tuple[Type[requests.exceptions.RequestException], ...]:
    """Include JSON decoding failures when supported by requests."""
    return tuple(error for error in (
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ContentDecodingError,
        getattr(requests.exceptions, "JSONDecodeError", None),
    ) if error is not None)


TRANSIENT_REQUEST_ERRORS = _transient_request_errors()


class EsearchError(Exception):
    """An E-utilities lookup could not produce a valid result."""

    def __init__(self, message: str, transient: bool, attempts: int) -> None:
        super().__init__(message)
        self.message = message
        self.transient = transient
        self.attempts = attempts


def esearch(params: dict, *, timeout: float = 60, max_attempts: int = 4,
            backoff_seconds: float = 2.0,
            sleep: Optional[Callable[[float], None]] = None,
            before_request: Optional[Callable[[], None]] = None) -> dict:
    """Return a validated ESearch result, retrying only transient failures."""
    return _request(ESEARCH, params, _parse_esearch, timeout=timeout,
                    max_attempts=max_attempts, backoff_seconds=backoff_seconds,
                    sleep=sleep, before_request=before_request)


def _parse_esearch(response):
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("response is not a JSON object")
    if "error" in body:
        raise ValueError(f"API error: {body['error']}")
    result = body.get("esearchresult")
    if not isinstance(result, dict):
        raise ValueError("response missing esearchresult")
    if "ERROR" in result:
        raise ValueError(f"API ERROR: {result['ERROR']}")
    count = result.get("count")
    if isinstance(count, bool) or not re.fullmatch(r"\d+", str(count)):
        raise ValueError("response missing or invalid integer count")
    return result


def _parse_efetch(response):
    body = response.text
    head = body.lstrip()[:2000]
    if head.lower().startswith(('<!doctype html', '<html')):
        raise ValueError("HTML page in EFetch response")
    # E-utilities error documents can follow an XML prolog or wrapper element
    if not head or '<ERROR>' in head or head.startswith('{"error"'):
        raise ValueError("empty EFetch response or API error document")
    return body


def efetch(params: dict, *, timeout: float = 60, max_attempts: int = 4,
           backoff_seconds: float = 2.0,
           sleep: Optional[Callable[[float], None]] = None,
           before_request: Optional[Callable[[], None]] = None) -> str:
    """Return EFetch text, retrying transient transport and body failures."""
    return _request(EFETCH, params, _parse_efetch, timeout=timeout,
                    max_attempts=max_attempts, backoff_seconds=backoff_seconds,
                    sleep=sleep, before_request=before_request)


def _request(url, params, parse, *, timeout, max_attempts, backoff_seconds,
             sleep, before_request):
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    data = dict(params)
    api_key = os.environ.get("NCBI_API_KEY")
    if api_key:
        data.setdefault("api_key", api_key)
    sleeper = sleep if sleep is not None else time.sleep

    def safe(message: str) -> str:
        message = re.sub(r"https?://\S+", "[URL]", message)
        for key in (api_key, data.get("api_key")):
            if key:
                for value in (str(key), quote(str(key)), quote_plus(str(key))):
                    message = message.replace(value, "[REDACTED]")
        return message

    for attempt in range(1, max_attempts + 1):
        retry_after = 0.0
        transient = True
        try:
            if before_request is not None:
                before_request()
            response = requests.post(url, data=data, timeout=timeout)
            status = response.status_code
            if status >= 400:
                reason = f"HTTP {status}"
                transient = status in (400, 429) or 500 <= status < 600
                if status in (429, 503):
                    try:
                        retry_after = float(response.headers.get("Retry-After", 0))
                    except (TypeError, ValueError):
                        pass
            else:
                response.raise_for_status()
                return parse(response)
        except requests.exceptions.RequestException as exc:
            transient = isinstance(exc, TRANSIENT_REQUEST_ERRORS)
            reason = f"{type(exc).__name__}: {exc}"
        except ValueError as exc:
            reason = f"{type(exc).__name__}: {exc}"

        message = safe(f"{reason} after {attempt} attempts")
        if not transient or attempt == max_attempts:
            raise EsearchError(message, transient, attempt) from None
        delay = backoff_seconds * 2 ** (attempt - 1) + random.uniform(0, 0.5)
        sleeper(max(delay, retry_after))
