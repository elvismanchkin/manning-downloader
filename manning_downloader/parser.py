"""Pure parsing, catalog enrichment, naming, and download planning for Manning."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag

from .validator import normalize_isbn13, validate_file

BASE_URL = "https://www.manning.com"
ALL_FORMATS: tuple[str, ...] = ("pdf", "epub", "epub3", "kindle", "audio", "supplement")

_DOWNLOAD_RE = re.compile(r"productId=(\d+)&(?:amp;)?downloadFormat=(\w+)", re.IGNORECASE)
_MEAP_RE = re.compile(r"version:\s*(\d+),\s*last updated:\s*([\d-]+)", re.IGNORECASE)
_SLUG_RE = re.compile(r"/(?:books|livevideo)/([^/?#]+)")
_ARCHIVE_EXT_RE = re.compile(r"(\.tar\.gz|\.tgz|\.zip|\.7z)$", re.IGNORECASE)


@dataclass
class LibraryItem:
    kind: str
    id: int | None
    title: str
    authors: str = ""
    slug: str | None = None
    link: str | None = None
    is_meap: bool = False
    meap_version: int | None = None
    meap_updated: str | None = None
    cancelled: bool = False
    formats: list[str] = field(default_factory=list)
    code_url: str | None = None
    audio_url: str | None = None
    in_catalog: bool = False
    isbn: str | None = None
    last_updated: str | None = None
    subtitle: str | None = None
    tags: list[str] = field(default_factory=list)
    next_edition: int | None = None
    next_edition_title: str | None = None
    next_edition_owned: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PlanEntry:
    action: str  # "download" | "skip" | "update" | "link"
    item_id: int | str
    format: str  # "pdf" | "epub" | "epub3" | "kindle" | "audio" | "supplement"
    source_format: str  # "PDF" | "EPUB" | "EPUB3" | "KINDLE" | "AUDIO" | "CODE"
    rel_path: str  # POSIX relative path under library_dir, or "" for link
    url: str
    title: str
    authors: str
    slug: str | None
    isbn: str | None
    version: str
    meap: str  # "" | "meap" | "cancelled"
    old_version: str = ""
    existing_untracked: bool = False

    @property
    def manifest_key(self) -> str:
        return f"{self.item_id}|{self.format}"


def _clean_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _extract_authors(row: Tag) -> str:
    el = row.find(class_="product-authorship")
    if not el:
        return ""
    parts: list[str] = []
    for child in el.children:
        if isinstance(child, Tag) and child.name == "br":
            break
        if isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag):
            parts.append(child.get_text(" ", strip=True))
    return _clean_ws(" ".join(parts))


def parse_bookshelf(html: str) -> list[LibraryItem]:
    """Parse Manning's /dashboard/getLicensesAjax HTML table into LibraryItem objects."""
    soup = BeautifulSoup(html, "html.parser")
    items: list[LibraryItem] = []

    for row in soup.find_all("tr", class_="license-row"):
        row_html = str(row)
        if str(row.get("is-book", "")).lower() == "true":
            kind = "book"
        elif str(row.get("is-video", "")).lower() == "true":
            kind = "video"
        elif "liveproject.manning.com" in row_html:
            kind = "project"
        else:
            kind = "other"

        product_id: int | None = None
        formats: list[str] = []
        seen_formats: set[str] = set()
        audio_url: str | None = None
        for link in row.find_all("a", href=True):
            href = link["href"]
            match = _DOWNLOAD_RE.search(href)
            if match:
                product_id = int(match.group(1))
                fmt = match.group(2).upper()
                if fmt not in seen_formats:
                    seen_formats.add(fmt)
                    formats.append(fmt)
            elif "downloadaudio" in href.lower():
                audio_url = urljoin(BASE_URL, href)

        if product_id is None:
            pid_el = row.find(attrs={"data-product-id": True})
            if pid_el and str(pid_el["data-product-id"]).isdigit():
                product_id = int(pid_el["data-product-id"])

        title = ""
        sort_td = row.find("td", attrs={"data-sort": True})
        if sort_td and sort_td.get("data-sort"):
            title = _clean_ws(str(sort_td["data-sort"]))
        else:
            title_el = row.find(class_="product-title")
            if title_el:
                title = _clean_ws(title_el.get_text(" ", strip=True))

        authors = _extract_authors(row)

        slug: str | None = None
        cover_link: str | None = None
        cover_col = row.find(class_="product-cover-image-column")
        if cover_col:
            a_tag = cover_col.find("a", href=True)
            if a_tag:
                cover_link = a_tag["href"]
                slug_match = _SLUG_RE.search(cover_link)
                if slug_match:
                    slug = slug_match.group(1)

        if slug is None:
            for a_tag in row.find_all("a", href=True):
                slug_match = _SLUG_RE.search(a_tag["href"])
                if slug_match:
                    slug = slug_match.group(1)
                    break

        is_meap = str(row.get("is-meap", "")).lower() == "true"
        meap_version: int | None = None
        meap_updated: str | None = None
        meap_el = row.find(class_="meap-last-updated")
        if meap_el:
            meap_match = _MEAP_RE.search(meap_el.get_text(" ", strip=True))
            if meap_match:
                meap_version = int(meap_match.group(1))
                meap_updated = meap_match.group(2)

        cancelled = row.find(class_="meap-cancelled") is not None

        code_url: str | None = None
        for a_tag in row.find_all("a", href=True, title=True):
            if str(a_tag["title"]).strip().lower() == "download code samples":
                code_url = a_tag["href"]
                break

        items.append(
            LibraryItem(
                kind=kind,
                id=product_id,
                title=title,
                authors=authors,
                slug=slug,
                link=cover_link,
                is_meap=is_meap,
                meap_version=meap_version,
                meap_updated=meap_updated,
                cancelled=cancelled,
                formats=formats,
                code_url=code_url,
                audio_url=audio_url,
            )
        )

    return items


