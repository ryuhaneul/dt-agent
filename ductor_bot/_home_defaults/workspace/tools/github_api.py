"""Call the GitHub JSON REST API without handing credentials to the caller."""

from __future__ import annotations

import http.client
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

__all__ = ["api", "GitHubApiError"]

_BASE_URL = "https://api.github.com"
_TIMEOUT = 30


class GitHubApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _NoRedirect(),
    )


def _open(request):
    return _build_opener().open(request, timeout=_TIMEOUT)


def _make_api():
    token = None

    def api(method: str, path: str, body=None):
        nonlocal token
        if not isinstance(method, str) or method.upper() not in {
            "GET",
            "POST",
            "PATCH",
            "PUT",
            "DELETE",
        }:
            raise ValueError("Invalid HTTP method")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or any(not 0x21 <= ord(char) <= 0x7E or char in "#\\" for char in path)
        ):
            raise ValueError("Invalid API path")
        url = _BASE_URL + path
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "api.github.com":
            raise ValueError("Invalid API destination")

        if token is None:
            candidate = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            if not candidate:
                from _secrets import store_secrets

                values = store_secrets("GH_TOKEN", "GITHUB_TOKEN")
                candidate = values.get("GH_TOKEN") or values.get("GITHUB_TOKEN")
            candidate = (candidate or "").strip()
            if not candidate:
                raise GitHubApiError(
                    "Set GH_TOKEN or GITHUB_TOKEN in the environment or secrets store"
                )
            if any(not 0x21 <= ord(char) <= 0x7E for char in candidate):
                raise GitHubApiError("The GitHub token has characters that cannot be sent")
            token = candidate

        serialized = None if body is None else json.dumps(body)
        escaped = json.dumps(token)[1:-1]
        if token in path or (
            serialized is not None and (token in serialized or escaped in serialized)
        ):
            raise GitHubApiError("Request contains the authentication token")

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        if serialized is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url,
            data=None if serialized is None else serialized.encode("utf-8"),
            headers=headers,
            method=method.upper(),
        )
        try:
            with _open(request) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                if 300 <= exc.code < 400:
                    raise GitHubApiError("Redirect not supported", exc.code) from None
                try:
                    error_body = exc.read().decode("utf-8", errors="replace")
                except (OSError, http.client.HTTPException):
                    raise GitHubApiError(
                        "GitHub API error response could not be read", exc.code
                    ) from None
            try:
                error_json = json.loads(error_body)
            except ValueError:
                error_json = None
            message = (
                str(error_json["message"])
                if isinstance(error_json, dict) and "message" in error_json
                else error_body.replace(token, "<token>").replace(escaped, "<token>")[:200]
            )
            raise GitHubApiError(
                message.replace(token, "<token>").replace(escaped, "<token>"), exc.code
            ) from None
        except (OSError, http.client.HTTPException):
            raise GitHubApiError("GitHub API connection failed") from None

        if not raw:
            return None
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise GitHubApiError("GitHub API response is not JSON") from None

    return api


api = _make_api()
