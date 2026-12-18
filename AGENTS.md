# AGENTS.md

Repository for `manning-downloader`: a resumable Python 3.12 CLI for backing up owned Manning Publications ebooks, audiobooks, and S3-hosted code samples.

## Layout

- `manning_downloader/parser.py` — Pure HTML bookshelf parser (`/dashboard/getLicensesAjax`), catalog metadata join (`publishedDate`, `lastSignificantDate`, `meapStart`, `isbn`, `nextEdition`), `<book_slug>_<year>/<Title> (<year>).<ext>` and `<book_slug>_meap/<Title> (MEAP vN, <year>).<ext>` naming, and download/rename/update planner.
- `manning_downloader/validator.py` — Structural file validation (`PDF`, `EPUB`, `Kindle`/`BOOKMOBI`, `ZIP`, `7z`, `GZIP`, `MP3`/`M4B`), EPUB OPF ISBN extraction, and offline `--verify-only` SHA-256 verification.
- `manning_downloader/client.py` — Tolerant `JSESSIONID` cookie loader and `curl_cffi` (`impersonate="chrome"`) HTTP client with `www.manning.com`-only cookie scoping, login-redirect detection, and fail-fast `ManningBlockedError`.
- `manning_downloader/cli.py` — `manning-dl` CLI, atomic `manifest.json` persistence, MEAP update archiving, and summary notices.
- `tests/test_manning_downloader.py` — Offline `pytest` unit suite.
- `backup.sh` — Convenience wrapper sourcing optional gitignored `.env` (`COOKIE_FILE`, `LIBRARY_PATH`).
- `.env` / `cookies.txt` — Untracked local config and session cookie (`chmod 600`). **Never commit, log, or echo cookie values or personal mount paths.**

## Common Commands

- Run tests:
  ```bash
  .venv/bin/pytest -v
  ```
- Preview planned downloads without touching disk:
  ```bash
  ./backup.sh --dry-run
  ```
- Test a small slice (1–2 files or a single title):
  ```bash
  ./backup.sh --progress --max-downloads 2
  ./backup.sh --progress -k <product-id-or-slug>
  ```
- Run full / incremental backup (resumable via `manifest.json`):
  ```bash
  ./backup.sh --progress
  ```
- Check release years, active MEAP versions, and available updates without downloading:
  ```bash
  ./backup.sh --check-updates
  ```
- Refresh updated MEAPs / newer versions (preserves prior copy alongside new):
  ```bash
  ./backup.sh --progress --update
  ```
- Rename existing files in place to current year/MEAP convention without re-downloading:
  ```bash
  ./backup.sh --rename-existing
  ```
- Offline integrity check (SHA-256 + stray `.part` scan):
  ```bash
  .venv/bin/manning-dl -l <library-path> --verify-only
  ```

## Manning Platform & Operational Notes

- **Endpoints:**
  - Bookshelf (single unpaged HTML table): `GET https://www.manning.com/dashboard/getLicensesAjax?isDropboxIntegrated=&order=purchaseDate&sort=desc&filter=all`
  - Ebook download (chunked, no `Content-Length`, email-watermarked): `GET https://www.manning.com/dashboard/download?productId=<id>&downloadFormat=PDF|EPUB|EPUB3|KINDLE`
  - Audiobook download: `GET https://www.manning.com/dashboard/downloadAudio?externalId=<id>`
  - Code samples: direct S3 archives (`.zip`, `.tgz`, `.tar.gz`, `.7z`, including on `liveVideo` rows) or GitHub repo URLs (recorded as `link` in `manifest.json`).
  - Public catalog (enabled by default, `--no-fetch-catalog` to disable): `GET https://www.manning.com/api/search/productsAutocompleteInfo?new=true` — provides `publishedDate`, `lastSignificantDate`, `expectedPublishDate`, `meapStart`, `isbn`, and `nextEdition`.
- **Format & version coverage:** All formats downloaded by default (`pdf,epub,epub3,kindle,audio,supplement`). Titles offering both `EPUB` and `EPUB3` save both unless `--plain-epub` is passed. Naming appends `(YYYY)` or `(YYYY, upd YYYY)` (only when update year > release year) and `(MEAP vN, YYYY)` for active MEAPs. On `--update`, prior MEAP/book versions are kept alongside new downloads (moving archived files into the new `<slug>_<year>/` folder when a MEAP graduates) and tracked in `archived_files`. Because Manning gives no sizes/hashes, every download streams to `.part` and must pass structural validation before atomic `os.replace()`.
- **Bot/rate-limit behavior (critical):**
  - Manning's origin (`www.manning.com`, plain nginx) enforces progressive IP-level TCP `Connection refused` bans (~20 min first offense, ~1 hour repeat) when hit by plain Python `requests` TLS fingerprints.
  - Keep `curl_cffi` (`impersonate="chrome"`) and keep `--delay` at `>= 5.0`s (including between `getLicensesAjax` and the catalog/first download). Verified with catalog fetch enabled (2,302 products) and 268 consecutive file downloads (~46 min) with 0 errors/blocks.
  - `ManningBlockedError` intentionally fails fast on `Connection refused`—never hammer retries during a cooldown. Note that an existing browser tab can keep working over an `ESTABLISHED` HTTP/2 keep-alive socket while new TCP SYNs are rejected; test reachability in a fresh Incognito window.
- **Session cookie (`JSESSIONID`):**
  - Only `JSESSIONID` from `https://www.manning.com` is needed (sent strictly to `www.manning.com`, never to S3 hosts).
  - Expires after ~1–2 hours idle (redirects to `login.manning.com`), exiting cleanly after saving `manifest.json` so re-runs resume seamlessly.
  - Filter DevTools Cookies by `JSESSIONID` before copying to avoid grabbing unrelated cookies.

## Git & Publishing Conventions

- **Identity:** Always commit as `Elvis Manchkin <elvis.manchkin@gmail.com>` (pinned in `.git/config`). Verify `git log -1 --format="%an <%ae>"` before pushing.
- **Pushing:** `origin` uses HTTPS (`https://github.com/elvismanchkin/manning-downloader.git`) to avoid SSH alias rewrites; push via `gh`:
  ```bash
  git -c credential.helper='!gh auth git-credential' push origin main
  ```
- **Secrets:** Never commit `cookies.txt`, `.env`, `manifest.json`, `manning-library.json`, logs, or personal paths.
