"""Unit tests for manning_downloader."""

from __future__ import annotations

import gzip
import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from curl_cffi import requests as cffi_requests

from manning_downloader import cli
from manning_downloader.client import ManningAuthError, ManningBlockedError, ManningClient, load_jsessionid
from manning_downloader.parser import (
    build_plan,
    enrich_with_catalog,
    item_filename_tag,
    parse_bookshelf,
    safe_filename,
    slugify_folder,
)
from manning_downloader.validator import (
    detect_file_type,
    extract_epub_isbns,
    normalize_isbn13,
    sha256_file,
    validate_file,
    verify_library,
)

SAMPLE_BOOKSHELF_HTML = """
<table id="license-table">
<tbody>
<tr class="license-row" is-meap="false" is-book="true" is-video="false">
    <td class="product-title-column" data-sort="Tidy Testing in Action, Second Edition">
        <div class="product-cover-image-column">
            <a href="/books/tidy-testing-in-action-second-edition"></a>
        </div>
        <div class="product-title">Tidy Testing in Action, Second Edition</div>
        <div class="product-authorship">Ada Example, Bo Sample</div>
        <a href="https://manning-content.s3.amazonaws.com/download/1/abc/tidy-testing-code.zip" title="download code samples"></a>
        <div class="downloads-and-more">
            <a href="/dashboard/download?productId=1001&amp;downloadFormat=EPUB">download epub</a>
            <a href="/dashboard/download?productId=1001&amp;downloadFormat=KINDLE">download kindle</a>
            <a href="/dashboard/download?productId=1001&amp;downloadFormat=PDF">download pdf</a>
            <a href="/dashboard/downloadAudio?externalId=tidy1">download audio</a>
        </div>
    </td>
</tr>
<tr class="license-row" is-meap="true" is-book="true" is-video="false">
    <td class="product-title-column" data-sort="Agents &amp; Tools: A Field Guide">
        <div class="product-cover-image-column">
            <a href="/books/agents-and-tools"></a>
        </div>
        <div class="product-title">Agents &amp; Tools: A Field Guide</div>
        <div class="product-authorship">Ren&#233; Muster<br><i>Foreword by Someone Else</i></div>
        <div class="meap-last-updated">version: 12, last updated: 2026-07-14</div>
        <a href="https://github.com/example/agents-code" title="download code samples"></a>
        <div class="downloads-and-more">
            <a href="/dashboard/download?productId=2002&amp;downloadFormat=EPUB">download epub</a>
            <a href="/dashboard/download?productId=2002&amp;downloadFormat=EPUB3">download epub3</a>
            <a href="/dashboard/download?productId=2002&amp;downloadFormat=PDF">download pdf</a>
        </div>
    </td>
</tr>
<tr class="license-row" is-meap="true" is-book="true" is-video="false">
    <td class="product-title-column" data-sort="Tiny Shell Projects">
        <div class="product-cover-image-column">
            <a href="/books/tiny-shell-projects-cx"></a>
        </div>
        <div class="product-title">Tiny Shell Projects</div>
        <div class="product-authorship">Cy Placeholder</div>
        <div class="meap-last-updated">version: 7, last updated: 2025-08-18</div>
        <div class="meap-cancelled">canceled</div>
        <a href="https://manning-content.s3.amazonaws.com/download/3/code.7z" title="download code samples"></a>
        <div class="downloads-and-more">
            <a href="/dashboard/download?productId=3003&amp;downloadFormat=PDF">download pdf</a>
        </div>
    </td>
</tr>
<tr class="license-row" is-meap="false" is-book="false" is-video="false">
    <td class="product-title-column" data-sort="Your First Service: Create It">
        <div class="product-cover-image-column">
            <a href="https://liveproject.manning.com/project/1468/1087"></a>
        </div>
        <div class="product-title">Your First Service: Create It</div>
    </td>
</tr>
<tr class="license-row" is-meap="false" is-book="false" is-video="true">
    <td class="product-title-column" data-sort="Machine Learning in Motion">
        <div class="product-cover-image-column">
            <a href="/livevideo/machine-learning-in-motion"></a>
        </div>
        <div class="product-title">Machine Learning in Motion</div>
        <a href="https://s3-us-west-2.amazonaws.com/manning-code/ML_Code.zip" title="download code samples"></a>
    </td>
</tr>
</tbody>
</table>
"""

