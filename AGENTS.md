# AGENTS.md

Repository for `manning-downloader`: a resumable Python 3.12 CLI for backing up owned Manning Publications ebooks, audiobooks, and S3-hosted code samples.

## Layout

- `manning_downloader/parser.py` — Pure HTML bookshelf parser (`/dashboard/getLicensesAjax`), catalog metadata join, `<book_slug>/<Title>.<ext>` naming, and download planner.
- `manning_downloader/validator.py` — Structural file validation (`PDF`, `EPUB`, `Kindle`/`BOOKMOBI`, `ZIP`, `7z`, `GZIP`, `MP3`/`M4B`), EPUB OPF ISBN extraction, and offline `--verify-only` SHA-256 verification.
- `manning_downloader/client.py` — Tolerant `JSESSIONID` cookie loader and `curl_cffi` (`impersonate="chrome"`) HTTP client with `www.manning.com`-only cookie scoping, login-redirect detection, and fail-fast `ManningBlockedError`.
- `manning_downloader/cli.py` — `manning-dl` CLI, atomic `manifest.json` persistence, MEAP update archiving, and summary notices.
- `tests/test_manning_downloader.py` — Offline `pytest` unit suite.
- `backup.sh` — Convenience wrapper sourcing optional gitignored `.env` (`COOKIE_FILE`, `LIBRARY_PATH`).

## Common Commands

- Run tests:
  ```bash
  .venv/bin/pytest -v
  ```
- Preview planned downloads without touching disk:
  ```bash
  ./backup.sh --dry-run
  ```
- Run incremental backup (resumable via `manifest.json`):
  ```bash
  ./backup.sh --progress
  ```
- Offline integrity check:
  ```bash
  .venv/bin/manning-dl -l <library-path> --verify-only
  ```

## Conventions & Safety

- **Secrets & personal data:** Never commit `cookies.txt`, `.env`, `manifest.json`, `manning-library.json`, logs, or hardcoded personal paths.
- **Rate limits:** Keep default `--delay 5.0`s and keep `--fetch-catalog` opt-in; Manning's origin can temporarily block IPs on aggressive request bursts.
- **Git identity:** Pinned in `.git/config` as `Elvis Manchkin <elvis.manchkin@gmail.com>`. Verify `git log -1 --format="%an <%ae>"` before pushing.
