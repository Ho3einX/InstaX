"""Commands: registry, argument parsing, invocation context and cooldowns."""

from __future__ import annotations

import inspect
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from instax.commands.filters import (
    Filter,
    as_filter,
    from_users,
    group_only,
    in_threads,
    local_only,
    owner_only,
    private_only,
    text_matches,
)
from instax.exceptions import CommandError

if TYPE_CHECKING:
    from instax.instagram import Instagram
    from instax.messaging import IncomingMessage

CommandCallback = Callable[..., Awaitable[Any]]


class Context:
    """What a command receives: who called it, from where, with which arguments."""

    def __init__(
        self,
        *,
        bot: Any,
        command_name: str,
        args: list[str],
        raw_args: str = "",
        source: str = "local",
        message: IncomingMessage | None = None,
        author: str | None = None,
        output: Callable[[str], Any] | None = None,
    ) -> None:
        self.bot = bot
        self.command_name = command_name
        self.args = args
        self.raw_args = raw_args
        self.source = source
        self.message = message
        self.author = author if author is not None else (message.username if message else None)
        self.replies: list[str] = []
        self._output = output
        self.state: dict[str, Any] = {}

    @property
    def instagram(self) -> Instagram:
        return self.bot.instagram  # type: ignore[no-any-return]

    @property
    def thread_id(self) -> str | None:
        return self.message.thread_id if self.message else None

    @property
    def text(self) -> str:
        return self.message.text if self.message else f"{self.command_name} {self.raw_args}".strip()

    @property
    def is_owner(self) -> bool:
        if self.source in ("cli", "local"):
            return True
        owners = {o.lower().lstrip("@") for o in self.bot.config.bot.owners}
        return bool(self.author) and (self.author or "").lower() in owners

    async def reply(self, text: str) -> None:
        """Answer in the same DM thread, or print locally for CLI invocations."""
        text = str(text)
        self.replies.append(text)
        if self.source == "dm" and self.message is not None:
            await self.instagram.send_message(self.message.thread_id, text)
        elif self._output is not None:
            res = self._output(text)
            if inspect.isawaitable(res):
                await res


@dataclass
class Command:
    name: str
    callback: CommandCallback
    aliases: tuple[str, ...] = ()
    description: str = ""
    usage: str = ""
    filters: list[Filter] = field(default_factory=list)
    cooldown: float = 0.0
    hidden: bool = False
    owner: str | None = None
    _last_use: dict[str, float] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not inspect.iscoroutinefunction(self.callback):
            raise TypeError(f"command {self.name!r} must be an async function")
        if not self.description:
            self.description = (inspect.getdoc(self.callback) or "").split("\n")[0]
        if not self.usage:
            self.usage = " ".join(self._usage_parts())

    def _params(self) -> list[inspect.Parameter]:
        return list(inspect.signature(self.callback).parameters.values())[1:]

    def _usage_parts(self) -> list[str]:
        parts = []
        for p in self._params():
            if p.kind == p.VAR_POSITIONAL:
                parts.append(f"[{p.name}...]")
            elif p.default is inspect.Parameter.empty:
                parts.append(f"<{p.name}>")
            else:
                parts.append(f"[{p.name}]")
        return parts

    def convert_args(self, args: list[str]) -> tuple[list[Any], dict[str, Any]]:
        """Map string arguments onto the callback's parameters using their annotations."""
        positional: list[Any] = []
        remaining = list(args)
        hints: dict[str, Any] = {}
        try:
            hints = {k: v for k, v in inspect.get_annotations(self.callback, eval_str=True).items()}
        except Exception:
            hints = {}
        for p in self._params():
            conv = hints.get(p.name, str)
            if p.kind == p.VAR_POSITIONAL:
                positional.extend(_convert(v, conv, p.name) for v in remaining)
                remaining = []
                break
            if p.kind == p.KEYWORD_ONLY:
                continue
            if remaining:
                positional.append(_convert(remaining.pop(0), conv, p.name))
            elif p.default is inspect.Parameter.empty:
                raise CommandError(f"missing argument <{p.name}>. Usage: {self.name} {self.usage}".strip())
            else:
                positional.append(p.default)
        if remaining:
            # tolerate extra words by folding them into the last str parameter
            if positional and isinstance(positional[-1], str):
                positional[-1] = " ".join([positional[-1], *remaining])
            else:
                raise CommandError(f"too many arguments. Usage: {self.name} {self.usage}".strip())
        return positional, {}

    def check_cooldown(self, key: str) -> float:
        if self.cooldown <= 0:
            return 0.0
        now = time.monotonic()
        last = self._last_use.get(key)
        if last is not None and now - last < self.cooldown:
            return self.cooldown - (now - last)
        self._last_use[key] = now
        return 0.0


def _convert(value: str, conv: Any, name: str) -> Any:
    if conv in (str, inspect.Parameter.empty, Any) or conv is None:
        return value
    if conv is bool:
        return value.lower() in ("1", "true", "yes", "on", "y")
    try:
        return conv(value)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"argument <{name}> must be {getattr(conv, '__name__', conv)}: {value!r}") from exc


class CommandRegistry:
    def __init__(self, *, case_insensitive: bool = True) -> None:
        self.case_insensitive = case_insensitive
        self._commands: dict[str, Command] = {}
        self._aliases: dict[str, str] = {}

    def _key(self, name: str) -> str:
        return name.lower() if self.case_insensitive else name

    def add(self, command: Command) -> Command:
        key = self._key(command.name)
        if key in self._commands or key in self._aliases:
            raise CommandError(f"command {command.name!r} is already registered")
        self._commands[key] = command
        for alias in command.aliases:
            self._aliases[self._key(alias)] = key
        return command

    def remove(self, name: str) -> Command | None:
        cmd = self._commands.pop(self._key(name), None)
        if cmd:
            for alias in cmd.aliases:
                self._aliases.pop(self._key(alias), None)
        return cmd

    def remove_owner(self, owner: str) -> int:
        names = [c.name for c in self._commands.values() if c.owner == owner]
        for n in names:
            self.remove(n)
        return len(names)

    def get(self, name: str) -> Command | None:
        key = self._key(name)
        key = self._aliases.get(key, key)
        return self._commands.get(key)

    def all(self, include_hidden: bool = False) -> list[Command]:
        return sorted((c for c in self._commands.values() if include_hidden or not c.hidden), key=lambda c: c.name)

    def __contains__(self, name: str) -> bool:
        return self.get(name) is not None

    def __len__(self) -> int:
        return len(self._commands)

    @staticmethod
    def parse(text: str, prefix: str = "") -> tuple[str, list[str], str] | None:
        """Split ``"!cmd a 'b c'"`` into ``("cmd", ["a", "b c"], "a 'b c'")``."""
        text = (text or "").strip()
        if prefix:
            if not text.startswith(prefix):
                return None
            text = text[len(prefix):]
        if not text:
            return None
        name, _, rest = text.partition(" ")
        try:
            args = shlex.split(rest)
        except ValueError:
            args = rest.split()
        return name, args, rest.strip()


__all__ = [
    "Command",
    "CommandRegistry",
    "Context",
    "Filter",
    "as_filter",
    "from_users",
    "group_only",
    "in_threads",
    "local_only",
    "owner_only",
    "private_only",
    "text_matches",
]