def enrich_with_catalog(items: list[LibraryItem], catalog: list[dict]) -> list[LibraryItem]:
    """Attach public catalog metadata (ISBN, lastSignificantDate, nextEdition) by product ID."""
    by_id: dict[int, dict] = {}
    for product in catalog:
        pid = product.get("id")
        if pid is not None:
            try:
                by_id[int(pid)] = product
            except (TypeError, ValueError):
                continue

    owned_ids = {item.id for item in items if item.id is not None}

    enriched: list[LibraryItem] = []
    for item in items:
        copy = LibraryItem(**asdict(item))
        prod = by_id.get(copy.id) if copy.id is not None else None
        if prod:
            copy.in_catalog = True
            copy.isbn = normalize_isbn13(prod.get("isbn"))
            raw_date = prod.get("lastSignificantDate")
            if raw_date:
                copy.last_updated = str(raw_date)[:10]
            copy.subtitle = prod.get("subtitle") or None
            copy.tags = [str(t) for t in (prod.get("tags") or []) if t]
            next_ed = prod.get("nextEdition")
            if next_ed is not None:
                try:
                    copy.next_edition = int(next_ed)
                    next_prod = by_id.get(copy.next_edition)
                    if next_prod:
                        copy.next_edition_title = next_prod.get("title")
                    copy.next_edition_owned = copy.next_edition in owned_ids
                except (TypeError, ValueError):
                    pass
        enriched.append(copy)
    return enriched


def slugify_folder(item: LibraryItem) -> str:
    """Return lowercase_underscore folder name matching the local library convention."""
    raw = (item.slug or item.title or f"book_{item.id or 'unknown'}").lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return normalized or f"book_{item.id or 'unknown'}"


