"""Shared collector plumbing: disk cache, rate limiting, retries, graceful failure."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import httpx

from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)

T = TypeVar("T")
R = TypeVar("R")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(slots=True)
class CollectorResult:
    """Uniform outcome wrapper so one dead source never aborts a scan."""

    status: str  # "ok" | "error" | "skipped"
    data: Any = None
    error: str | None = None
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @classmethod
    def success(cls, data: Any, *, from_cache: bool = False) -> CollectorResult:
        return cls("ok", data=data, from_cache=from_cache)

    @classmethod
    def failure(cls, error: str) -> CollectorResult:
        return cls("error", error=error)

    @classmethod
    def skipped(cls, reason: str) -> CollectorResult:
        return cls("skipped", error=reason)

    def unwrap(self, default: Any = None) -> Any:
        return self.data if self.ok else default


class TransientError(RuntimeError):
    """A failure worth retrying (429, 5xx, timeout, connection reset)."""


class PermanentError(RuntimeError):
    """A failure retrying cannot fix (401, 403, 404, malformed payload)."""


class DiskCache:
    """JSON-on-disk cache with per-entry TTL, namespaced by source."""

    def __init__(self, root: Path, source: str):
        self.dir = root / source
        self.dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode()).hexdigest()[:16]
        stem = _UNSAFE.sub("_", key)[:60]
        return self.dir / f"{stem}-{digest}.json"

    def get(self, key: str, ttl_seconds: float) -> Any | None:
        path = self.path_for(key)
        if not path.exists():
            return None
        if ttl_seconds >= 0 and (time.time() - path.stat().st_mtime) > ttl_seconds:
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            log.debug("dropping unreadable cache entry %s", path)
            path.unlink(missing_ok=True)
            return None

    def set(self, key: str, value: Any) -> None:
        path = self.path_for(key)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(value))
            tmp.replace(path)
        except OSError as exc:
            log.warning("cache write failed for %s: %s", key, exc)
            tmp.unlink(missing_ok=True)


class RateLimiter:
    """Thread-safe token bucket."""

    def __init__(self, rate_per_sec: float, burst: int | None = None):
        self.rate = max(rate_per_sec, 0.01)
        self.capacity = float(burst if burst is not None else max(1, int(rate_per_sec)))
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
                self._updated = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait = (tokens - self._tokens) / self.rate
            time.sleep(min(wait, 5.0))


class BaseCollector:
    """HTTP collector with caching, rate limiting and bounded retries."""

    source: str = "base"
    base_url: str = ""
    default_ttl: float = 3600.0
    rate_per_sec: float = 5.0
    burst: int | None = None
    max_attempts: int = 4
    timeout: float = 30.0
    max_workers: int = 6

    def __init__(self, cfg: AppConfig | None = None, *, client: httpx.Client | None = None):
        self.cfg = cfg or get_config()
        self.cache = DiskCache(self.cfg.cache_dir, self.source)
        self.limiter = RateLimiter(self.rate_per_sec, self.burst)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=self.timeout,
            headers={"User-Agent": self.user_agent(), **self.extra_headers()},
            follow_redirects=True,
        )

    def user_agent(self) -> str:
        return "stock-hunter/0.1"

    def extra_headers(self) -> dict[str, str]:
        """Per-source headers. Some APIs switch format on Accept (FINRA serves CSV without it)."""
        return {"Accept": "application/json"}

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- request plumbing ---------------------------------------------------
    def auth_params(self) -> dict[str, Any]:
        """Params appended to every request but excluded from cache keys."""
        return {}

    def _cache_key(self, path: str, params: dict[str, Any] | None) -> str:
        if not params:
            return path
        items = sorted((k, v) for k, v in params.items() if v is not None)
        rendered = "&".join(f"{k}={v}" for k, v in items)
        return f"{path}?{rendered}"

    def _send(self, path: str, params: dict[str, Any]) -> Any:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire()
            try:
                response = self._client.get(url, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = TransientError(f"{type(exc).__name__}: {exc}")
            else:
                if response.status_code in RETRYABLE_STATUS:
                    last_exc = TransientError(f"HTTP {response.status_code}")
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            time.sleep(min(float(retry_after), 60.0))
                        except ValueError:
                            pass
                elif response.status_code >= 400:
                    raise PermanentError(f"HTTP {response.status_code}: {response.text[:200]}")
                else:
                    try:
                        return response.json()
                    except ValueError as exc:
                        raise PermanentError(f"non-JSON response: {exc}") from exc
            if attempt < self.max_attempts:
                backoff = min(2.0 ** (attempt - 1), 16.0)
                log.debug("%s retry %d/%d in %.1fs (%s)", self.source, attempt,
                          self.max_attempts, backoff, last_exc)
                time.sleep(backoff)
        raise last_exc or TransientError("request failed")

    def get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        ttl: float | None = None,
        cache_key: str | None = None,
        use_cache: bool = True,
    ) -> CollectorResult:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        key = cache_key or self._cache_key(path, params)
        effective_ttl = self.default_ttl if ttl is None else ttl

        if use_cache and effective_ttl != 0:
            cached = self.cache.get(key, effective_ttl)
            if cached is not None:
                return CollectorResult.success(cached, from_cache=True)

        try:
            payload = self._send(path, {**params, **self.auth_params()})
        except PermanentError as exc:
            log.warning("%s permanent failure on %s: %s", self.source, path, exc)
            return CollectorResult.failure(str(exc))
        except TransientError as exc:
            log.warning("%s exhausted retries on %s: %s", self.source, path, exc)
            return CollectorResult.failure(str(exc))

        if use_cache and effective_ttl != 0:
            self.cache.set(key, payload)
        return CollectorResult.success(payload)

    def post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        ttl: float | None = None,
        cache_key: str | None = None,
    ) -> CollectorResult:
        """POST with the same caching and retry behaviour as get_json."""
        import json as _json

        key = cache_key or f"POST {path} {_json.dumps(body, sort_keys=True)}"
        effective_ttl = self.default_ttl if ttl is None else ttl
        if effective_ttl != 0:
            cached = self.cache.get(key, effective_ttl)
            if cached is not None:
                return CollectorResult.success(cached, from_cache=True)

        url = path if path.startswith("http") else f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire()
            try:
                response = self._client.post(url, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = TransientError(f"{type(exc).__name__}: {exc}")
            else:
                if response.status_code in RETRYABLE_STATUS:
                    last_exc = TransientError(f"HTTP {response.status_code}")
                elif response.status_code >= 400:
                    return CollectorResult.failure(
                        f"HTTP {response.status_code}: {response.text[:200]}"
                    )
                else:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        return CollectorResult.failure(f"non-JSON response: {exc}")
                    if effective_ttl != 0:
                        self.cache.set(key, payload)
                    return CollectorResult.success(payload)
            if attempt < self.max_attempts:
                time.sleep(min(2.0 ** (attempt - 1), 16.0))
        return CollectorResult.failure(str(last_exc or "request failed"))

    # -- fan-out ------------------------------------------------------------
    def fetch_many(
        self,
        items: Sequence[T],
        fn: Callable[[T], R],
        *,
        workers: int | None = None,
        label: str = "",
    ) -> dict[T, R]:
        """Run fn over items concurrently; the shared rate limiter keeps us polite."""
        if not items:
            return {}
        count = min(workers or self.max_workers, max(1, len(items)))
        results: dict[T, R] = {}
        with ThreadPoolExecutor(max_workers=count) as pool:
            futures = {pool.submit(fn, item): item for item in items}
            for done, future in enumerate(futures, start=1):
                item = futures[future]
                try:
                    results[item] = future.result()
                except Exception as exc:  # noqa: BLE001 - per-item isolation is the point
                    log.warning("%s %s failed for %r: %s", self.source, label, item, exc)
                if label and done % 200 == 0:
                    log.info("%s %s: %d/%d", self.source, label, done, len(futures))
        return results


def chunked[Item](items: Iterable[Item], size: int) -> list[list[Item]]:
    out: list[list[Item]] = []
    batch: list[Item] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            out.append(batch)
            batch = []
    if batch:
        out.append(batch)
    return out
