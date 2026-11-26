# gmail-unsubscriber

Interactive Gmail unsubscribe CLI tool. It inspects the latest 100 inbox emails via the Gmail API for `List-Unsubscribe` HTTP(S) URLs, prompts you to confirm each unsubscribe candidate (unless `--yes` is passed), visits approved URLs with Playwright Chromium, and records results so the same URL or sender is never processed twice.

## Installation

1. Create and activate a virtual environment (recommended):

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

2. Install Python dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Install the Playwright Chromium browser:

   ```bash
   playwright install chromium
   ```

## Gmail API Credentials (`credentials.json`)

This tool requires a Google Cloud OAuth 2.0 client credentials file named `credentials.json` in the project root directory.

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Go to **APIs & Services → Library**, search for **Gmail API**, and enable it.
3. Go to **APIs & Services → OAuth consent screen**:
   - Select **External** as the user type.
   - Fill in the required app name, support email, and developer contact email.
   - Add the scope `https://www.googleapis.com/auth/gmail.readonly`.
   - Add your Gmail address under **Test users**.
4. Go to **APIs & Services → Credentials**:
   - Click **Create Credentials → OAuth client ID**.
   - Choose **Desktop app** as the application type.
   - Download the JSON file and save it as `credentials.json` in the root of this repository.

> **Note:** On the first run, a browser window will open to complete the OAuth 2.0 consent flow and save `token.json` locally for subsequent runs. Do not commit `credentials.json` or `token.json` to version control.

## Running the Tool

```bash
python main.py [OPTIONS]
```

### Interactive Prompts

By default, for each new unsubscribe candidate the CLI prompts:

- `y` / `yes` — Visit the unsubscribe URL.
- `n` / `no` (default) — Skip this sender and record `USER_SKIPPED` so it is not asked again.
- `a` / `all` — Approve all remaining candidates in the current run.
- `q` / `quit` — Stop the run immediately.

### CLI Options

| Option | Default | Description |
| --- | --- | --- |
| `--headed` | `False` | Run Playwright Chromium in headed (visible) mode, useful for debugging. |
| `--dry-run` | `False` | Discover unsubscribe URLs without visiting them or updating `processed_list.json` / `subscription_log.csv`. |
| `-y`, `--yes` | `False` | Skip interactive confirmation prompts and unsubscribe automatically. |
| `--quota-rate UNITS` | `60.0` | Maximum Gmail API quota units per second (targets 60% of the 6,000 units/min per-user cap). Lower this if you hit `403` rate-limit errors. |
| `-v`, `--verbose` | `False` | Enable `DEBUG`-level logging. |
| `--delay-min SECS` | `3.0` | Minimum random delay (in seconds) between browser requests. |
| `--delay-max SECS` | `7.0` | Maximum random delay (in seconds) between browser requests. |

### Examples

Preview discovered unsubscribe URLs without visiting them:

```bash
python main.py --dry-run
```

Run interactively with a visible browser window:

```bash
python main.py --headed
```

Auto-approve all candidates with custom request delays and lower Gmail API quota rate:

```bash
python main.py --yes --delay-min 5 --delay-max 10 --quota-rate 30
```

## Output & State Files

- `token.json` — Cached OAuth 2.0 token generated after first sign-in.
- `processed_list.json` — Idempotency store tracking visited and user-skipped URLs/senders.
- `subscription_log.csv` — Append-only CSV log (`Date`, `Sender`, `Subject`, `URL`, `Status`, `Detail`).
- `logs/run_<timestamp>.log` — Timestamped execution log for each run.
