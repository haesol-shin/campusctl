**English** | [한국어](configuration.ko.md)

# Configuration

`campusctl` uses a local TOML file for the account name and runtime settings. By default, the password stays in your operating system keyring; do not put it in `config.toml`, command arguments, or environment variables.

## Paths

| OS | Configuration directory | Data directory |
| --- | --- | --- |
| Windows | `%APPDATA%\campusctl` | `%LOCALAPPDATA%\campusctl` |
| macOS | `~/Library/Application Support/campusctl` | `~/Library/Application Support/campusctl` |
| Linux | `$XDG_CONFIG_HOME/campusctl`, or `~/.config/campusctl` | `$XDG_DATA_HOME/campusctl`, or `~/.local/share/campusctl` |

The configuration file is `config.toml` inside the configuration directory. Set `CAMPUSCTL_CONFIG_DIR` or `CAMPUSCTL_DATA_DIR` to override the respective directory. Relative `XDG_CONFIG_HOME` and `XDG_DATA_HOME` values are ignored in favor of the platform defaults. Directories are created with POSIX mode `0700` where supported; campusctl does not configure or verify Windows ACLs.

## `config.toml`

Create the initial configuration with:

```sh
campusctl config init
```

`config init` creates `config.toml` at the resolved configuration path and never overwrites an existing file. It asks for the CNU login ID and whether to save the password (default yes) only when stdin and stdout are both terminals and human output mode is selected; password input is hidden. In that interactive flow, it also offers Chromium setup with default yes if the local managed browser is missing. Otherwise pass a login ID explicitly, for example `campusctl config init --username YOUR_LOGIN_ID --json`; omitting it for a missing file is invalid usage, exit 2. An existing file is checked first and may offer password recovery without being rewritten.

Output is human-readable by default when stdout is a terminal and JSON when stdout is redirected. `--json` always selects JSON; `CAMPUSCTL_OUTPUT=json` or `CAMPUSCTL_OUTPUT=human` can override auto mode. Other `CAMPUSCTL_OUTPUT` values are ignored. The environment override does not enable prompts: prompts still require both terminal stdin and terminal stdout.

To edit settings manually or when `config init` is unavailable, use the platform-specific paths above:

- **Windows (PowerShell):** `New-Item -ItemType Directory -Force "$env:APPDATA\campusctl"`; then `notepad "$env:APPDATA\campusctl\config.toml"`.
- **macOS:** `mkdir -p "$HOME/Library/Application Support/campusctl"`; then `${EDITOR:-vi} "$HOME/Library/Application Support/campusctl/config.toml"`.
- **Linux (default path):** `mkdir -p "$HOME/.config/campusctl"`; then `${EDITOR:-vi} "$HOME/.config/campusctl/config.toml"`.

For custom `CAMPUSCTL_CONFIG_DIR` or `XDG_CONFIG_HOME`, open the resolved path from the table. TOML strings use double quotes by default; in PowerShell, use forward slashes or single-quoted TOML literal strings for Windows paths.

Replace the username placeholder locally before saving.

```toml
provider = "cnu"

[account]
username = "<login-id>"

[credentials]
provider = "keyring" # or "command"
# command = ["/absolute/path/to/credential-helper", "--profile", "<profile>"]

[browser]
# cdp_endpoint = "http://127.0.0.1:9223/json/version"
# lock_path = "/absolute/path/to/shared-browser.lock"
# executable_path = "/absolute/path/to/chromium"

[playback]
default_speed = 1.0
```

Sync reads the LMS default term unless you list the terms to collect:

```toml
[sync]
terms = ["2026/21", "2026/20"]
```

Each value is the LMS term value in `YYYY/NN` form; duplicates and other shapes are `config-invalid`. A missing or empty list keeps the default: sync shows only the LMS default term and never switches terms. With a list, sync and `--course` discovery read every listed term and join the courses. If the roster of any listed term cannot be read (including a term the LMS does not offer or one with no courses), the whole sync fails as `course-discovery-failed`, names the term and keeps the previous records. If courses in two listed terms have the same label, notice sync fails for both while a to-do row carries that label, because the row names only the label. Fetch, download and play use the term stored with each catalog row, even after you remove it from the list. `{semester}` in the material path stays one global value for courses of every term.

Material downloads can use a per-course destination. Each user chooses their own path template:

```toml
[materials]
semester = "2026-2"
download_dir = "~/School/{semester}/{course}/01_materials"
adopt_existing = true
```

`download_dir` is optional; without it, materials use `<Downloads>/campusctl/<safe course label>/` in the platform Downloads folder. The final expanded template directory is the destination. `--out DIRECTORY` overrides it for one invocation and disables recursive adoption. Templates support only whole-component `{course}` (catalog label), `{course_id}` (catalog ID) and `{semester}` (explicit user-supplied literal); `{semester}` requires `semester`. The semester is never inferred from LMS data. A leading `~/` expands to your home; defined nonempty `$NAME`/`${NAME}` variables work on every OS and `%NAME%` works on Windows. Paths must be absolute and their literal and expanded components must be safe, with no traversal, symlinks or reserved Windows names.

