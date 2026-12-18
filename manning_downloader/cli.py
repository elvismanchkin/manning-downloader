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
from .parser import ALL_FORMATS, PlanEntry, build_plan, enrich_with_catalog, parse_bookshelf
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


def _archive_old_file(full_path: Path, old_version: str) -> Path | None:
    if not full_path.is_file():
        return None
    tag = re.sub(r"[^A-Za-z0-9._-]+", "_", old_version).strip("_") or "prev"
    suffixes = ".tar.gz" if full_path.name.endswith(".tar.gz") else full_path.suffix
    stem = full_path.name[: -len(suffixes)] if suffixes else full_path.name
    archived = full_path.with_name(f"{stem} ({tag}){suffixes}")
    counter = 2
    while archived.exists():
        archived = full_path.with_name(f"{stem} ({tag}_{counter}){suffixes}")
        counter += 1
    os.replace(full_path, archived)
    return archived


def _record_entry(
    entries: dict[str, dict],
    entry: PlanEntry,
    library_dir: Path,
    status: str,
    valid: bool | None,
) -> None:
    prev = entries.get(entry.manifest_key, {})
    full_path = (library_dir / entry.rel_path) if entry.rel_path else None
    is_present = bool(full_path and status == "present" and full_path.is_file())
    entries[entry.manifest_key] = {
        "store": "manning",
        "id": entry.item_id,
        "isbn": entry.isbn or prev.get("isbn") or "",
        "title": entry.title,
        "authors": entry.authors,
        "slug": entry.slug or "",
        "format": entry.format,
        "source_format": entry.source_format,
        "file": entry.rel_path,
        "bytes": full_path.stat().st_size if is_present and full_path else 0,
        "sha256": sha256_file(full_path) if is_present and full_path else "",
        "valid": valid,
        "status": status,
        "drm": "watermarked",
        "version": entry.version,
        "meap": entry.meap,
        "url": entry.url,
        "added": prev.get("added") or _now_iso(),
        "updated": _now_iso(),
    }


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
        help="Store all files directly in library-path instead of per-book <book_slug>/ folders.",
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
        help="Also query Manning's public catalog endpoint for extra ISBN/update metadata (off by default).",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Re-download books whose MEAP version or catalog date changed (archives prior copy).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview bookshelf and planned downloads without writing files or manifest.json.",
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
    plan = build_plan(
        items,
        formats=formats,
        manifest=manifest,
        library_dir=library_dir,
        flat=args.flat,
        plain_epub=args.plain_epub,
        skip_existing=args.skip_existing,
        update=args.update,
        book_filters=args.books,
    )

    action_counts = Counter(p.action for p in plan)
    fmt_counts = Counter(p.format for p in plan if p.action != "link")
    todo = [p for p in plan if p.action in ("download", "update")]
    if args.max_downloads is not None:
        todo = todo[: args.max_downloads]

    print(
        "Plan: "
        + ", ".join(f"{n} {k}" for k, n in sorted(action_counts.items()))
        + f" | this run: {len(todo)} file(s)"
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
            elif p.manifest_key in manifest and not manifest[p.manifest_key].get("isbn") and p.isbn:
                manifest[p.manifest_key]["isbn"] = p.isbn
    _save_manifest(manifest_path, manifest)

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
            # Adjust extension for audio downloads if server sent mp3/m4b instead of zip.
            if entry.format == "audio":
                actual_ext = cd_ext if cd_ext in {".zip", ".mp3", ".m4b"} else (
                    f".{detected_type}" if detected_type in {"zip", "mp3", "m4b"} else None
                )
                if actual_ext and final_path.suffix.lower() != actual_ext:
                    final_path = final_path.with_suffix(actual_ext)
                    entry.rel_path = final_path.relative_to(library_dir).as_posix()

            if entry.action == "update" and final_path.is_file():
                archived = _archive_old_file(final_path, entry.old_version)
                if archived:
                    print(f"  Archived previous version -> {archived.name}")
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

            _record_entry(manifest, entry, library_dir, status="present", valid=True)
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
    items: list,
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
