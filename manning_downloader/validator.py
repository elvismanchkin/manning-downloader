"""Structural file validation, ISBN extraction, and offline library verification."""

from __future__ import annotations

import gzip
import hashlib
import re
import struct
import zipfile
import zlib
from pathlib import Path

EXPECTED_TYPES: dict[str, set[str]] = {
    "pdf": {"pdf"},
    "epub": {"epub"},
    "epub3": {"epub"},
    "kindle": {"mobi"},
    "supplement": {"zip", "gzip", "7z"},
    "audio": {"zip", "mp3", "m4b"},
}


def detect_file_type(path: Path) -> str | None:
    """Return 'pdf', 'epub', 'mobi', 'zip', 'gzip', '7z', 'mp3', or 'm4b' when valid; else None."""
    if not path.is_file() or path.stat().st_size == 0:
        return None

    # ZIP / EPUB check: a truncated zip cannot open because its central directory is at EOF.
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if names:
                if names[0] == "mimetype":
                    try:
                        mime = zf.read("mimetype").decode("ascii", errors="ignore").strip()
                        if mime == "application/epub+zip":
                            return "epub"
                    except (KeyError, zipfile.BadZipFile, RuntimeError):
                        pass
                return "zip"
    except (zipfile.BadZipFile, OSError, EOFError):
        pass

    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(68)
            if len(head) >= 5 and head[:5] == b"%PDF-":
                tail_len = min(2048, size)
                fh.seek(-tail_len, 2)
                tail = fh.read(tail_len)
                if b"%%EOF" in tail:
                    return "pdf"
                return None

            if len(head) >= 68 and head[60:68] == b"BOOKMOBI":
                return "mobi"

            if len(head) >= 32 and head[:6] == b"7z\xbc\xaf\x27\x1c":
                return "7z"

            if len(head) >= 12 and head[4:8] == b"ftyp":
                return "m4b"

            if len(head) >= 3 and (
                head[:3] == b"ID3"
                or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
            ):
                return "mp3"

            if len(head) >= 18 and head[0] == 0x1F and head[1] == 0x8B:
                fh.seek(-4, 2)
                (recorded_size,) = struct.unpack("<I", fh.read(4))
                total = 0
                with gzip.GzipFile(path, "rb") as gz:
                    while True:
                        chunk = gz.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                if (total % (1 << 32)) == recorded_size:
                    return "gzip"
                return None
    except (OSError, EOFError, zlib.error, struct.error):
        return None

    return None


def validate_file(path: Path, fmt: str) -> bool:
    """Return True if path is a complete file matching the requested Manning format."""
    expected = EXPECTED_TYPES.get(fmt)
    if not expected:
        return False
    detected = detect_file_type(path)
    return detected in expected


def sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest for a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def normalize_isbn13(text: str | None) -> str | None:
    """Normalize an ISBN-10 or ISBN-13 string into a validated ISBN-13, or None."""
    if not text:
        return None
    cleaned = re.sub(r"^\s*(?:urn:)?(?:isbn)?\W*", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"[\s-]", "", cleaned).upper()

    if re.fullmatch(r"\d{9}[\dX]", cleaned):
        total = sum(
            (10 - i) * (10 if ch == "X" else int(ch))
            for i, ch in enumerate(cleaned)
        )
        if total % 11 != 0:
            return None
        prefix = "978" + cleaned[:9]
        check = _isbn13_check_digit(prefix)
        return prefix + str(check)

    if re.fullmatch(r"97[89]\d{10}", cleaned):
        check = _isbn13_check_digit(cleaned[:12])
        if int(cleaned[12]) != check:
            return None
        return cleaned

    return None


def _isbn13_check_digit(first12: str) -> int:
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(first12))
    return (10 - (total % 10)) % 10


def extract_epub_isbns(path: Path) -> list[str]:
    """Extract unique normalized ISBN-13 identifiers from an EPUB's OPF package."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            opf_name: str | None = None
            if "META-INF/container.xml" in zf.namelist():
                container = zf.read("META-INF/container.xml").decode("utf-8", errors="ignore")
                match = re.search(r'full-path="([^"]+)"', container)
                if match and match.group(1) in zf.namelist():
                    opf_name = match.group(1)
            if not opf_name:
                for name in zf.namelist():
                    if name.lower().endswith(".opf"):
                        opf_name = name
                        break
            if not opf_name:
                return []
            opf_text = zf.read(opf_name).decode("utf-8", errors="ignore")
    except (zipfile.BadZipFile, OSError, KeyError):
        return []

    found: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"<(?:dc:)?identifier[^>]*>([^<]+)<", opf_text, flags=re.IGNORECASE):
        isbn = normalize_isbn13(match.group(1))
        if isbn and isbn not in seen:
            seen.add(isbn)
            found.append(isbn)
    return found


def verify_library(library_dir: Path, manifest_entries: dict[str, dict]) -> list[dict[str, str]]:
    """Verify files recorded as present in manifest against disk SHA-256 and detect stray .part files."""
    results: list[dict[str, str]] = []
    for entry in manifest_entries.values():
        if entry.get("status") != "present" or not entry.get("file"):
            continue
        rel = entry["file"]
        full_path = library_dir / rel
        if not full_path.is_file():
            status = "missing"
        elif entry.get("sha256") and sha256_file(full_path) != entry["sha256"].lower():
            status = "changed"
        else:
            status = "ok"
        results.append({"file": rel, "status": status})

    if library_dir.is_dir():
        for part in sorted(library_dir.rglob("*.part")):
            if part.is_file():
                results.append({
                    "file": part.relative_to(library_dir).as_posix(),
                    "status": "unfinished",
                })
    return results
