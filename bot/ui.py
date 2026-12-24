"""The look shared by every message the bot posts.

A card is one container: a coloured edge, a title, body blocks split by thin lines, a row
or two of buttons and a small grey footer. Build cards with card(); do not hand-roll
embeds. Buttons that must work after a restart need a custom_id, and the class holding
them must be registered with bot.add_view().
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import ui

log = logging.getLogger("voicebot.ui")

# One meaning per colour, across all features.
BRAND = 0x5865F2  # neutral information
GOOD = 0x57F287  # open, joined, available
WARN = 0xFEE75C  # needs attention, almost full
BAD = 0xED4245  # closed, cancelled, removed
QUIET = 0x80848E  # finished, inactive

NO_MENTIONS = discord.AllowedMentions.none()
TEXT_LIMIT = 4000  # Discord's limit for all text in one message with components


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def plain(text: str, limit: int = 100) -> str:
    """Member-written text on one line, with markdown and mentions disarmed."""
    flat = " ".join(discord.utils.escape_mentions(text).split())
    return discord.utils.escape_markdown(clip(flat, limit))


def facts(*pairs: tuple[str, str]) -> str:
    """Short label and value pairs, one per line: '**정원** 4명'."""
    return "\n".join(f"**{label}**  {value}" for label, value in pairs)


def bar(done: float, total: float, width: int = 10) -> str:
    """A text gauge such as ▰▰▰▱▱▱▱▱▱▱."""
    filled = 0 if total <= 0 else max(0, min(width, round(width * done / total)))
    return "▰" * filled + "▱" * (width - filled)


class Card(ui.LayoutView):
    """A message made of one container. Subclass it when the buttons need callbacks."""

    def __init__(self, *, timeout: float | None = None) -> None:
        super().__init__(timeout=timeout)

    def fill(
        self,
        title: str,
        *blocks: str | ui.Item[Any],
        color: int = BRAND,
        thumbnail: str | None = None,
        image: str | None = None,
        rows: tuple[ui.ActionRow, ...] = (),
        footer: str | None = None,
    ) -> "Card":
        """(Re)build the card. The first block sits right under the title."""
        self.clear_items()
        box: ui.Container = ui.Container(accent_colour=color)
        first, rest = (blocks[0], blocks[1:]) if blocks and isinstance(blocks[0], str) else ("", blocks)
        head = f"### {title}" + (f"\n{first}" if first else "")
        if thumbnail:
            box.add_item(ui.Section(head, accessory=ui.Thumbnail(thumbnail)))
        else:
            box.add_item(ui.TextDisplay(head))
        if image:
            box.add_item(ui.MediaGallery(discord.MediaGalleryItem(image)))
        for block in rest:
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(block) if isinstance(block, str) else block)
        if rows:
            box.add_item(ui.Separator())
            for row in rows:
                box.add_item(row)
        if footer:
            box.add_item(ui.TextDisplay(f"-# {footer}"))
        self.add_item(box)
        return self

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: ui.Item[Any]
    ) -> None:
        await report(interaction, error)


def card(title: str, *blocks: str | ui.Item[Any], **options: Any) -> Card:
    """A card without callbacks of its own."""
    return Card().fill(title, *blocks, **options)


class Refusal(Exception):
    """A reason to show the member instead of carrying out what they pressed."""


async def reply(interaction: discord.Interaction, text: str) -> None:
    """Answer only the person who pressed, whether or not the press was deferred."""
    send = (
        interaction.followup.send
        if interaction.response.is_done()
        else interaction.response.send_message
    )
    await send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


async def report(interaction: discord.Interaction, error: Exception) -> None:
    """Turn an exception from a button, form or command into a private answer."""
    error = getattr(error, "original", error)
    if isinstance(error, Refusal):
        text = str(error)
    else:
        log.error("interaction failed", exc_info=error)
        text = "문제가 생겨서 처리하지 못했어요. 잠시 뒤 다시 해주세요."
    try:
        await reply(interaction, text)
    except discord.HTTPException as exc:
        log.warning("could not reply: %s", exc)


class Form(ui.Modal):
    """A modal whose errors reach the member through report()."""

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report(interaction, error)