def safe_filename(title: str) -> str:
    """Convert a book title into a clean cross-platform filename stem."""
    s = title.replace(":", " -")
    s = re.sub(r"[/\\]", "-", s)
    s = s.replace('"', "'")
    s = re.sub(r"[<>|?*\x00-\x1f]", "", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    return s or "untitled"


def is_downloadable_code_url(url: str) -> bool:
    """Return True if a code samples URL points to a hosted archive (e.g. Manning S3)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "manning-content.s3.amazonaws.com":
        return True
    if host.endswith(".amazonaws.com") or host.endswith("manning.com"):
        return bool(_ARCHIVE_EXT_RE.search(parsed.path))
    return False


def _matches_filter(item: LibraryItem, filters: list[str] | None) -> bool:
    if not filters:
        return True
    folder = slugify_folder(item)
    title_low = item.title.lower()
    slug_low = (item.slug or "").lower()
    id_str = str(item.id) if item.id is not None else ""
    for raw in filters:
        f = raw.strip().lower()
        if not f:
            continue
        if f == id_str or f == slug_low or f == folder or f in title_low:
            return True
    return False


def build_plan(
    items: list[LibraryItem],
    formats: Iterable[str] = ALL_FORMATS,
    manifest: dict[str, dict] | None = None,
    library_dir: Path | None = None,
    *,
    flat: bool = False,
    plain_epub: bool = False,
    skip_existing: bool = True,
    update: bool = False,
    book_filters: list[str] | None = None,
) -> list[PlanEntry]:
    """Produce ordered download/skip/update/link actions for owned books."""
    manifest = manifest or {}
    requested = [f.lower() for f in formats if f.lower() in ALL_FORMATS]
    ordered_formats = [f for f in ALL_FORMATS if f in requested]

    taken_files: dict[str, str] = {}
    for key, row in manifest.items():
        if row.get("file"):
            taken_files[row["file"]] = key

    plan_items = [
        it for it in items
        if (
            (it.kind == "book" and it.id is not None)
            or (it.kind == "video" and it.code_url)
        )
        and _matches_filter(it, book_filters)
    ]
    folder_owner: dict[str, int | str] = {}
    item_folder: dict[int | str, str] = {}
    for it in plan_items:
        item_key: int | str = it.id if it.id is not None else slugify_folder(it)
        base_folder = slugify_folder(it)
        if base_folder in folder_owner and folder_owner[base_folder] != item_key:
            folder_name = f"{base_folder}_{item_key}"
        else:
            folder_name = base_folder
            folder_owner[base_folder] = item_key
        item_folder[item_key] = folder_name

    want_both_epubs = "epub" in ordered_formats and "epub3" in ordered_formats and not plain_epub
    plan: list[PlanEntry] = []

    for item in plan_items:
        item_key = item.id if item.id is not None else slugify_folder(item)
        stem = safe_filename(item.title)
        if item.is_meap and item.meap_version is not None:
            version = f"MEAP v{item.meap_version} ({item.meap_updated or ''})".strip()
        else:
            version = item.last_updated or ""
        meap_state = "cancelled" if item.cancelled else ("meap" if item.is_meap else "")

        for fmt in ordered_formats:
            source_fmt = _select_source_format(
                item, fmt, plain_epub=plain_epub, want_both_epubs=want_both_epubs
            )
            if not source_fmt:
                continue

            key = f"{item_key}|{fmt}"
            action = "download"
            old_version = ""
            existing_untracked = False

            if fmt == "supplement":
                assert item.code_url is not None
                url = item.code_url
                if not is_downloadable_code_url(url):
                    plan.append(
                        PlanEntry(
                            action="link",
                            item_id=item_key,
                            format=fmt,
                            source_format=source_fmt,
                            rel_path="",
                            url=url,
                            title=item.title,
                            authors=item.authors,
                            slug=item.slug,
                            isbn=item.isbn,
                            version=version,
                            meap=meap_state,
                        )
                    )
                    continue
                ext_match = _ARCHIVE_EXT_RE.search(urlparse(url).path)
                ext = ext_match.group(1).lower() if ext_match else ".zip"
                filename = f"{stem} - code{ext}"
            elif fmt == "audio":
                assert item.audio_url is not None
                url = item.audio_url
                filename = f"{stem} - audio.zip"
            elif fmt == "epub3":
                url = f"{BASE_URL}/dashboard/download?productId={item.id}&downloadFormat=EPUB3"
                filename = f"{stem} (EPUB3).epub"
            else:
                url = f"{BASE_URL}/dashboard/download?productId={item.id}&downloadFormat={source_fmt}"
                ext = {"pdf": ".pdf", "epub": ".epub", "kindle": ".mobi"}[fmt]
                filename = f"{stem}{ext}"

            rel_path = filename if flat else f"{item_folder[item_key]}/{filename}"

            prev = manifest.get(key)
            if prev and prev.get("status") == "present" and prev.get("file"):
                prev_rel = prev["file"]
                prev_on_disk = library_dir is None or (library_dir / prev_rel).is_file()
                if prev_on_disk:
                    rel_path = prev_rel
                    prev_ver = prev.get("version") or ""
                    if update and version and prev_ver and version != prev_ver:
                        action = "update"
                        old_version = prev_ver
                    else:
                        action = "skip"
            else:
                if rel_path in taken_files and taken_files[rel_path] != key:
                    p = Path(rel_path)
                    suffixes = "".join(p.suffixes) if rel_path.endswith(".tar.gz") else p.suffix
                    base_stem = p.name[: -len(suffixes)] if suffixes else p.name
                    new_name = f"{base_stem} ({item_key}){suffixes}"
                    rel_path = str(p.parent / new_name) if str(p.parent) != "." else new_name

                if skip_existing and library_dir is not None:
                    candidates = [library_dir / rel_path]
                    if fmt == "audio":
                        base = library_dir / rel_path
                        for alt_ext in (".mp3", ".m4b"):
                            candidates.append(base.with_suffix(alt_ext))
                    for disk_path in candidates:
                        if disk_path.is_file() and disk_path.stat().st_size > 0 and validate_file(disk_path, fmt):
                            rel_path = disk_path.relative_to(library_dir).as_posix()
                            action = "skip"
                            existing_untracked = True
                            break

            taken_files[rel_path] = key
            plan.append(
                PlanEntry(
                    action=action,
                    item_id=item_key,
                    format=fmt,
                    source_format=source_fmt,
                    rel_path=rel_path,
                    url=url,
                    title=item.title,
                    authors=item.authors,
                    slug=item.slug,
                    isbn=item.isbn,
                    version=version,
                    meap=meap_state,
                    old_version=old_version,
                    existing_untracked=existing_untracked,
                )
            )

    return plan


def _select_source_format(
    item: LibraryItem,
    fmt: str,
    *,
    plain_epub: bool,
    want_both_epubs: bool,
) -> str | None:
    if fmt == "pdf":
        return "PDF" if "PDF" in item.formats else None
    if fmt == "epub":
        if want_both_epubs:
            return "EPUB" if "EPUB" in item.formats else None
        if "EPUB3" in item.formats and not plain_epub:
            return "EPUB3"
        if "EPUB" in item.formats:
            return "EPUB"
        if "EPUB3" in item.formats:
            return "EPUB3"
        return None
    if fmt == "epub3":
        if plain_epub:
            return None
        return "EPUB3" if "EPUB3" in item.formats else None
    if fmt == "kindle":
        return "KINDLE" if "KINDLE" in item.formats else None
    if fmt == "audio":
        return "AUDIO" if item.audio_url else None
    if fmt == "supplement":
        return "CODE" if item.code_url else None
    return None
