"""Two independent bots (two accounts) in one process. No global state is shared.

Credentials: BRAND_USERNAME / BRAND_PASSWORD and PERSONAL_USERNAME / PERSONAL_PASSWORD.
"""

import asyncio

from instax import Bot

config = {
    "instagram": {
        "accounts": {
            "brand": {"session_file": "data/sessions/brand.json", "env_prefix": "BRAND_"},
            "personal": {"session_file": "data/sessions/personal.json", "env_prefix": "PERSONAL_"},
        }
    }
}

brand = Bot(config, profile="brand")
personal = Bot(config, profile="personal")


@brand.command("who")
async def who_brand(ctx):
    await ctx.reply("brand account bot")


@personal.command("who")
async def who_personal(ctx):
    await ctx.reply("personal account bot")


async def main():
    await asyncio.gather(brand.start(), personal.start())
    try:
        await asyncio.Event().wait()
    finally:
        await asyncio.gather(brand.stop(), personal.stop())


if __name__ == "__main__":
    asyncio.run(main())