`adopt_existing` defaults to `false`. Enabling it requires exactly one `{course}` or `{course_id}` component; the configured destination must be no deeper than four child-directory levels below that course root. After every first-time official verified transfer, campusctl scans at most four levels and checks matching-name existing files by size, start/end samples and full bytes (samples alone cannot authorize adoption), with limits of 10,000 entries and 1,000,000,000 candidate bytes read. An identical file in the destination is reused; one elsewhere under the course root is adopted in place. A private receipt allows later retries to skip the transfer only after verifying the exact output directory and file bytes; adopted receipts also require the same course root. `doctor` validates configuration and environment references without creating directories or scanning files; its JSON `result.materials` describes the raw settings, while human output reports only default/configured and adoption on/off.

Windows cannot yet pin every scanned directory and reparse-point target securely, so opt-in adoption fails closed with `output-path-conflict` rather than using an unverified match. Leave `adopt_existing = false` for ordinary configured downloads on Windows.

`playback.default_speed` accepts `1.0`, `1.25`, or `1.5`. On Windows, write absolute TOML paths with forward slashes (for example, `C:/path/to/file`) or use single-quoted TOML literal strings.

## Authentication and first-run check

If `config init` reports that a password or local browser is still missing, run the corresponding command in a terminal:

```sh
campusctl auth set   # only if the password was not saved
campusctl setup     # only if the local browser is missing
campusctl doctor
```

If the configuration sets `browser.executable_path` to a browser that cannot be found, fix or remove that path in `config.toml`; `campusctl setup` does not replace a custom browser path.

`auth set` requires terminal stdin, prompts without echoing the password, and saves it to a secure OS keyring backend. It may prompt even when `--json` is selected or stdout is redirected; its response still follows the selected output mode. `setup` installs or checks the local Chromium browser and does not take the browser-session lock. Supported Windows installations use Windows Credential Manager. `doctor` is read-only: it checks local configuration, credential availability, browser/display setup, and catalog presence, but it does not log in, launch a browser, or run a credential helper. `auth status --check` checks keyring presence; with a command helper it runs that helper.

A fresh install can report `catalog-missing` with exit code 2 after all other setup checks pass. This is expected before the first sync; correct any earlier setup errors, then run:

```sh
campusctl sync --only lectures
```

`doctor` reports the first actionable remediation. See the [CLI contract](contracts/cli.md#response-envelope-and-exit-codes) for exit codes and response envelopes.

## Browser sessions and locking

Local playback uses headed Chromium with a persistent profile under `<data-dir>/profile/cnu`; campusctl closes the browser context when the command ends. Browser-mutating commands hold an exclusive, non-blocking lock for the full operation. The default lock is `<data-dir>/session.lock`.

For local assignment and notice fetch, set `browser.headless = true` under `[browser]` or pass global `--headless` before the command; global `--headed` overrides that setting. Headed is the default, and headless is supported for both fetch domains with local Chromium. A configured CDP browser cannot use headless mode. Official-player playback remains headed.

Observed CNU behavior is one active LMS login session per account: signing in from another browser or device can end the current session. Do not run campusctl alongside another logged-in automation on the same account.

To share an already-running browser, start and authenticate it yourself and configure a CDP endpoint and a lock shared by every client that can mutate that browser session:

```toml
[browser]
cdp_endpoint = "http://127.0.0.1:9223/json/version"
lock_path = "/absolute/path/to/shared-browser.lock"
```

Use an absolute path valid on the current OS; on Windows, write a path such as `C:/path/to/shared-browser.lock`. CDP mode attaches to the external browser and never falls back to a local one. Keep the debugging endpoint local and private, and use the same exclusive lock for every cooperating client.

## Credential helpers

For unattended credentials, set `credentials.provider = "command"` and provide `credentials.command` as an argv array with an absolute executable path. campusctl launches the helper without a shell, gives it no stdin, expects a JSON object on stdout with `username` and `password`, and enforces a 30-second timeout. Keep secrets out of arguments and logs; helper output is not echoed.

For example, a helper can emit this JSON object when invoked:

```json
{"username":"<login-id>","password":"<secret>"}
```

### Windows helper

On Windows, invoke PowerShell scripts through an explicit interpreter rather than setting a `.ps1`, `.cmd`, or `.bat` file as the executable by itself. The interpreter path in the first array item must be absolute; replace the example paths with the absolute paths on your system.

```toml
[credentials]
provider = "command"
command = ["C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe", "-NoProfile", "-File", "C:/path/helper.ps1"]
```

Each executable and argument is a separate TOML array item; paths containing spaces remain one item. For the full command-helper contract, see [credential providers](contracts/cli.md#credential-providers).

## Unattended Linux

Install Xvfb with your distribution's package manager. It provides a virtual display for the headed browser; playback still occurs in the official player and is neither skipped nor hidden. For example:

```sh
xvfb-run -a campusctl sync --only lectures --json
```

