import asyncio
import json
import random
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from app.config import Settings
from app.utils import compact_error_excerpt


def _sanitize_url(url: str) -> str:
    """Strip query parameters and fragments from Supabase URLs before logging or raising."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme or parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        pass
    return raw.split("?", 1)[0].split("#", 1)[0]


def _extract_request_id(headers: httpx.Headers | None) -> str | None:
    if headers is None:
        return None
    for header_name in ("sb-request-id", "x-request-id", "cf-ray", "x-amzn-requestid"):
        value = headers.get(header_name)
        if value and str(value).strip():
            return str(value).strip()
    return None


def _parse_retry_after(headers: httpx.Headers | None) -> float | None:
    if headers is None:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        return None
    if seconds < 0 or seconds != seconds:
        return None
    return seconds


def _is_transient_storage_put_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, SupabaseError):
        return exc.status_code in {408, 429} or exc.status_code >= 500
    return False


def _retry_delay_seconds(
    *,
    attempt: int,
    base_seconds: float,
    max_seconds: float,
    retry_after: float | None = None,
) -> float:
    base = max(0.01, float(base_seconds))
    ceiling = max(base, float(max_seconds))
    exp = min(ceiling, base * (2 ** max(0, attempt - 1)))
    delay = (exp / 2.0) + random.uniform(0.0, exp / 2.0)
    if retry_after is not None and retry_after >= 0.0:
        delay = max(delay, min(ceiling, retry_after))
    return min(ceiling, delay)


def _normalize_supabase_signed_url(supabase_root: str, signed_url: str) -> str:
    """Normalize Supabase Storage signed URL responses to an absolute URL.

    Supabase may return either an absolute URL, a path rooted at
    ``/storage/v1/...``, or a Storage-relative path such as
    ``/object/sign/...``.  The latter must be resolved against the Storage API
    base (``<project>/storage/v1``), not the project root.  This mirrors the
    proven WF-NormalInference behavior while remaining compatible with both
    current Supabase response shapes.
    """
    root = str(supabase_root or "").strip().rstrip("/")
    signed = str(signed_url or "").strip()
    if not root or not signed:
        raise RuntimeError("Supabase signed URL normalization received an empty root or URL")

    if signed.startswith(("https://", "http://")):
        return signed

    # Some Supabase deployments/clients return an already Storage-rooted path.
    if signed.startswith("/storage/v1/"):
        return root + signed
    if signed.startswith("storage/v1/"):
        return root + "/" + signed

    storage_base = root + "/storage/v1"
    if signed.startswith("/"):
        return storage_base + signed
    return storage_base + "/" + signed


class SupabaseError(RuntimeError):
    """Lossless Supabase HTTP failure.

    `raw_body` is never truncated. `body` is a convenience UTF-8 replacement
    view retained for legacy call sites; raw_body is authoritative.
    """

    def __init__(
        self,
        status_code: int,
        message: str,
        raw_body: bytes = b"",
        *,
        content_type: str | None = None,
        method: str | None = None,
        url: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
        attempt_history: list[dict[str, Any]] | None = None,
    ) -> None:
        safe_url = _sanitize_url(url) if url else None
        body_text = raw_body.decode("utf-8", errors="replace")
        short_body = compact_error_excerpt(raw_body, 256).strip() if raw_body else ""
        if method and safe_url:
            base_msg = f"Supabase request failed (HTTP {status_code}): {method} {safe_url}"
        elif status_code:
            base_msg = f"{message} (HTTP {status_code})" if f"HTTP {status_code}" not in message else message
        else:
            base_msg = message
        full_message = f"{base_msg}: {short_body}" if short_body else base_msg
        super().__init__(full_message)
        self.status_code = status_code
        self.raw_body = raw_body
        self.body = body_text
        self.content_type = content_type
        self.method = method
        self.url = safe_url
        self.request_id = request_id
        self.retry_after = retry_after
        self.attempt_history = list(attempt_history or [])

    def diagnostic_fields(self, *, max_body_bytes: int = 4096) -> dict[str, Any]:
        """Build structured failure-only diagnostic fields with bounded payload size."""
        fields: dict[str, Any] = {
            "supabase_http_status": self.status_code,
        }
        if self.method:
            fields["supabase_method"] = self.method
        if self.url:
            fields["supabase_url"] = self.url
        if self.content_type:
            fields["supabase_content_type"] = self.content_type
        if self.request_id:
            fields["supabase_request_id"] = self.request_id
        raw = self.raw_body or b""
        fields["supabase_body_size"] = len(raw)
        stripped = (self.body or "").strip()
        if stripped:
            parsed: Any = None
            if len(raw) <= max_body_bytes:
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    parsed = None
            if isinstance(parsed, (dict, list)):
                fields["supabase_error"] = parsed
            else:
                fields["supabase_error_body"] = compact_error_excerpt(raw, max_body_bytes)
        if self.attempt_history:
            fields["supabase_attempt_count"] = len(self.attempt_history)
            fields["supabase_retry_attempts"] = list(self.attempt_history)
        return fields


def supabase_failure_fields(
    exc: BaseException,
    *,
    max_body_bytes: int = 4096,
) -> dict[str, Any]:
    """Extract failure-only Supabase diagnostics from SupabaseError or retry-exhausted transport errors."""
    target = exc if isinstance(exc, SupabaseError) else exc.__cause__
    if isinstance(target, SupabaseError):
        return target.diagnostic_fields(max_body_bytes=max_body_bytes)
    retry_holder = exc if hasattr(exc, "_supabase_retry_attempts") else exc.__cause__
    attempts = getattr(retry_holder, "_supabase_retry_attempts", None) if retry_holder is not None else None
    if attempts:
        fields: dict[str, Any] = {
            "supabase_attempt_count": len(attempts),
            "supabase_retry_attempts": list(attempts),
        }
        method = getattr(retry_holder, "_supabase_method", None)
        url = getattr(retry_holder, "_supabase_url", None)
        if method:
            fields["supabase_method"] = method
        if url:
            fields["supabase_url"] = url
        return fields
    return {}


class SupabaseBackend:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        key = settings.supabase_secret_key.get_secret_value()

        self.headers = {
            "apikey": key,
            "Accept": "application/json",
        }
        if not key.startswith("sb_secret_"):
            self.headers["Authorization"] = f"Bearer {key}"

        self.client = httpx.AsyncClient(
            timeout=settings.supabase_timeout_seconds,
            verify=True,
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        expected: set[int] | None = None,
    ) -> httpx.Response:
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        response = await self.client.request(
            method,
            url,
            params=params,
            headers=merged,
            json=json_body,
            content=content,
        )
        ok = expected or set(range(200, 300))
        if response.status_code not in ok:
            raw = await response.aread()
            safe_url = _sanitize_url(url)
            raise SupabaseError(
                response.status_code,
                f"Supabase request failed: {method} {safe_url}",
                raw,
                content_type=response.headers.get("content-type"),
                method=method,
                url=safe_url,
                request_id=_extract_request_id(response.headers),
                retry_after=_parse_retry_after(response.headers),
            )
        return response

    async def select(
        self,
        table: str,
        *,
        filters: dict[str, str] | None = None,
        select: str = "*",
        limit: int | None = None,
        order: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {"select": select}
        if filters:
            params.update(filters)
        if limit is not None:
            params["limit"] = str(limit)
        if order:
            params["order"] = order
        response = await self._request(
            "GET",
            f"{self.settings.supabase_root}/rest/v1/{table}",
            params=params,
        )
        return response.json()

    async def insert(self, table: str, row: dict[str, Any]) -> list[dict[str, Any]]:
        response = await self._request(
            "POST",
            f"{self.settings.supabase_root}/rest/v1/{table}",
            headers={
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            },
            json_body=row,
        )
        return response.json()

    async def upsert(
        self,
        table: str,
        row: dict[str, Any],
        *,
        on_conflict: str | None = None,
    ) -> list[dict[str, Any]]:
        params = {"on_conflict": on_conflict} if on_conflict else None
        response = await self._request(
            "POST",
            f"{self.settings.supabase_root}/rest/v1/{table}",
            params=params,
            headers={
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=representation",
            },
            json_body=row,
        )
        return response.json()

    async def update(
        self,
        table: str,
        values: dict[str, Any],
        *,
        filters: dict[str, str],
    ) -> list[dict[str, Any]]:
        response = await self._request(
            "PATCH",
            f"{self.settings.supabase_root}/rest/v1/{table}",
            params=filters,
            headers={
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            },
            json_body=values,
        )
        return response.json()

    async def delete(self, table: str, *, filters: dict[str, str]) -> None:
        await self._request(
            "DELETE",
            f"{self.settings.supabase_root}/rest/v1/{table}",
            params=filters,
            headers={"Prefer": "return=minimal"},
        )

    async def rpc(self, function: str, payload: dict[str, Any]) -> Any:
        response = await self._request(
            "POST",
            f"{self.settings.supabase_root}/rest/v1/rpc/{function}",
            headers={"Content-Type": "application/json"},
            json_body=payload,
        )
        if not response.content:
            return None
        return response.json()

    async def storage_put(
        self,
        object_path: str,
        data: bytes,
        *,
        content_type: str = "application/json",
        upsert: bool = True,
    ) -> str:
        encoded_path = quote(object_path.lstrip("/"), safe="/")
        bucket = quote(self.settings.supabase_bucket, safe="")
        url = f"{self.settings.supabase_root}/storage/v1/object/{bucket}/{encoded_path}"
        safe_url = _sanitize_url(url)
        headers = {
            "Content-Type": content_type,
            "x-upsert": "true" if upsert else "false",
        }
        configured_attempts = max(
            1, int(getattr(self.settings, "supabase_storage_put_max_attempts", 3) or 3)
        )
        max_attempts = configured_attempts if upsert else 1
        base_seconds = float(
            getattr(self.settings, "supabase_storage_put_retry_base_seconds", 0.25) or 0.25
        )
        max_seconds = float(
            getattr(self.settings, "supabase_storage_put_retry_max_seconds", 2.0) or 2.0
        )
        attempt_history: list[dict[str, Any]] = []

        for attempt in range(1, max_attempts + 1):
            try:
                await self._request(
                    "POST",
                    url,
                    headers=headers,
                    content=data,
                )
                return object_path
            except Exception as exc:
                entry: dict[str, Any] = {
                    "attempt": attempt,
                    "exception_type": type(exc).__name__,
                }
                if isinstance(exc, SupabaseError):
                    entry["http_status"] = exc.status_code
                    if exc.request_id:
                        entry["request_id"] = exc.request_id
                can_retry = attempt < max_attempts and _is_transient_storage_put_error(exc)
                if not can_retry:
                    attempt_history.append(entry)
                    if isinstance(exc, SupabaseError):
                        exc.attempt_history = list(attempt_history)
                    else:
                        try:
                            setattr(exc, "_supabase_retry_attempts", list(attempt_history))
                            setattr(exc, "_supabase_url", safe_url)
                            setattr(exc, "_supabase_method", "POST")
                        except Exception:
                            pass
                    raise
                retry_after = exc.retry_after if isinstance(exc, SupabaseError) else None
                delay = _retry_delay_seconds(
                    attempt=attempt,
                    base_seconds=base_seconds,
                    max_seconds=max_seconds,
                    retry_after=retry_after,
                )
                entry["backoff_ms"] = round(delay * 1000.0, 1)
                attempt_history.append(entry)
                await asyncio.sleep(delay)

        raise RuntimeError("unreachable storage_put exit")

    async def storage_get(self, object_path: str) -> bytes:
        encoded_path = quote(object_path.lstrip("/"), safe="/")
        bucket = quote(self.settings.supabase_bucket, safe="")
        response = await self._request(
            "GET",
            f"{self.settings.supabase_root}/storage/v1/object/{bucket}/{encoded_path}",
        )
        return response.content

    async def storage_get_json(self, object_path: str) -> Any:
        raw = await self.storage_get(object_path)
        return json.loads(raw.decode("utf-8"))

    async def storage_list(self, prefix: str) -> list[str]:
        bucket = quote(self.settings.supabase_bucket, safe="")
        names=[]; offset=0
        while True:
            response=await self._request('POST',f'{self.settings.supabase_root}/storage/v1/object/list/{bucket}',
                headers={'Content-Type':'application/json'},json_body={'prefix':prefix.rstrip('/'),'limit':1000,'offset':offset,
                    'sortBy':{'column':'name','order':'asc'}})
            rows=response.json()
            if not isinstance(rows,list): raise RuntimeError('Invalid configuration archive listing')
            names.extend(row['name'] for row in rows if row.get('name') and row.get('id'))
            if len(rows)<1000: return names
            offset+=len(rows)


    async def storage_head(self, object_path: str) -> dict[str, Any]:
        encoded_path = quote(object_path.lstrip("/"), safe="/")
        bucket = quote(self.settings.supabase_bucket, safe="")
        response = await self._request(
            "HEAD",
            f"{self.settings.supabase_root}/storage/v1/object/{bucket}/{encoded_path}",
        )
        return {
            "content_type": response.headers.get("content-type"),
            "content_length": response.headers.get("content-length"),
            "etag": response.headers.get("etag"),
            "last_modified": response.headers.get("last-modified"),
        }

    async def storage_sign_read_url(self, object_path: str, *, expires_in: int) -> str:
        encoded_path = quote(object_path.lstrip("/"), safe="/")
        bucket = quote(self.settings.supabase_bucket, safe="")
        response = await self._request(
            "POST",
            f"{self.settings.supabase_root}/storage/v1/object/sign/{bucket}/{encoded_path}",
            headers={"Content-Type": "application/json"},
            json_body={"expiresIn": int(expires_in)},
        )
        data = response.json()
        signed = data.get("signedURL") or data.get("signedUrl") or data.get("signed_url")
        if not signed:
            raise RuntimeError("Supabase did not return a signed URL")
        return _normalize_supabase_signed_url(self.settings.supabase_root, str(signed))

    async def storage_delete(self, object_path: str) -> None:
        bucket = quote(self.settings.supabase_bucket, safe="")
        await self._request(
            "DELETE",
            f"{self.settings.supabase_root}/storage/v1/object/{bucket}",
            headers={"Content-Type": "application/json"},
            json_body={"prefixes": [object_path.lstrip("/")]},
        )
