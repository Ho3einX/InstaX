# Installation

> InstaX is built on instagrapi, which uses unofficial, potentially unstable interfaces to
> Instagram. Using it may lead to account restrictions. Read the warnings in the
> [README](../README.md#important-read-this-first) first.

## Requirements

* Python 3.10, 3.11 or 3.12 (developed and tested on 3.12)
* instagrapi 3.2 or newer within 3.x (tested with 3.2.24)
* Linux, macOS or Windows. Signal-based `instax stop` and the PID checks are POSIX-oriented.

## From source

```bash
git clone https://github.com/Ho3einX/InstaX.git
cd InstaX
python -m venv .venv && . .venv/bin/activate
pip install .            # or: pip install -e ".[dev]" for development
instax --help
```

## Optional extras

| Extra | Installs | Enables |
| --- | --- | --- |
| `keyring` | keyring | Passwords in the OS keyring instead of env vars |
| `jalali` | jdatetime | Persian (Jalali) calendar triggers and dates |
| `postgres` | asyncpg | PostgreSQL job store for the scheduler |
| `media` | Pillow | Full image checks (instagrapi already depends on Pillow) |
| `desktop` | plyer | Desktop notifications |
| `all` | all of the above | |
| `dev` | pytest, pytest-asyncio, ruff, mypy, build | Development |

```bash
pip install "instax[keyring,jalali]"
```

## Video and reel uploads

instagrapi needs a thumbnail for videos and reels. Either pass `thumbnail="cover.jpg"` to
`publish_video` / `publish_reel`, or install instagrapi's video dependencies so it can
generate one:

```bash
pip install "instagrapi[video]"
pip install --no-deps "moviepy==2.2.1"   # as recommended by instagrapi 3.2.24
```

InstaX's own validation reads MP4/MOV duration and dimensions with a built-in parser and
does not need ffmpeg.

## Credentials

Credentials are never stored in `instax.yaml`. Use environment variables:

```bash
export INSTAX_USERNAME=your_username
export INSTAX_PASSWORD='your password'
export INSTAX_TOTP_SEED=BASE32SEED     # only if the account uses an authenticator app
```

Or keep the password in the OS keyring (requires the `keyring` extra):

```bash
instax auth store your_username          # prompts for the password (hidden); --totp also stores a 2FA seed
instax auth forget your_username         # removes it again
```

or from Python: `from instax.client import store_in_keyring; store_in_keyring("your_username", "pw")`.

and set only `INSTAX_USERNAME`. After the first login the session is saved to
`instagram.session_file` with mode 0600 and reused, so the password is used again only if
the session expires.

## Verify

```bash
instax doctor
```

`doctor` checks the Python version, dependencies, configuration, credentials (without
printing them), session file permissions, database integrity, timezone and plugin
approvals. It cannot verify that Instagram will accept a login.
