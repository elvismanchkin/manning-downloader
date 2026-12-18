"""HTTP client (Chrome TLS/HTTP2 impersonation via curl_cffi) and cookie loader for Manning."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from curl_cffi import requests as cffi_requests

from .parser import BASE_URL

BOOKSHELF_URL = (
    f"{BASE_URL}/dashboard/getLicensesAjax"
    "?isDropboxIntegrated=&order=purchaseDate&sort=desc&filter=all"
)
CATALOG_URL = f"{BASE_URL}/api/search/productsAutocompleteInfo?new=true"
RETRY_STATUSES = {429, 500, 502, 503, 504}


class ManningAuthError(RuntimeError):
    """Raised when Manning rejects or redirects the session cookie to login.manning.com."""


class ManningBlockedError(RuntimeError):
    """Raised when Manning refuses TCP connections (temporary IP rate-limit or maintenance)."""


def load_jsessionid(cookie_path: Path) -> str:
    """Load JSESSIONID value from Netscape cookies.txt, Cookie header, name=value, or bare value."""
    if not cookie_path.is_file():
        raise FileNotFoundError(f"Cookie file not found: {cookie_path}")

    raw = cookie_path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        raise ValueError(f"Cookie file is empty: {cookie_path}")

    lines = [line.strip() for line in raw.splitlines() if line.strip()]

    # 1. Netscape cookies.txt format (7 tab-separated columns)
    for line in lines:
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5].strip() == "JSESSIONID":
            val = parts[6].strip()
            if val:
                return val

    # 2. Explicit JSESSIONID=... anywhere in cookie header or key=value lines
    non_comment = "\n".join(line for line in lines if not line.startswith("#"))
    match = re.search(r"(?:^|[;\s])JSESSIONID=([^;\s]+)", non_comment)
    if match:
        return match.group(1).strip().strip('"')

    # 3. Bare JSESSIONID token (single line, no '=' key-value pair)
    cleaned = non_comment.strip()
    if cleaned and "\n" not in cleaned and not re.match(r"^[A-Za-z0-9_-]+=", cleaned):
        return cleaned.strip('"')

    raise ValueError(
        f"Could not find JSESSIONID in {cookie_path}. "
        "Save either the bare JSESSIONID value, 'JSESSIONID=<value>', or a Netscape cookies.txt export."
    )


def _is_connection_refused(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur).lower()
        if (
            isinstance(cur, ConnectionRefusedError)
            or "connection refused" in msg
            or "could not connect to server" in msg
            or "curl: (7)" in msg
        ):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _parse_content_disposition_ext(header_val: str | None) -> str | None:
    if not header_val:
        return None
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', header_val, re.IGNORECASE)
    if not match:
        return None
    name = match.group(1).strip()
    if name.lower().endswith(".tar.gz"):
        return ".tar.gz"
    suffix = Path(name).suffix.lower()
    return suffix if suffix else None


class ManningClient:
    """HTTP client using Chrome TLS/HTTP2 impersonation and scoping JSESSIONID to www.manning.com."""

    def __init__(
        self,
        jsessionid: str,
        *,
        retries: int = 3,
        timeout: int = 120,
        impersonate: str = "chrome",
        session: Any | None = None,
    ) -> None:
        self._jsessionid = jsessionid
        self._retries = retries
        self._timeout = timeout
        self._session = session or cffi_requests.Session(impersonate=impersonate)

    @staticmethod
    def _is_manning_host(url: str) -> bool:
        return (urlparse(url).hostname or "").lower() == "www.manning.com"

    def _request(self, url: str, *, stream: bool = False) -> Any:
        own_host = self._is_manning_host(url)
        headers: dict[str, str] = {}
        if own_host:
            headers["Cookie"] = f"JSESSIONID={self._jsessionid}"
            headers["Referer"] = f"{BASE_URL}/dashboard"

        last_err: Exception | None = None
        for attempt in range(1, self._retries + 2):
            try:
                resp = self._session.get(
                    url,
                    headers=headers,
                    stream=stream,
                    timeout=self._timeout,
                    allow_redirects=True,
                )
            except Exception as exc:
                if _is_connection_refused(exc):
                    raise ManningBlockedError(
                        f"Connection refused by {urlparse(url).hostname}. "
                        "Manning may be rate-limiting this IP or restarting; wait ~20 minutes before retrying."
                    ) from exc
                last_err = exc
                if attempt > self._retries:
                    raise
                time.sleep(10 * attempt)
                continue

            final_host = (urlparse(str(resp.url)).hostname or "").lower()
            if own_host and final_host == "login.manning.com":
                resp.close()
                raise ManningAuthError(
                    "Manning rejected the session cookie (redirected to login.manning.com). "
                    "Refresh JSESSIONID in cookies.txt."
                )

            if resp.status_code in RETRY_STATUSES and attempt <= self._retries:
                resp.close()
                time.sleep(10 * attempt)
                continue

            if resp.status_code != 200:
                code = resp.status_code
                resp.close()
                raise RuntimeError(f"HTTP {code} fetching {url}")

            return resp

        raise RuntimeError(f"Failed to fetch {url}: {last_err}")

    def fetch_bookshelf(self) -> str:
        resp = self._request(BOOKSHELF_URL, stream=False)
        try:
            return resp.text
        finally:
            resp.close()

    def fetch_catalog(self) -> list[dict]:
        resp = self._request(CATALOG_URL, stream=False)
        try:
            data = resp.json()
            if not isinstance(data, list):
                raise RuntimeError("Unexpected catalog response shape from Manning.")
            return data
        finally:
            resp.close()

    def download_file(self, url: str, dest_part: Path, *, progress: bool = False) -> tuple[int, str | None]:
        """Stream url into dest_part; return (bytes_written, content_disposition_ext)."""
        dest_part.parent.mkdir(parents=True, exist_ok=True)
        resp = self._request(url, stream=True)
        cd_ext = _parse_content_disposition_ext(resp.headers.get("Content-Disposition"))
        written = 0
        try:
            with dest_part.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    written += len(chunk)
                    if progress:
                        mb = written / (1024 * 1024)
                        sys.stderr.write(f"\r    {mb:7.2f} MB")
                        sys.stderr.flush()
            if progress:
                sys.stderr.write("\r" + " " * 20 + "\r")
                sys.stderr.flush()
            return written, cd_ext
        except BaseException:
            if dest_part.exists():
                dest_part.unlink(missing_ok=True)
            raise
        finally:
            resp.close()
