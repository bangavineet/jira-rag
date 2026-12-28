"""Jira REST API v2 access with bounded concurrency and retry handling."""

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from time import monotonic
from typing import Any, Awaitable, Callable, TypeVar

import httpx

from .config import Settings


T = TypeVar("T")
RETRYABLE = {408, 429, 500, 502, 503, 504}


class JiraError(RuntimeError):
    """The collector could not obtain a complete, trustworthy Jira response."""


class JiraStatusError(JiraError):
    def __init__(self, status: int, operation: str):
        self.status = status
        super().__init__(f"{operation} returned HTTP {status}")


class AttachmentTooLarge(JiraError):
    pass


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        return float(max(0, int(value)))
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


class JiraClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.api_url = settings.api_url
        self.auth = httpx.BasicAuth(settings.username, settings.password)
        self.site = httpx.URL(settings.site_url)
        self._http_slots = asyncio.Semaphore(settings.http_concurrency)
        self._cooldown_until = 0.0

    async def _retry(self, operation: str, call: Callable[[], Awaitable[T]]) -> T:
        for attempt in range(self.settings.max_retries + 1):
            server_wait = 0.0
            try:
                async with self._http_slots:
                    while (remaining := self._cooldown_until - monotonic()) > 0:
                        if remaining > self.settings.max_retry_wait_seconds:
                            raise JiraError("Jira asked for a retry beyond the configured wait limit")
                        await asyncio.sleep(remaining)
                    return await call()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status not in RETRYABLE:
                    raise JiraStatusError(status, operation) from None
                server_wait = _retry_after(error.response.headers.get("Retry-After"))
                failure = JiraStatusError(status, operation)
                if status == 429:
                    self._cooldown_until = max(self._cooldown_until, monotonic() + max(1, server_wait))
            except httpx.TransportError:
                failure = JiraError(f"{operation} did not complete due to a network error")
            if attempt == self.settings.max_retries or server_wait > self.settings.max_retry_wait_seconds:
                raise failure from None
            delay = min(2**attempt + uniform(0, 0.3), self.settings.max_retry_wait_seconds)
            await asyncio.sleep(max(delay, server_wait))
        raise AssertionError("retry loop did not return or raise")

    @staticmethod
    def _object(response: httpx.Response, operation: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            raise JiraError(f"{operation} returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise JiraError(f"{operation} returned an unexpected response")
        return payload

    async def _json(self, route: str, params: dict[str, Any]) -> dict[str, Any]:
        operation = f"GET {route}"

        async def send() -> dict[str, Any]:
            response = await self.http.get(
                f"{self.api_url}/{route}", auth=self.auth,
                headers={"Accept": "application/json"}, follow_redirects=False, params=params,
            )
            response.raise_for_status()
            return self._object(response, operation)

        return await self._retry(operation, send)

    async def search(self, jql: str) -> list[dict[str, Any]]:
        params = {"jql": jql, "fields": ",".join(self.settings.fields)}
        if self.settings.fetch_changelog:
            params["expand"] = "changelog"
        return await self._offset_list("search", "issues", params)

    async def comments(self, issue_id: str) -> list[dict[str, Any]]:
        return await self._offset_list(f"issue/{issue_id}/comment", "comments")

    async def _offset_list(
        self, route: str, list_key: str, params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        start = 0
        while True:
            page = await self._json(route, {**(params or {}), "startAt": start, "maxResults": self.settings.page_size})
            entries = page.get(list_key)
            total = page.get("total")
            if not isinstance(entries, list) or type(total) is not int or total < 0:
                raise JiraError(f"Jira returned an invalid {list_key} page")
            if page.get("startAt", start) != start:
                raise JiraError(f"Jira returned an unexpected offset for {list_key}")
            rows.extend(entries)
            start += len(entries)
            if start >= total:
                return rows
            if not entries:
                raise JiraError(f"Jira ended {list_key} pagination early")
    def _attachment_url(self, base: httpx.URL, content_url: str) -> httpx.URL:
        url = base.join(content_url)
        if (url.scheme, url.host, url.port) != (self.site.scheme, self.site.host, self.site.port) or url.userinfo:
            raise JiraError("Attachment URL must stay on the configured HTTPS Jira server")
        return url

    async def attachment(self, content_url: str, size: int | None) -> bytes:
        initial_url = self._attachment_url(self.site, content_url)

        async def download() -> bytes:
            url = initial_url
            for _ in range(5):
                async with self.http.stream(
                    "GET", url, auth=self.auth, headers={"Accept-Encoding": "identity"},
                    follow_redirects=False,
                ) as response:
                    if response.is_redirect and "Location" in response.headers:
                        url = self._attachment_url(url, response.headers["Location"])
                        continue
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise JiraError("Jira returned partial attachment content")
                    content = bytearray()
                    async for data in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(content) + len(data) > self.settings.attachment_max_bytes:
                            raise AttachmentTooLarge("Attachment exceeds the configured limit")
                        content.extend(data)
                    if size is not None and len(content) != size:
                        raise JiraError("Attachment length differs from Jira metadata")
                    return bytes(content)
            raise JiraError("Jira returned too many attachment redirects")

        return await self._retry("Attachment download", download)
