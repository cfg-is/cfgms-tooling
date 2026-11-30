"""Minimal Prometheus HTTP API client (instant queries), stdlib only."""

from __future__ import annotations

import http.client
import json
import math
import urllib.error
import urllib.parse
import urllib.request


class PromError(Exception):
    """The query could not be run or did not return one value."""


def url_problem(url) -> str | None:
    """Why url is not a usable Prometheus base URL, or None. The answer never
    contains the URL: userinfo or a query string may hold a secret."""
    if not isinstance(url, str) or not url:
        return "must be an http:// or https:// URL"
    try:
        p = urllib.parse.urlsplit(url)
        p.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        return "is not a valid URL"
    if p.scheme not in ("http", "https") or not p.hostname:
        return "must be an http:// or https:// URL with a host"
    if "@" in p.netloc:
        return "must not contain a user name or password"
    if p.query or p.fragment:
        return "must not contain a query string or fragment"
    if any(c.isspace() or ord(c) < 32 for c in url):
        return "must not contain whitespace or control characters"
    return None


class Prometheus:
    def __init__(self, base_url: str, timeout: float = 15.0):
        # The agent queries its own Prometheus, normally on loopback; the HTTPS
        # scrape of the controllers' private metrics listener is Prometheus's
        # job, not this client's.
        # No message here echoes the URL: a URL with userinfo or a query string
        # may carry a secret.
        problem = url_problem(base_url)
        if problem:
            raise PromError(f"prometheus_url {problem}")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def query_value(self, promql: str, at: float | None = None) -> float | None:
        """Run an instant query that must reduce to at most one sample.

        Returns the value, or None when the query matched nothing. A query that
        returns several series is an error: catalog queries aggregate.
        """
        params = {"query": promql}
        if at is not None:
            params["time"] = f"{at:.3f}"
        url = f"{self.base_url}/api/v1/query?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:  # noqa: S310 - operator-configured URL
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            e.close()
            raise PromError(f"query failed: HTTP {e.code}") from None
        except urllib.error.URLError as e:
            r = e.reason
            why = r.strerror if isinstance(r, OSError) and r.strerror else type(r).__name__
            raise PromError(f"query failed: {why}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            # RemoteDisconnected, timeouts, bad JSON, InvalidURL. Only the type
            # is reported: InvalidURL's text holds the URL's host part.
            raise PromError(f"query failed: {type(e).__name__}") from None
        try:
            if body.get("status") != "success":
                raise PromError(f"query error: {body.get('errorType')}: {body.get('error')}")
            data = body.get("data") or {}
            rtype, result = data.get("resultType"), data.get("result")
            if rtype == "scalar":
                return _num(result[1])
            if rtype == "vector":
                if not result:
                    return None
                if len(result) > 1:
                    raise PromError(f"query returned {len(result)} series; catalog queries must aggregate to one")
                return _num(result[0]["value"][1])
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
            raise PromError(f"malformed query response: {e}") from e
        raise PromError(f"unsupported result type {rtype!r}")


def _num(s: str) -> float | None:
    v = float(s)
    return None if math.isnan(v) else v
