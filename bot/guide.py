"""/도움말: one private card with what a member can do here."""

from __future__ import annotations

import discord
from discord import app_commands

from . import ui


def guide_card() -> ui.Card:
    return ui.card(
        "👋 이런 걸 할 수 있어요",
        "명령은 채팅창에 `/`를 치면 목록으로 나와요.",
        "**🎮 같이 놀기**\n"
        "`/구인` 게임할 사람 모으기\n"
        "`/일정 만들기` 모임 잡기, `/일정 투표` 되는 날 찾기\n"
        "`/팀나누기` 통화방 사람을 무작위로 나누기\n\n"
        "**🔊 통화방**\n"
        "`/읽어줘` 채팅을 소리로 읽기, `/목소리` 내 목소리 고르기\n"
        "**통화방 만들기**에 들어가면 내 방이 생기고, 방 채팅의 버튼으로 바꿀 수 있어요.\n\n"
        "**🛒 스팀**\n"
        "`/스팀` 가격과 같이 하기 확인, `/찜` 할인하면 알려 주기\n\n"
        "**📊 내 기록**\n"
        "`/내활동` 연속 기록과 통화 시간, `/활동순위` 서버 순위",
        footer="이 카드는 나만 보여요.",
    )


def previews() -> dict[str, ui.Card]:
    return {"도움말": guide_card()}


def build_guide_command() -> app_commands.Command:
    @app_commands.command(name="도움말", description="봇으로 할 수 있는 것 보기")
    @app_commands.guild_only()
    async def command(interaction: discord.Interaction) -> None:
        await interaction.response.send_message(view=guide_card(), ephemeral=True)

    return command
