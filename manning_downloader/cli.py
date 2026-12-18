"""CLI entry point for manning-dl."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .client import ManningAuthError, ManningBlockedError, ManningClient, load_jsessionid
from .parser import (
    ALL_FORMATS,
    LibraryItem,
    PlanEntry,
    build_plan,
    enrich_with_catalog,
    item_release_year,
    item_version_string,
    parse_bookshelf,
)
from .validator import detect_file_type, extract_epub_isbns, sha256_file, validate_file, verify_library


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_manifest(manifest_path: Path) -> dict[str, dict]:
    if not manifest_path.is_file():
        return {}
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("files"), dict):
        return data["files"]
    return {}


def _save_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _save_manifest(manifest_path: Path, entries: dict[str, dict]) -> None:
    _save_json_atomic(
        manifest_path,
        {
            "store": "manning",
            "updated": _now_iso(),
            "files": entries,
        },
    )


def _prune_empty_dir(directory: Path, stop_at: Path) -> None:
    try:
        resolved_stop = stop_at.resolve()
        cur = directory
        while cur.is_dir() and cur.resolve() != resolved_stop:
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
    except OSError:
        pass


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    suffixes = ".tar.gz" if path.name.endswith(".tar.gz") else path.suffix
    stem = path.name[: -len(suffixes)] if suffixes else path.name
    counter = 2
    while True:
        candidate = path.with_name(f"{stem} ({counter}){suffixes}")
        if not candidate.exists():
            return candidate
        counter += 1


def _archive_old_file(
    old_path: Path,
    new_path: Path,
    old_version: str,
    library_dir: Path,
) -> Path | None:
    """Preserve prior version alongside new_path when --update replaces a file."""
    if not old_path.is_file():
        return None

    # Same target filename -> rename old file with its version/date tag before replacing.
    if old_path.resolve() == new_path.resolve():
        tag = re.sub(r"[^A-Za-z0-9._-]+", "_", old_version).strip("_") or "prev"
        suffixes = ".tar.gz" if old_path.name.endswith(".tar.gz") else old_path.suffix
        stem = old_path.name[: -len(suffixes)] if suffixes else old_path.name
        archived = _unique_path(old_path.with_name(f"{stem} ({tag}){suffixes}"))
        os.replace(old_path, archived)
        return archived

    # Different folder (e.g. MEAP folder -> finalized <slug>_<year> folder): keep history together.
    if old_path.parent.resolve() != new_path.parent.resolve():
        new_path.parent.mkdir(parents=True, exist_ok=True)
        archived = _unique_path(new_path.parent / old_path.name)
        os.replace(old_path, archived)
        _prune_empty_dir(old_path.parent, library_dir)
        return archived

    # Same folder, distinct filename (e.g. MEAP v12 vs MEAP v13): keep old file in place.
    return old_path


def _record_entry(
    entries: dict[str, dict],
    entry: PlanEntry,
    library_dir: Path,
    status: str,
    valid: bool | None,
    *,
    archived_rel: str | None = None,
    rehash: bool = True,
) -> None:
    prev = entries.get(entry.manifest_key, {})
    full_path = (library_dir / entry.rel_path) if entry.rel_path else None
    is_present = bool(full_path and status == "present" and full_path.is_file())
    archived = list(prev.get("archived_files") or [])
    if archived_rel and archived_rel not in archived:
        archived.append(archived_rel)

    if is_present and full_path:
        size = full_path.stat().st_size
        digest = sha256_file(full_path) if (rehash or not prev.get("sha256")) else prev["sha256"]
    else:
        size = 0
        digest = ""

    record = {
        "store": "manning",
        "id": entry.item_id,
        "isbn": entry.isbn or prev.get("isbn") or "",
        "title": entry.title,
        "authors": entry.authors,
        "slug": entry.slug or "",
        "format": entry.format,
        "source_format": entry.source_format,
        "file": entry.rel_path,
        "bytes": size,
        "sha256": digest,
        "valid": valid,
        "status": status,
        "drm": "watermarked",
        "published_date": entry.published_date or prev.get("published_date") or "",
        "last_updated": entry.last_updated or prev.get("last_updated") or "",
        "meap_start": entry.meap_start or prev.get("meap_start") or "",
        "version": entry.version or prev.get("version") or "",
        "meap": entry.meap,
        "url": entry.url,
        "added": prev.get("added") or _now_iso(),
        "updated": _now_iso(),
    }
    if archived:
        record["archived_files"] = archived
    entries[entry.manifest_key] = record


def _backfill_manifest_metadata(row: dict, entry: PlanEntry) -> None:
    """Fill missing metadata fields on an already-present manifest entry without masking real version diffs."""
    if not row.get("isbn") and entry.isbn:
        row["isbn"] = entry.isbn
    if not row.get("published_date") and entry.published_date:
        row["published_date"] = entry.published_date
    if not row.get("last_updated") and entry.last_updated:
        row["last_updated"] = entry.last_updated
    if not row.get("meap_start") and entry.meap_start:
        row["meap_start"] = entry.meap_start
    if not row.get("version") and entry.version:
        row["version"] = entry.version


def _parse_formats(raw_formats: list[str] | None) -> list[str]:
    if not raw_formats:
        return list(ALL_FORMATS)
    parsed: list[str] = []
    for chunk in raw_formats:
        for part in chunk.split(","):
            fmt = part.strip().lower()
            if not fmt:
                continue
            if fmt not in ALL_FORMATS:
                raise argparse.ArgumentTypeError(
                    f"Unknown format '{fmt}'. Expected any of: {', '.join(ALL_FORMATS)}"
                )
            if fmt not in parsed:
                parsed.append(fmt)
    return parsed or list(ALL_FORMATS)


def _print_update_report(items: list[LibraryItem], manifest: dict[str, dict]) -> None:
    books = [it for it in items if it.kind == "book" and it.id is not None]
    years = Counter(item_release_year(b) or "unknown" for b in books)
    year_summary = ", ".join(f"{yr}: {cnt}" for yr, cnt in sorted(years.items(), reverse=True))
    print(f"\nRelease years ({len(books)} books): {year_summary}")

    by_book_manifest: dict[str, list[dict]] = {}
    for row in manifest.values():
        if row.get("status") == "present":
            by_book_manifest.setdefault(str(row.get("id")), []).append(row)

    meaps = [b for b in books if b.is_meap]
    print(f"\nActive MEAPs ({len(meaps)}):")
    if not meaps:
        print("  (none)")
    for b in meaps:
        remote_ver = item_version_string(b)
        local_rows = by_book_manifest.get(str(b.id), [])
        local_vers = sorted({r.get("version") or "(unversioned)" for r in local_rows})
        if not local_rows:
            state = "NOT DOWNLOADED"
        elif all(r.get("version") == remote_ver for r in local_rows):
            state = "UP TO DATE"
        else:
            state = f"UPDATE AVAILABLE (local: {', '.join(local_vers)})"
        cancel_note = " [CANCELED]" if b.cancelled else ""
        print(f"  - ({b.id}) {b.title}{cancel_note}: {remote_ver} -> {state}")

    graduated: list[tuple[LibraryItem, str, str]] = []
    book_updates: list[tuple[LibraryItem, str, str]] = []
    for b in books:
        if b.is_meap:
            continue
        remote_ver = item_version_string(b)
        if not remote_ver:
            continue
        local_rows = by_book_manifest.get(str(b.id), [])
        local_vers = sorted({r.get("version") for r in local_rows if r.get("version")})
        if not local_vers:
            continue
        if any(v.startswith("MEAP") for v in local_vers):
            graduated.append((b, ", ".join(local_vers), remote_ver))
        elif any(v != remote_ver for v in local_vers):
            book_updates.append((b, ", ".join(local_vers), remote_ver))

    if graduated:
        print(f"\nMEAPs now finalized ({len(graduated)}):")
        for b, old_v, new_v in graduated:
            print(f"  - ({b.id}) {b.title}: {old_v} -> final ({new_v})")

    if book_updates:
        print(f"\nPublished books with newer update date ({len(book_updates)}):")
        for b, old_v, new_v in book_updates:
            print(f"  - ({b.id}) {b.title}: {old_v} -> {new_v}")

    newer_unowned = [b for b in books if b.next_edition and not b.next_edition_owned]
    if newer_unowned:
        print(f"\nNewer editions available on Manning (not owned, {len(newer_unowned)}):")
        for b in newer_unowned:
            print(f"  - {b.title} -> {b.next_edition_title or b.next_edition} (id={b.next_edition})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manning-dl",
        description="Resumable backup CLI for owned Manning Publications ebooks, audio, and code samples.",
    )
    parser.add_argument(
        "-c", "--cookie-file",
        type=Path,
        help="Path to file containing Manning JSESSIONID cookie (chmod 600).",
    )
    parser.add_argument(
        "-l", "--library-path",
        type=Path,
        required=True,
        help="Destination folder for downloaded Manning books and manifest.json.",
    )
    parser.add_argument(
        "-f", "--formats",
        action="append",
        help="Comma-separated formats: pdf,epub,epub3,kindle,audio,supplement (default: all).",
    )
    parser.add_argument(
        "--plain-epub",
        action="store_true",
        help="Download only standard EPUB and skip EPUB3.",
    )
    parser.add_argument(
        "--flat",
        action="store_true",
        help="Store all files directly in library-path instead of per-book folders.",
    )
    parser.add_argument(
        "--no-year",
        action="store_true",
        help="Omit release/update year and MEAP version tags from folder and file names.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        default=True,
        help="Skip valid files already on disk and record them in manifest.json (default: on).",
    )
    parser.add_argument(
        "--no-skip-existing",
        dest="skip_existing",
        action="store_false",
        help="Re-download files on disk that are not yet tracked in manifest.json.",
    )
    parser.add_argument(
        "--fetch-catalog",
        action="store_true",
        default=True,
        help="Fetch Manning's public catalog for release/update years, ISBNs, and next editions (default: on).",
    )
    parser.add_argument(
        "--no-fetch-catalog",
        dest="fetch_catalog",
        action="store_false",
        help="Skip Manning's public catalog endpoint.",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Re-download books whose MEAP version or catalog update date changed (keeps prior copy).",
    )
    parser.add_argument(
        "--rename-existing",
        action="store_true",
        help="Rename already-downloaded folders/files in place to match current year/MEAP naming without re-downloading.",
    )
    parser.add_argument(
        "--check-updates",
        action="store_true",
        help="Report release years, active MEAP versions, available updates, and newer editions without downloading.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview bookshelf and planned actions without writing files or manifest.json.",
    )
    parser.add_argument(
        "-k", "--book",
        action="append",
        dest="books",
        help="Filter to specific book(s) by product ID, slug, or title substring (repeatable).",
    )
    parser.add_argument(
        "--max-downloads",
        type=int,
        default=None,
        help="Stop after downloading this many files.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds to wait between requests/downloads (default: 5.0).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="HTTP retries on transient 429/5xx/network errors (default: 3).",
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Display per-file download progress in MB.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify files on disk against manifest.json offline without contacting Manning.",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    library_dir: Path = args.library_path
    manifest_path = library_dir / "manifest.json"

    if args.verify_only:
        manifest = _load_manifest(manifest_path)
        if not manifest:
            print(f"No manifest.json found in {library_dir}", file=sys.stderr)
            return 1
        results = verify_library(library_dir, manifest)
        counts = Counter(r["status"] for r in results)
        summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
        print(f"Verified {len(results)} items: {summary}")
        bad = [r for r in results if r["status"] != "ok"]
        for row in bad:
            print(f"  [{row['status']}] {row['file']}")
        return 1 if bad else 0

    if not args.cookie_file:
        print("Error: --cookie-file is required unless --verify-only is set.", file=sys.stderr)
        return 2

    formats = _parse_formats(args.formats)
    jsessionid = load_jsessionid(args.cookie_file)
    client = ManningClient(jsessionid, retries=args.retries)

    bookshelf_html = client.fetch_bookshelf()
    raw_items = parse_bookshelf(bookshelf_html)
    if not raw_items:
        print(
            "Error: Bookshelf returned 0 items. Session may have expired or Manning changed its HTML.",
            file=sys.stderr,
        )
        return 1

    catalog: list[dict] = []
    catalog_loaded = False
    if args.fetch_catalog:
        if args.delay > 0:
            time.sleep(args.delay)
        try:
            catalog = client.fetch_catalog()
            catalog_loaded = True
        except Exception as exc:
            print(f"Warning: Could not fetch public catalog ({exc}); continuing without it.", file=sys.stderr)

    items = enrich_with_catalog(raw_items, catalog)
    kind_counts = Counter(it.kind for it in items)
    print(
        "Bookshelf: "
        + ", ".join(f"{n} {k}(s)" for k, n in sorted(kind_counts.items()))
    )

    manifest = _load_manifest(manifest_path)

    if args.check_updates:
        _print_update_report(items, manifest)
        return 0

    plan = build_plan(
        items,
        formats=formats,
        manifest=manifest,
        library_dir=library_dir,
        flat=args.flat,
        plain_epub=args.plain_epub,
        skip_existing=args.skip_existing,
        update=args.update,
        rename_existing=args.rename_existing,
        include_year=not args.no_year,
        book_filters=args.books,
    )

    action_counts = Counter(p.action for p in plan)
    fmt_counts = Counter(p.format for p in plan if p.action != "link")
    renames = [p for p in plan if p.action == "rename"]
    todo = [p for p in plan if p.action in ("download", "update")]
    if args.max_downloads is not None:
        todo = todo[: args.max_downloads]

    print(
        "Plan: "
        + ", ".join(f"{n} {k}" for k, n in sorted(action_counts.items()))
        + f" | this run: {len(todo)} download(s), {len(renames)} rename(s)"
    )
    if fmt_counts:
        print(
            "Formats: "
            + ", ".join(f"{n} {k}" for k, n in sorted(fmt_counts.items()))
        )

    if args.dry_run:
        for p in plan:
            tag = p.action.upper()
            target = p.rel_path or p.url
            if p.action == "rename":
                print(f"  [{tag:8s}] ({p.item_id}) {p.old_rel_path} -> {target}")
                continue
            extra = f" [{p.version}]" if p.version else ""
            if p.action == "update":
                extra = f" [{p.old_version} -> {p.version}]"
            print(f"  [{tag:8s}] ({p.item_id}) {p.format:10s} -> {target}{extra}")
        _print_notices(items, plan, failed=[], catalog_loaded=catalog_loaded)
        return 0

    library_dir.mkdir(parents=True, exist_ok=True)
    _save_json_atomic(
        library_dir / "manning-library.json",
        {
            "fetched": _now_iso(),
            "items": [it.to_dict() for it in items],
        },
    )

    for p in plan:
        if p.action == "link":
            _record_entry(manifest, p, library_dir, status="link", valid=None)
        elif p.action == "skip":
            if p.existing_untracked:
                _record_entry(manifest, p, library_dir, status="present", valid=True)
            elif p.manifest_key in manifest:
                _backfill_manifest_metadata(manifest[p.manifest_key], p)

    renamed = 0
    for entry in renames:
        old_path = library_dir / entry.old_rel_path
        new_path = library_dir / entry.rel_path
        if not old_path.is_file():
            continue
        if old_path.resolve() != new_path.resolve():
            new_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(old_path, new_path)
            _prune_empty_dir(old_path.parent, library_dir)
        _record_entry(manifest, entry, library_dir, status="present", valid=True, rehash=False)
        renamed += 1

    _save_manifest(manifest_path, manifest)
    if renamed:
        print(f"Renamed {renamed} existing file(s) in place.")

    downloaded = 0
    failed: list[PlanEntry] = []

    if todo and args.delay > 0:
        time.sleep(args.delay)

    for idx, entry in enumerate(todo, start=1):
        final_path = library_dir / entry.rel_path
        part_path = final_path.with_name(final_path.name + ".part")
        verb = "Updating" if entry.action == "update" else "Downloading"
        print(f"({idx}/{len(todo)}) {verb} {entry.rel_path}", flush=True)

        ok = False
        detected_type: str | None = None
        cd_ext: str | None = None
        for attempt in (1, 2):
            try:
                _, cd_ext = client.download_file(entry.url, part_path, progress=args.progress)
                detected_type = detect_file_type(part_path)
                if validate_file(part_path, entry.format):
                    ok = True
                    break
                detail = f"got {detected_type}" if detected_type else "truncated, corrupted, or HTML response"
                print(
                    f"  Warning (attempt {attempt}/2): invalid {entry.format} ({detail})",
                    file=sys.stderr,
                )
            except (ManningAuthError, ManningBlockedError):
                part_path.unlink(missing_ok=True)
                _save_manifest(manifest_path, manifest)
                raise
            except Exception as exc:
                print(f"  Warning (attempt {attempt}/2): {exc}", file=sys.stderr)
            part_path.unlink(missing_ok=True)

        if ok:
            if entry.format == "audio":
                actual_ext = cd_ext if cd_ext in {".zip", ".mp3", ".m4b"} else (
                    f".{detected_type}" if detected_type in {"zip", "mp3", "m4b"} else None
                )
                if actual_ext and final_path.suffix.lower() != actual_ext:
                    final_path = final_path.with_suffix(actual_ext)
                    entry.rel_path = final_path.relative_to(library_dir).as_posix()

            archived_rel: str | None = None
            if entry.action == "update":
                old_source = (library_dir / entry.old_rel_path) if entry.old_rel_path else final_path
                archived = _archive_old_file(old_source, final_path, entry.old_version, library_dir)
                if archived and archived.is_file():
                    archived_rel = archived.relative_to(library_dir).as_posix()
                    print(f"  Preserved previous version -> {archived_rel}")

            final_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(part_path, final_path)

            if not entry.isbn and entry.format in ("epub", "epub3"):
                isbns = extract_epub_isbns(final_path)
                if isbns:
                    entry.isbn = isbns[0]
                    for row in manifest.values():
                        if row.get("id") == entry.item_id and not row.get("isbn"):
                            row["isbn"] = entry.isbn
                    for other in todo:
                        if other.item_id == entry.item_id and not other.isbn:
                            other.isbn = entry.isbn

            _record_entry(
                manifest,
                entry,
                library_dir,
                status="present",
                valid=True,
                archived_rel=archived_rel,
            )
            downloaded += 1
        else:
            part_path.unlink(missing_ok=True)
            _record_entry(manifest, entry, library_dir, status="failed", valid=False)
            failed.append(entry)

        _save_manifest(manifest_path, manifest)
        if idx < len(todo) and args.delay > 0:
            time.sleep(args.delay)

    _print_notices(items, plan, failed=failed, catalog_loaded=catalog_loaded)
    print(f"Done: {downloaded}/{len(todo)} succeeded, {len(failed)} failed. Manifest: {manifest_path}")
    return 1 if failed else 0


def _print_notices(
    items: list[LibraryItem],
    plan: list[PlanEntry],
    failed: list[PlanEntry],
    *,
    catalog_loaded: bool = True,
) -> None:
    withdrawn = [
        it for it in items
        if it.kind == "book" and (it.cancelled or (catalog_loaded and not it.in_catalog))
    ]
    if withdrawn:
        print(f"\nCanceled MEAPs / withdrawn from catalog ({len(withdrawn)}):")
        for it in withdrawn:
            state = "canceled" if it.cancelled else "not in catalog"
            print(f"  - {it.title} ({state})")

    links = [p for p in plan if p.action == "link"]
    if links:
        print(f"\nExternal code repositories ({len(links)}, recorded in manifest.json):")
        for p in links:
            print(f"  - {p.title}: {p.url}")

    if failed:
        print(f"\nFailed downloads ({len(failed)}, will retry on next run):", file=sys.stderr)
        for p in failed:
            print(f"  - {p.rel_path} ({p.title})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (ManningAuthError, ManningBlockedError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
