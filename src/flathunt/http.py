"""Polite HTTP fetching: robots.txt, per-host rate limit, retries.

The agent only reads public listing pages, at low frequency, and stops
when robots.txt disallows a path.
"""

from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger(__name__)


class RobotsDisallowed(Exception):
    pass


class PoliteClient:
    def __init__(self, user_agent: str, min_interval_s: float = 3.0, timeout: float = 25.0):
        self.user_agent = user_agent
        self.min_interval_s = min_interval_s
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9",
            },
        )
        self._robots: dict[str, RobotFileParser | None] = {}
        self._last_hit: dict[str, float] = {}
        self._lock = threading.Lock()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _robots_for(self, url: str) -> RobotFileParser | None:
        parts = urlparse(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            rp = RobotFileParser()
            try:
                r = self._client.get(base + "/robots.txt")
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    self._robots[base] = rp
                else:
                    self._robots[base] = None  # no robots.txt: allowed
            except httpx.HTTPError:
                self._robots[base] = None
        return self._robots[base]

    def allowed(self, url: str) -> bool:
        rp = self._robots_for(url)
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    def _wait_turn(self, host: str) -> None:
        with self._lock:
            last = self._last_hit.get(host, 0.0)
            wait = self.min_interval_s - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def get(self, url: str, retries: int = 2) -> httpx.Response:
        if not self.allowed(url):
            raise RobotsDisallowed(url)
        host = urlparse(url).netloc
        for attempt in range(retries + 1):
            self._wait_turn(host)
            try:
                r = self._client.get(url)
                if r.status_code in (429, 503) and attempt < retries:
                    time.sleep(10 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r
            except httpx.TransportError:
                if attempt >= retries:
                    raise
                time.sleep(5 * (attempt + 1))
        raise RuntimeError("unreachable")
