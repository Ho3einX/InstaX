"""Explore viewer: log in, read your Explore page, show each post with its comments.

Read-only. It never likes, follows, comments or sends messages.

Log in with a username and password. They are read from the environment, or asked
for in the terminal (the password is hidden) and never written to disk; only the
Instagram session is saved, to ``data/session.json``, so later runs skip the login.

    export INSTAX_USERNAME=your_username
    export INSTAX_PASSWORD='your password'      # or leave it out and type it when asked
    export INSTAX_TOTP_SEED=...                  # only if the account uses an authenticator app
    python examples/explore_viewer.py --posts 12 --comments 10

Options:
    --posts N       how many Explore posts to show (default 12)
    --comments N    comments to show per post (default 10, 0 = none)
    --reels         read the Explore reels tab instead of the Explore grid
    --watch MIN     refresh every MIN minutes until Ctrl+C (minimum 10)
    --offline       use the in-memory fake account, nothing reaches Instagram

Every run is also logged as JSON lines to ``logs/explore-YYYY-MM-DD.jsonl``
(one line per post, with its comments).

Note: instagrapi uses Instagram's unofficial private API. Instagram may change it
at any time or restrict accounts that use it. Keep --watch intervals long.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from instax import Bot
from instax.exceptions import InstaXError
from instax.models import CommentItem, MediaItem

console = Console()
LOG_DIR = Path("logs")


def ask_credentials() -> None:
    """Fill INSTAX_USERNAME / INSTAX_PASSWORD for this process only, if they are missing."""
    if not os.environ.get("INSTAX_USERNAME"):
        os.environ["INSTAX_USERNAME"] = console.input("[bold]Instagram username:[/] ").strip()
    if not os.environ.get("INSTAX_PASSWORD"):
        os.environ["INSTAX_PASSWORD"] = getpass.getpass("Instagram password: ")


def make_bot() -> Bot:
    bot = Bot()
    # Reading only, so keep requests slow and sequential.
    bot.client.min_delay = max(bot.client.min_delay, 2.0)
    return bot


async def collect(bot: Bot, posts: int, comments: int, reels: bool) -> list[tuple[MediaItem, list[CommentItem]]]:
    media = await bot.instagram.explore(posts, source="reels" if reels else "feed")
    result: list[tuple[MediaItem, list[CommentItem]]] = []
    for item in media:
        found: list[CommentItem] = []
        if comments and item.comment_count:
            try:
                found = await bot.instagram.media_comments(item.id, comments)
            except InstaXError as err:  # comments turned off, post removed ...
                bot.log.warning("comments for %s unavailable: %s", item.code, err)
        result.append((item, found))
    return result


def show(results: list[tuple[MediaItem, list[CommentItem]]], reels: bool) -> None:
    title = "Explore reels" if reels else "Explore"
    table = Table(title=f"{title}: {len(results)} posts", show_lines=False)
    for col in ("#", "Account", "Type", "Likes", "Comments", "Caption", "Link"):
        table.add_column(col, overflow="fold")
    for i, (m, _) in enumerate(results, 1):
        caption = (m.caption or "").replace("\n", " ")
        table.add_row(
            str(i),
            f"@{m.owner_username or m.owner_pk}",
            m.kind,
            f"{m.like_count:,}",
            f"{m.comment_count:,}",
            caption[:60] + ("…" if len(caption) > 60 else ""),
            m.url,
        )
    console.print(table)

    for i, (m, comments) in enumerate(results, 1):
        body = Text()
        body.append((m.caption or "(no caption)") + "\n\n", style="white")
        if comments:
            for c in comments:
                body.append(f"@{c.user.username}", style="bold cyan")
                body.append(f"  {c.text}")
                if c.like_count:
                    body.append(f"  ♥ {c.like_count}", style="dim")
                body.append("\n")
        else:
            body.append("No comments shown.", style="dim")
        console.print(
            Panel(body, title=f"#{i} @{m.owner_username or m.owner_pk} · {m.kind}", subtitle=m.url, expand=True)
        )


def log_results(results: list[tuple[MediaItem, list[CommentItem]]], reels: bool) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    path = LOG_DIR / f"explore-{now:%Y-%m-%d}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        for m, comments in results:
            record: dict[str, Any] = {
                "fetched_at": now.isoformat(),
                "source": "reels" if reels else "feed",
                "media": m.to_dict(),
                "url": m.url,
                "comments": [c.to_dict() for c in comments],
            }
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


async def run_once(bot: Bot, args: argparse.Namespace) -> list[tuple[MediaItem, list[CommentItem]]]:
    with console.status("Reading Explore…"):
        results = await collect(bot, args.posts, args.comments, args.reels)
    show(results, args.reels)
    path = log_results(results, args.reels)
    console.print(f"[dim]Logged {len(results)} posts to {path}[/]")
    return results


async def main(argv: list[str] | None = None, *, bot: Bot | None = None) -> int:
    p = argparse.ArgumentParser(description="Show your Instagram Explore posts and their comments.")
    p.add_argument("--posts", type=int, default=12)
    p.add_argument("--comments", type=int, default=10)
    p.add_argument("--reels", action="store_true")
    p.add_argument("--watch", type=float, default=0, metavar="MIN")
    p.add_argument("--offline", action="store_true")
    args = p.parse_args(argv)
    if args.watch and args.watch < 10:
        p.error("--watch must be at least 10 minutes")

    bot = bot or make_bot()
    if args.offline:
        seed_fake(bot)
    else:
        session = bot.client.session
        has_session = session is not None and session.exists()
        if not has_session and not (os.environ.get("INSTAX_USERNAME") and os.environ.get("INSTAX_PASSWORD")):
            ask_credentials()

    try:
        await bot.start()  # restores data/session.json or logs in
        me = await bot.instagram.account_info()
        console.print(f"[green]Logged in as @{me.username}[/]")
        while True:
            await run_once(bot, args)
            if not args.watch:
                break
            console.print(f"[dim]Next refresh in {args.watch:g} min. Ctrl+C to stop.[/]")
            await asyncio.sleep(args.watch * 60)
    except InstaXError as err:
        console.print(f"[red]Error:[/] {err}")
        return 1
    finally:
        if bot.started:
            await bot.stop()
    return 0


def seed_fake(bot: Bot) -> None:
    from instax.testing import use_fake_client

    fake = use_fake_client(bot)
    a = fake.add_explore_media("nasa", "Saturn's rings in infrared #space", like_count=48210, comment_count=3)
    fake.add_comment(a.id, "astro_amy", "Is this from Webb?")
    fake.add_comment(a.id, "lens_lee", "Unreal colours")
    fake.add_comment(a.id, "kian", "Wallpaper material")
    b = fake.add_explore_media("natgeo", "Snow leopard at dawn", like_count=91033, comment_count=1, media_type=2)
    fake.add_comment(b.id, "wildlife_w", "How long did you wait for this shot?")
    fake.add_explore_media("bakery_daily", "Sourdough, day 3", like_count=812)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        console.print("\nStopped.")