SAMPLE_CATALOG = [
    {
        "id": 1001,
        "title": "Tidy Testing in Action, Second Edition",
        "isbn": "9781617299995",
        "publishedDate": "2024-05-02T00:00:00Z",
        "lastSignificantDate": "2025-11-02T00:00:00Z",
        "meapStart": "2023-01-10T00:00:00Z",
        "subtitle": "Clean patterns",
        "tags": ["testing", "python"],
        "nextEdition": 9999,
    },
    {
        "id": 2002,
        "title": "Agents & Tools: A Field Guide",
        "isbn": "1617299995",
        "expectedPublishDate": "2026-10-15T00:00:00Z",
        "lastSignificantDate": "2026-07-14T00:00:00Z",
        "meapStart": "2025-09-01T00:00:00Z",
        "tags": ["ai"],
    },
    {
        "id": 9999,
        "title": "Tidy Testing in Action, Third Edition",
    },
]


def _write_valid_pdf(path: Path, body: bytes = b"1 0 obj\n<<>>\nendobj\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.7\n" + body + b"%%EOF\n")


def _write_valid_epub(path: Path, isbn: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        ident = f"<dc:identifier>urn:isbn:{isbn}</dc:identifier>" if isbn else ""
        zf.writestr("OEBPS/content.opf", f"<package><metadata>{ident}</metadata></package>")


def _write_valid_mobi(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 60 + b"BOOKMOBI" + b"\x00" * 32)


def _write_valid_zip(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("README.txt", "hello")


def _write_valid_gzip(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as gz:
        gz.write(b"manning code archive payload" * 10)


def _write_valid_7z(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)


def test_parse_bookshelf_and_catalog_enrichment() -> None:
    items = parse_bookshelf(SAMPLE_BOOKSHELF_HTML)
    assert [it.kind for it in items] == ["book", "book", "book", "project", "video"]

    enriched = enrich_with_catalog(items, SAMPLE_CATALOG)
    b1, b2, b3 = enriched[0], enriched[1], enriched[2]

    assert b1.id == 1001
    assert b1.slug == "tidy-testing-in-action-second-edition"
    assert b1.formats == ["EPUB", "KINDLE", "PDF"]
    assert b1.audio_url == "https://www.manning.com/dashboard/downloadAudio?externalId=tidy1"
    assert b1.in_catalog is True
    assert b1.isbn == "9781617299995"
    assert b1.published_date == "2024-05-02"
    assert b1.last_updated == "2025-11-02"
    assert b1.meap_start == "2023-01-10"
    assert b1.next_edition == 9999
    assert b1.next_edition_title == "Tidy Testing in Action, Third Edition"
    assert b1.next_edition_owned is False

    assert b2.id == 2002
    assert b2.authors == "René Muster"
    assert b2.is_meap is True
    assert b2.meap_version == 12
    assert b2.meap_updated == "2026-07-14"
    assert b2.formats == ["EPUB", "EPUB3", "PDF"]

    assert b3.id == 3003
    assert b3.cancelled is True
    assert b3.in_catalog is False


def test_naming_and_plan_year_and_meap_tags(tmp_path: Path) -> None:
    items = enrich_with_catalog(parse_bookshelf(SAMPLE_BOOKSHELF_HTML), SAMPLE_CATALOG)
    assert slugify_folder(items[0]) == "tidy_testing_in_action_second_edition_2024"
    assert slugify_folder(items[1]) == "agents_and_tools_meap"
    assert item_filename_tag(items[0]) == "(2024, upd 2025)"
    assert item_filename_tag(items[1]) == "(MEAP v12, 2026)"
    assert safe_filename("Agents & Tools: A Field Guide") == "Agents & Tools - A Field Guide"

    # Same release & update year -> only single year shown
    same_year_catalog = [{**SAMPLE_CATALOG[0], "lastSignificantDate": "2024-08-01T00:00:00Z"}]
    same_year_items = enrich_with_catalog(parse_bookshelf(SAMPLE_BOOKSHELF_HTML), same_year_catalog)
    assert item_filename_tag(same_year_items[0]) == "(2024)"

    plan = build_plan(items, library_dir=tmp_path)
    by_key = {p.manifest_key: p for p in plan}

    assert by_key["1001|pdf"].rel_path == (
        "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025).pdf"
    )
    assert by_key["1001|kindle"].rel_path == (
        "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025).mobi"
    )
    assert by_key["1001|audio"].rel_path == (
        "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025) - audio.zip"
    )
    assert by_key["1001|supplement"].rel_path == (
        "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025) - code.zip"
    )
    # Downloads both EPUB and EPUB3 with MEAP tag
    assert by_key["2002|epub"].source_format == "EPUB"
    assert by_key["2002|epub"].rel_path == "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v12, 2026).epub"
    assert by_key["2002|epub3"].source_format == "EPUB3"
    assert by_key["2002|epub3"].rel_path == (
        "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v12, 2026) (EPUB3).epub"
    )
    # GitHub code link recorded as link, not download
    assert by_key["2002|supplement"].action == "link"
    assert by_key["2002|supplement"].rel_path == ""
    # .7z supplement preserves extension
    assert by_key["3003|supplement"].rel_path == (
        "tiny_shell_projects_cx_meap/Tiny Shell Projects (MEAP v7, 2025) - code.7z"
    )
    # Video S3 code archive included (no year)
    assert by_key["machine_learning_in_motion|supplement"].action == "download"
    assert by_key["machine_learning_in_motion|supplement"].rel_path == (
        "machine_learning_in_motion/Machine Learning in Motion - code.zip"
    )


def test_plan_skip_existing_rename_and_meap_update(tmp_path: Path) -> None:
    items = enrich_with_catalog(parse_bookshelf(SAMPLE_BOOKSHELF_HTML), SAMPLE_CATALOG)

    # Pre-existing valid PDF tracked at old un-yeared path
    old_pdf = tmp_path / "tidy_testing_in_action_second_edition" / "Tidy Testing in Action, Second Edition.pdf"
    _write_valid_pdf(old_pdf)

    # Tracked MEAP book at older version v11
    old_meap_pdf = tmp_path / "agents_and_tools_meap" / "Agents & Tools - A Field Guide (MEAP v11, 2026).pdf"
    _write_valid_pdf(old_meap_pdf)
    manifest = {
        "1001|pdf": {
            "status": "present",
            "file": "tidy_testing_in_action_second_edition/Tidy Testing in Action, Second Edition.pdf",
            "version": "",
        },
        "2002|pdf": {
            "status": "present",
            "file": "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v11, 2026).pdf",
            "version": "MEAP v11 (2026-06-01)",
        },
    }

    plan_rename = build_plan(items, manifest=manifest, library_dir=tmp_path, rename_existing=True, update=False)
    by_key = {p.manifest_key: p for p in plan_rename}
    assert by_key["1001|pdf"].action == "rename"
    assert by_key["1001|pdf"].old_rel_path == "tidy_testing_in_action_second_edition/Tidy Testing in Action, Second Edition.pdf"
    assert by_key["1001|pdf"].rel_path == (
        "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025).pdf"
    )
    assert by_key["2002|pdf"].action == "rename"

    plan_update = build_plan(items, manifest=manifest, library_dir=tmp_path, update=True)
    by_key_upd = {p.manifest_key: p for p in plan_update}
    assert by_key_upd["2002|pdf"].action == "update"
    assert by_key_upd["2002|pdf"].old_version == "MEAP v11 (2026-06-01)"
    assert by_key_upd["2002|pdf"].old_rel_path == "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v11, 2026).pdf"
    assert by_key_upd["2002|pdf"].rel_path == "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v12, 2026).pdf"


def test_cli_rename_existing_and_meap_update_preserves_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("JSESSIONID=TESTVAL\n", encoding="utf-8")
    lib_dir = tmp_path / "library"

    # Existing downloaded file at old un-yeared path
    old_pdf = lib_dir / "tidy_testing_in_action_second_edition" / "Tidy Testing in Action, Second Edition.pdf"
    _write_valid_pdf(old_pdf)
    orig_hash = sha256_file(old_pdf)

    # Existing MEAP v11 file that will be updated to MEAP v12
    old_meap = lib_dir / "agents_and_tools_meap" / "Agents & Tools - A Field Guide (MEAP v11, 2026).pdf"
    _write_valid_pdf(old_meap, body=b"v11 payload\n")

    manifest = {
        "store": "manning",
        "files": {
            "1001|pdf": {
                "status": "present",
                "file": "tidy_testing_in_action_second_edition/Tidy Testing in Action, Second Edition.pdf",
                "sha256": orig_hash,
                "version": "",
            },
            "2002|pdf": {
                "status": "present",
                "file": "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v11, 2026).pdf",
                "sha256": sha256_file(old_meap),
                "version": "MEAP v11 (2026-06-01)",
            },
        },
    }
    (lib_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(ManningClient, "fetch_bookshelf", lambda self: SAMPLE_BOOKSHELF_HTML)
    monkeypatch.setattr(ManningClient, "fetch_catalog", lambda self: SAMPLE_CATALOG)

    def fake_download(self, url: str, dest_part: Path, *, progress: bool = False) -> tuple[int, str | None]:
        _write_valid_pdf(dest_part, body=b"v12 payload\n")
        return dest_part.stat().st_size, ".pdf"

    monkeypatch.setattr(ManningClient, "download_file", fake_download)

    rc = cli.main([
        "-c", str(cookie_file),
        "-l", str(lib_dir),
        "-f", "pdf",
        "-k", "1001",
        "-k", "2002",
        "--rename-existing",
        "--update",
        "--delay", "0",
    ])
    assert rc == 0

    new_pdf = lib_dir / "tidy_testing_in_action_second_edition_2024" / "Tidy Testing in Action, Second Edition (2024, upd 2025).pdf"
    assert new_pdf.is_file()
    assert not old_pdf.exists()
    assert not (lib_dir / "tidy_testing_in_action_second_edition").exists()
    assert sha256_file(new_pdf) == orig_hash

    new_meap = lib_dir / "agents_and_tools_meap" / "Agents & Tools - A Field Guide (MEAP v12, 2026).pdf"
    assert new_meap.is_file()
    assert old_meap.is_file()  # Prior MEAP v11 preserved alongside v12

    updated_manifest = json.loads((lib_dir / "manifest.json").read_text(encoding="utf-8"))["files"]
    assert updated_manifest["1001|pdf"]["published_date"] == "2024-05-02"
    assert updated_manifest["1001|pdf"]["last_updated"] == "2025-11-02"
    assert updated_manifest["1001|pdf"]["version"] == "2025-11-02"
    assert updated_manifest["2002|pdf"]["version"] == "MEAP v12 (2026-07-14)"
    assert updated_manifest["2002|pdf"]["archived_files"] == [
        "agents_and_tools_meap/Agents & Tools - A Field Guide (MEAP v11, 2026).pdf"
    ]
    assert cli.main(["-l", str(lib_dir), "--verify-only"]) == 0


def test_cli_check_updates_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("JSESSIONID=TESTVAL\n", encoding="utf-8")
    lib_dir = tmp_path / "library"

    monkeypatch.setattr(ManningClient, "fetch_bookshelf", lambda self: SAMPLE_BOOKSHELF_HTML)
    monkeypatch.setattr(ManningClient, "fetch_catalog", lambda self: SAMPLE_CATALOG)

    rc = cli.main(["-c", str(cookie_file), "-l", str(lib_dir), "--check-updates", "--delay", "0"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Release years (3 books):" in out
    assert "Active MEAPs (2):" in out
    assert "Agents & Tools: A Field Guide: MEAP v12 (2026-07-14) -> NOT DOWNLOADED" in out
    assert "Tidy Testing in Action, Third Edition" in out


def test_validators_and_isbn_extraction(tmp_path: Path) -> None:
    pdf = tmp_path / "book.pdf"
    _write_valid_pdf(pdf)
    assert validate_file(pdf, "pdf") is True
    assert validate_file(pdf, "epub") is False

    bad_pdf = tmp_path / "truncated.pdf"
    bad_pdf.write_bytes(b"%PDF-1.7\ntruncated without end marker")
    assert validate_file(bad_pdf, "pdf") is False

    html_login = tmp_path / "login.pdf"
    html_login.write_bytes(b"<!DOCTYPE html><html><body>Login</body></html>")
    assert detect_file_type(html_login) is None

    epub = tmp_path / "book.epub"
    _write_valid_epub(epub, isbn="978-1-61729-999-5")
    assert validate_file(epub, "epub") is True
    assert validate_file(epub, "epub3") is True
    assert extract_epub_isbns(epub) == ["9781617299995"]

    mobi = tmp_path / "book.mobi"
    _write_valid_mobi(mobi)
    assert validate_file(mobi, "kindle") is True

    z = tmp_path / "code.zip"
    _write_valid_zip(z)
    assert validate_file(z, "supplement") is True
    assert validate_file(z, "audio") is True

    seven_z = tmp_path / "code.7z"
    _write_valid_7z(seven_z)
    assert validate_file(seven_z, "supplement") is True

    mp3 = tmp_path / "book.mp3"
    mp3.write_bytes(b"ID3" + b"\x00" * 64)
    assert validate_file(mp3, "audio") is True

    gz = tmp_path / "code.tgz"
    _write_valid_gzip(gz)
    assert validate_file(gz, "supplement") is True

    bad_gz = tmp_path / "bad.tgz"
    bad_gz.write_bytes(gz.read_bytes()[:-6])
    assert validate_file(bad_gz, "supplement") is False

    assert normalize_isbn13("0-306-40615-2") == "9780306406157"
    assert normalize_isbn13("invalid") is None


def test_load_jsessionid_formats(tmp_path: Path) -> None:
    bare = tmp_path / "bare.txt"
    bare.write_text("ABC123DEF456\n", encoding="utf-8")
    assert load_jsessionid(bare) == "ABC123DEF456"

    kv = tmp_path / "kv.txt"
    kv.write_text("JSESSIONID=XYZ789\n", encoding="utf-8")
    assert load_jsessionid(kv) == "XYZ789"

    header = tmp_path / "hdr.txt"
    header.write_text("other=1; JSESSIONID=HDR999; path=/\n", encoding="utf-8")
    assert load_jsessionid(header) == "HDR999"

    netscape = tmp_path / "netscape.txt"
    netscape.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_www.manning.com\tFALSE\t/\tTRUE\t0\tJSESSIONID\tNET555\n",
        encoding="utf-8",
    )
    assert load_jsessionid(netscape) == "NET555"


def test_client_scopes_cookie_and_detects_login_and_block() -> None:
    fake_session = MagicMock()
    ok_resp = MagicMock(status_code=200, url="https://manning-content.s3.amazonaws.com/code.zip")
    fake_session.get.return_value = ok_resp

    client = ManningClient("SECRET_COOKIE", session=fake_session)
    client._request("https://manning-content.s3.amazonaws.com/code.zip")
    _, kwargs = fake_session.get.call_args
    assert "Cookie" not in kwargs["headers"]

    login_resp = MagicMock(status_code=200, url="https://login.manning.com/login?service=...")
    fake_session.get.return_value = login_resp
    with pytest.raises(ManningAuthError):
        client.fetch_bookshelf()

    fake_session.get.side_effect = cffi_requests.RequestsError("curl: (7) Failed to connect: Could not connect to server")
    with pytest.raises(ManningBlockedError):
        client.fetch_bookshelf()


def test_cli_dry_run_and_verify_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("JSESSIONID=TESTVAL\n", encoding="utf-8")
    lib_dir = tmp_path / "library"

    monkeypatch.setattr(ManningClient, "fetch_bookshelf", lambda self: SAMPLE_BOOKSHELF_HTML)
    monkeypatch.setattr(ManningClient, "fetch_catalog", lambda self: SAMPLE_CATALOG)

    rc = cli.main(["-c", str(cookie_file), "-l", str(lib_dir), "--dry-run", "--delay", "0"])
    assert rc == 0
    assert not lib_dir.exists()

    pdf = lib_dir / "tidy_testing_in_action_second_edition_2024" / "Tidy Testing in Action, Second Edition (2024, upd 2025).pdf"
    _write_valid_pdf(pdf)
    manifest = {
        "store": "manning",
        "files": {
            "1001|pdf": {
                "status": "present",
                "file": "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025).pdf",
                "sha256": sha256_file(pdf),
            }
        },
    }
    (lib_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert verify_library(lib_dir, manifest["files"]) == [
        {
            "file": "tidy_testing_in_action_second_edition_2024/Tidy Testing in Action, Second Edition (2024, upd 2025).pdf",
            "status": "ok",
        }
    ]
    assert cli.main(["-l", str(lib_dir), "--verify-only"]) == 0
