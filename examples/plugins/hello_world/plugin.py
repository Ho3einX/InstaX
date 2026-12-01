"""Example plugin. Install with: instax plugin install examples/plugins/hello_world"""

from __future__ import annotations

from pydantic import BaseModel, Field

from instax.plugins import Plugin, command, listen, task


class Config(BaseModel):
    greeting: str = "Hello"
    count_messages: bool = Field(True, description="Count incoming DMs")


class HelloWorld(Plugin):
    name = "hello_world"
    version = "1.0.0"
    description = "Example plugin"
    Config = Config

    async def on_load(self) -> None:
        self.log.info("hello_world loaded")

    async def on_ready(self) -> None:
        profile = await self.instagram.account_info()
        self.log.info("hello_world ready for @%s", profile.username)

    @command("hello", description="Greets you and shows how many DMs were seen")
    async def hello(self, ctx, name: str = "") -> None:
        seen = await self.storage.get("messages", 0)
        await ctx.reply(f"{self.config.greeting} {name or ctx.author or 'there'}! DMs seen: {seen}")

    @listen("message")
    async def count(self, message) -> None:
        if self.config.count_messages:
            await self.storage.set("messages", await self.storage.get("messages", 0) + 1)

    @task("hello_world.report")
    async def report(self) -> int:
        return await self.storage.get("messages", 0)
