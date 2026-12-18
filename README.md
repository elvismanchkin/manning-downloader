# manning-downloader

Resumable Python 3.12 CLI for backing up your owned [Manning Publications](https://www.manning.com/dashboard) library: ebooks (`PDF`, `EPUB`, `EPUB3`, `Kindle`/`.mobi`), downloadable audiobooks, and S3-hosted code sample archives (`.zip`, `.tgz`, `.tar.gz`, `.7z`).

Inspired by the Manning dashboard protocol documented in [federico-moran/manning-downloader](https://github.com/federico-moran/manning-downloader).

## Features

- **All formats by default** (`pdf`, `epub`, `epub3`, `kindle`, `audio`, `supplement`), including dual `EPUB` + `EPUB3` when a title offers both, and S3 code archives attached to books or liveVideos. External GitHub code links are recorded in `manifest.json`.
- **Per-book folder layout** (`<book_slug>/<Title>.<ext>`) by default, or `--flat` for single-folder storage.
- **Structural file validation** on every download before atomic rename (`PDF` `%%EOF`, `EPUB` `mimetype`, `Kindle` `BOOKMOBI`, `ZIP`, `7z`, `GZIP` trailer size, `MP3`/`M4B`), since Manning does not expose `Content-Length` or checksums.
- **Idempotent resume & integrity manifest**: tracks SHA-256, bytes, version, and ISBN (extracted from EPUB OPF metadata or optional `--fetch-catalog`) in `manifest.json`, with `--skip-existing`, `--update` (archives prior MEAP versions), `--dry-run`, and offline `--verify-only`.
- **Chrome TLS/HTTP2 impersonation** (`curl_cffi` with `impersonate="chrome"`) and polite pacing (`--delay 5.0` default) to avoid bot-filter blocks.
- **Host-scoped auth**: `JSESSIONID` is sent only to `www.manning.com` and never to S3 code downloads.

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`

## Installation

### With `uv` (recommended)

```bash
git clone https://github.com/elvismanchkin/manning-downloader.git
cd manning-downloader
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### With `pip`

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Authentication (`JSESSIONID`)

Manning requires only your logged-in `JSESSIONID` session cookie from `https://www.manning.com`:

1. Log in at `https://www.manning.com/dashboard`.
2. Open DevTools (`F12`) → **Application** → **Cookies** → `https://www.manning.com`.
3. Filter for `JSESSIONID` and copy its value.
4. Save it locally with restricted permissions (`chmod 600`):

```bash
# Put either the bare value, JSESSIONID=<value>, or a Netscape cookies.txt export
nano cookies.txt
chmod 600 cookies.txt
```

> **Privacy & Security:**
> - Never commit, share, or paste `cookies.txt` (it is in `.gitignore`).
> - Manning watermarks downloaded ebooks with your name and email address. Keep your backup library private.

## Usage

### Direct CLI (`manning-dl`)

```bash
# Preview bookshelf and planned downloads without touching disk
.venv/bin/manning-dl -c cookies.txt -l ./library --dry-run

# Test a single file download with live MB progress
.venv/bin/manning-dl -c cookies.txt -l ./library --progress --max-downloads 1

# Download a specific book (by product ID, slug, or title substring)
.venv/bin/manning-dl -c cookies.txt -l ./library --progress -k modern_c

# Full resumable backup (all formats)
.venv/bin/manning-dl -c cookies.txt -l ./library --progress

# Download only PDF and EPUB
.venv/bin/manning-dl -c cookies.txt -l ./library -f pdf,epub

# Re-download updated MEAPs / newer versions (archives prior file with version tag)
.venv/bin/manning-dl -c cookies.txt -l ./library --update

# Verify downloaded files offline against manifest.json SHA-256 hashes
.venv/bin/manning-dl -l ./library --verify-only
```

### Convenience Wrapper (`backup.sh`)

Copy `.env.example` to `.env` (gitignored) and point `LIBRARY_PATH` at your backup drive:

```bash
cp .env.example .env
# Edit .env:
# LIBRARY_PATH=/path/to/your/manning-library
```

Then run:

```bash
./backup.sh --dry-run
./backup.sh --progress
```

## CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `-c`, `--cookie-file` | *(required unless `--verify-only`)* | File containing `JSESSIONID` (raw value, `JSESSIONID=...`, `Cookie:` header, or Netscape `cookies.txt`). |
| `-l`, `--library-path` | *(required)* | Target folder for books, `manifest.json`, and `manning-library.json`. |
| `-f`, `--formats` | `pdf,epub,epub3,kindle,audio,supplement` | Comma-separated formats to include (repeatable). |
| `--plain-epub` | off | Download only standard `EPUB` and skip `EPUB3`. |
| `--flat` | off | Save all files directly in `--library-path` instead of `<book_slug>/` subfolders. |
| `--skip-existing` / `--no-skip-existing` | on | Skip valid files already on disk and record them into `manifest.json`. |
| `--update` | off | Re-download items whose MEAP version or catalog date changed (archives prior copy). |
| `--dry-run` | off | Fetch bookshelf and print plan without creating folders or writing files. |
| `-k`, `--book` | all | Filter by product ID, slug, or case-insensitive title substring (repeatable). |
| `--max-downloads N` | unlimited | Stop after downloading `N` files. |
| `--delay SEC` | `5.0` | Polite pause in seconds between requests/downloads. |
| `--retries N` | `3` | Retry count for transient `429`/`5xx`/network errors (fails fast on `Connection refused`). |
| `--fetch-catalog` | off | Also query Manning's public catalog endpoint for extra ISBN/update metadata. |
| `--progress` | off | Show per-file downloaded MB progress on stderr. |
| `--verify-only` | off | Offline SHA-256 verification against `manifest.json` + stray `.part` detection. |

## Output Layout

```text
<library-path>/
├── manifest.json
├── manning-library.json
├── modern_c_third_edition/
│   ├── Modern C, Third Edition.pdf
│   ├── Modern C, Third Edition.epub
│   ├── Modern C, Third Edition (EPUB3).epub
│   └── Modern C, Third Edition - code.zip
└── ...
```

## Notes & Limitations

- **Scope:** Downloads owned books (`PDF`, `EPUB`, `EPUB3`, `Kindle`), downloadable audiobooks, and S3-hosted code archives. Interactive `liveProject`s and streamed `liveVideo` courses are indexed in `manning-library.json` (with any S3 code archives downloaded and GitHub code repos recorded as `link` entries in `manifest.json`).
- **Rate limits:** Keep `--delay` at `5.0`s or higher and avoid rapid repeated runs; Manning's origin may temporarily refuse TCP connections if hammered.
- **Session expiry:** If `JSESSIONID` expires mid-run, Manning redirects to `login.manning.com` and `manning-dl` exits cleanly after saving `manifest.json`. Refresh `cookies.txt` and re-run to resume where you left off.

## Development & Tests

```bash
.venv/bin/pytest -v
```

## License

[MIT](LICENSE)
