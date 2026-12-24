"""Steam game cards, a wishlist with sale alerts, and Epic's free games.

A sale is announced once per person and wish: the wish remembers the deepest discount its
owner knows about. Everything is written down before it is posted, so a restart in between
loses one alert rather than repeating it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Iterable

import discord
from discord import app_commands
from discord.utils import format_dt

from . import ui
from .config import KST
from .steamapi import Extras, Game, Giveaway, Hit, Overview, Price, SteamApi, store_url

if TYPE_CHECKING:
    from .main import VoiceBot

log = logging.getLogger("voicebot.steam")

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_cards (
    message_id INTEGER PRIMARY KEY,
    appid INTEGER NOT NULL,
    title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steam_wishes (
    user_id INTEGER NOT NULL,
    appid INTEGER NOT NULL,
    title TEXT NOT NULL,
    told INTEGER NOT NULL DEFAULT 0,
    on_sale_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, appid)
);
CREATE TABLE IF NOT EXISTS steam_free (
    offer_id TEXT NOT NULL,
    starts_at REAL NOT NULL,
    ends_at REAL NOT NULL,
    details TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER,
    PRIMARY KEY (offer_id, starts_at)
);
"""

CHANNEL_KEY = "steam_alert_channel_id"
NEXT_SALES_KEY = "steam_next_sales_check"
NEXT_FREE_KEY = "steam_next_free_check"

SALES_INTERVAL = 2 * 3600
FREE_INTERVAL = 30 * 60
RETRY_INTERVAL = 15 * 60
FIRST_ALERT_HOUR_KST = 9  # Steam starts sales around 3 a.m. in Korea; let people sleep
MIN_PERCENT = 20
SALE_CARDS_PER_CHECK = 5  # a seasonal sale starts for nearly every game at once
SALE_FORGOTTEN_AFTER = 7 * 86400  # a gap this long without a discount makes it a new sale
MAX_WISHES = 25  # what fits in one select menu
SUGGEST_WAIT_SECONDS = 0.25
SUGGEST_TIMEOUT_SECONDS = 2.2

NEEDED_PERMISSIONS = (("view_channel", "채널 보기"), ("send_messages", "메시지 보내기"))
KOREAN = {"voice": "음성까지 지원해요", "text": "자막을 지원해요", "none": "지원하지 않아요"}


@dataclass(frozen=True)
class Found:
    title: str
    image: str | None
    url: str


def moment(ts: float, style: Any = "f") -> str:
    return format_dt(datetime.fromtimestamp(ts, KST), style)


def won(amount: int) -> str:
    return f"{amount:,}원"


def price_text(price: Price) -> str:
    if price.percent and price.final < price.initial:
        return f"**{won(price.final)}**  ~~{won(price.initial)}~~  {price.percent}% 할인"
    return f"**{won(price.final)}**"


def game_price(game: Game) -> str:
    if game.price is not None:
        return price_text(game.price)
    if game.is_free:
        return "**무료**"
    if game.release is not None:
        return f"**아직 안 나왔어요** · 출시 {ui.plain(game.release)}"
    return "가격 정보가 없어요"


def squeezed(name: str) -> str:
    return "".join(c for c in name.casefold() if c.isalnum())


def best_hit(hits: list[Hit], name: str) -> Hit | None:
    """The game that is really called this. Steam's search also returns games that only
    resemble the words, and it does not know nicknames."""
    wanted = squeezed(name)
    for hit in hits:
        if wanted and squeezed(hit.title) == wanted:
            return hit
    if len(wanted) < 3:
        return None
    return next((hit for hit in hits if squeezed(hit.title).startswith(wanted)), None)


# cards --------------------------------------------------------------------


def link_button(label: str, emoji: str, url: str) -> discord.ui.Button:
    return discord.ui.Button(label=label, emoji=emoji, url=url)


def game_buttons(steam: Steam | None, url: str) -> discord.ui.ActionRow:
    """Which game is meant comes from the message, so one registered copy serves all cards."""

    async def wish(interaction: discord.Interaction) -> None:
        if steam is not None:
            await steam.press_wish(interaction)

    async def party(interaction: discord.Interaction) -> None:
        if steam is not None:
            await steam.press_party(interaction)

    return discord.ui.ActionRow(
        link_button("스토어", "🛒", url),
        ui.Press("찜하기", "steam:wish", wish, emoji="💛"),
        ui.Press("구인", "steam:party", party, emoji="🙌"),
    )


def game_card(
    steam: Steam | None, shown: Overview, now: float, wishers: Iterable[int] | None = None
) -> ui.Card:
    """With `wishers` it is a sale alert that names them."""
    game, extras = shown.game, shown.extras
    price = game_price(game)
    if game.price is not None and game.price.percent and (extras.sale_ends or 0) > now:
        price += f"\n{moment(extras.sale_ends or 0)}까지 ({moment(extras.sale_ends or 0, 'R')})"
    pairs = []
    if game.modes:
        pairs.append(("같이 하기", " · ".join(game.modes)))
    if game.korean:
        pairs.append(("한국어", KOREAN[game.korean]))
    if extras.review:
        count = f" · 추천 {extras.review_percent}% (평가 {extras.review_count:,}개)"
        pairs.append(("평가", ui.plain(extras.review) + (count if extras.review_count else "")))
    if shown.players is not None:
        pairs.append(("지금", f"{shown.players:,}명이 하고 있어요"))
    blocks = [price]
    if wishers is not None:
        blocks.append(f"💛 {' '.join(f'<@{uid}>' for uid in wishers)} 님이 찜한 게임이에요.")
    if pairs:
        blocks.append(ui.facts(*pairs))
    if game.description:
        blocks.append(ui.plain(game.description, 300))
    title = ui.plain(game.title, 100)
    return ui.Card().fill(
        f"🎮 {title}" if wishers is None else f"🔥 할인 시작! {title}",
        *blocks,
        color=ui.BRAND if wishers is None else ui.GOOD,
        image=game.image,
        rows=(game_buttons(steam, game.url),),
    )


def free_card(gift: Giveaway, upcoming: Iterable[Giveaway] = (), *, over: bool = False) -> ui.Card:
    was = f"  ~~{won(gift.original)}~~" if gift.original else ""
    if over:
        first = f"무료 기간이 끝났어요.\n{moment(gift.ends_at)}까지였어요."
    else:
        first = f"**지금 무료**{was}\n{moment(gift.ends_at)}까지 ({moment(gift.ends_at, 'R')})"
    blocks = [first]
    if gift.description and gift.description != gift.title:
        blocks.append(ui.plain(gift.description, 300))
    if not over:
        blocks.append("에픽게임즈에서 받아 두면 기간이 끝나도 계속 내 게임이에요.")
    later = [
        ("비밀 게임" if g.title.startswith("Mystery Game") else ui.plain(g.title, 60))
        + f" {moment(g.starts_at)}"
        for g in upcoming
    ][:2]
    return ui.Card().fill(
        f"🎁 {ui.plain(gift.title, 100)}",
        *blocks,
        color=ui.QUIET if over else ui.GOOD,
        image=gift.image,
        rows=() if over else (discord.ui.ActionRow(link_button("받으러 가기", "🎁", gift.url)),),
        footer=f"다음 무료: {' / '.join(later)}" if later and not over else None,
    )


class UnwishSelect(discord.ui.Select):
    def __init__(self, steam: Steam | None, options: list[discord.SelectOption]) -> None:
        super().__init__(
            custom_id="steam:unwish",
            placeholder="찜에서 뺄 게임을 골라 주세요",
            max_values=max(1, len(options)),
            options=options,
        )
        self.steam = steam

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.steam is not None:
            await self.steam.press_unwish(interaction, self.values)


def wish_card(
    steam: Steam | None, wishes: list[tuple[int, str]], prices: dict[int, Price] | None
) -> ui.Card:
    if not wishes:
        return ui.card(
            "💛 내 찜 목록",
            "아직 찜한 게임이 없어요.\n`/스팀`으로 게임을 찾아 **찜하기**를 누르면 할인할 때 알려드려요.",
        )
    known = prices or {}
    wishes = sorted(wishes, key=lambda w: (-known[w[0]].percent if w[0] in known else 0, w[1]))
    lines, options = [], []
    for appid, title in wishes:
        # Brackets would end the link text early.
        name = ui.plain(title.replace("[", "(").replace("]", ")"), 30)
        price = known.get(appid)
        lines.append(f"[{name}]({store_url(appid)})\n{price_text(price) if price else '가격 정보 없음'}")
        options.append(
            discord.SelectOption(
                label=ui.clip(title, 100),
                value=str(appid),
                description=won(price.final) if price else None,
            )
        )
    return ui.Card().fill(
        "💛 내 찜 목록",
        f"{len(wishes)}개를 찜했어요. {MIN_PERCENT}% 이상 할인하면 알려드려요."
        + ("" if prices is not None else "\n지금은 스팀에서 가격을 못 가져왔어요."),
        "\n".join(lines),
        rows=(discord.ui.ActionRow(UnwishSelect(steam, options)),),
    )


# feature ------------------------------------------------------------------


class Steam:
    def __init__(
        self, bot: VoiceBot, api: SteamApi | None = None, clock: Callable[[], float] = time.time
    ) -> None:
        self.bot = bot
        self.store = bot.store
        self.api = api or SteamApi()
        self._clock = clock
        self._job: asyncio.Task[None] | None = None
        self._typing: dict[int, str] = {}
        self.store.conn.executescript(SCHEMA)

    async def close(self) -> None:
        if self._job is not None:
            self._job.cancel()
        await self.api.close()

    async def find(self, name: str) -> Found | None:
        """For other modules: the picture and link of a game, None when unsure."""
        hit = best_hit(await self.api.search(name) or [], name)
        if hit is None:
            return None
        game = await self.api.game(hit.appid)
        image = game.image if game is not None else None
        return Found(hit.title, image or hit.image, store_url(hit.appid))

    # game cards ---------------------------------------------------------

    async def suggest(self, user_id: int, term: str) -> list[app_commands.Choice[str]]:
        """Discord drops answers after 3 s. Only the last of quick keystrokes is looked up."""
        self._typing[user_id] = term
        await asyncio.sleep(SUGGEST_WAIT_SECONDS)
        if self._typing.get(user_id) != term:
            return []
        try:
            async with asyncio.timeout(SUGGEST_TIMEOUT_SECONDS):
                hits = await self.api.search(term)
        except TimeoutError:
            return []
        return [
            app_commands.Choice(
                name=ui.clip(h.title, 80) + (f" · {won(h.price.final)}" if h.price else ""),
                value=f"app:{h.appid}",
            )
            for h in (hits or [])[:25]
        ]

    async def look_up(self, text: str) -> Overview:
        """`text` is a picked suggestion or whatever the member typed."""
        picked = re.fullmatch(r"app:([0-9]{1,10})", text.strip())
        if picked:
            appid = int(picked[1])
        else:
            hits = await self.api.search(text)
            if hits is None:
                raise ui.Refusal("지금은 스팀이 대답하지 않아요. 잠시 뒤 다시 찾아 주세요.")
            if not hits:
                raise ui.Refusal("그런 게임을 못 찾았어요. 영어 이름으로도 찾아보세요.")
            appid = (best_hit(hits, text) or hits[0]).appid
        shown = await self.api.overview(appid)
        if shown is None:
            raise ui.Refusal("이 게임 정보를 가져오지 못했어요. 잠시 뒤 다시 찾아 주세요.")
        return shown

    async def show_game(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.defer()
        try:
            shown = await self.look_up(text)
        except ui.Refusal:
            # The first answer after a public defer is public; without it the refusal is private.
            await interaction.delete_original_response()
            raise
        view = game_card(self, shown, self._clock())
        message = await self._answer(interaction, view)
        self._remember(message.id, shown.game)

    @staticmethod
    async def _answer(
        interaction: discord.Interaction, view: ui.Card, ephemeral: bool = False
    ) -> discord.WebhookMessage:
        try:
            return await interaction.followup.send(
                view=view, ephemeral=ephemeral, wait=True, allowed_mentions=ui.NO_MENTIONS
            )
        finally:
            view.stop()  # see ui.post

    def _remember(self, message_id: int, game: Game) -> None:
        self.store.conn.execute(
            "INSERT OR REPLACE INTO steam_cards VALUES (?, ?, ?)",
            (message_id, game.appid, game.title),
        )

    def _game_of(self, interaction: discord.Interaction) -> tuple[int, str]:
        message = interaction.message
        row = self.store.conn.execute(
            "SELECT appid, title FROM steam_cards WHERE message_id = ?",
            (message.id if message else 0,),
        ).fetchone()
        if row is None:
            raise ui.Refusal("이 카드는 더 쓸 수 없어요. `/스팀`으로 다시 찾아 주세요.")
        return row

    async def press_wish(self, interaction: discord.Interaction) -> None:
        appid, title = self._game_of(interaction)
        await interaction.response.defer(ephemeral=True)
        user_id, price = interaction.user.id, None
        if appid not in dict(self.wishes(user_id)):  # taking a wish back needs no price
            price = (await self.api.prices([appid], fresh=True) or {}).get(appid)
        await ui.reply(interaction, self.toggle_wish(user_id, appid, title, price))

    async def press_party(self, interaction: discord.Interaction) -> None:
        _, title = self._game_of(interaction)
        party = getattr(self.bot, "party", None)
        if party is None:
            raise ui.Refusal("구인 기능은 아직 준비 중이에요.")
        await party.open_form(interaction, game=title)

    # wishes -------------------------------------------------------------

    def toggle_wish(self, user_id: int, appid: int, title: str, price: Price | None) -> str:
        """No await in here, so two presses cannot mix. A current discount needs no alert, but
        the card may be older than it, so the answer has to name it."""
        db, name = self.store.conn, ui.plain(title)
        removed = db.execute(
            "DELETE FROM steam_wishes WHERE user_id = ? AND appid = ?", (user_id, appid)
        )
        if removed.rowcount:
            return f"{name} 찜을 풀었어요."
        if len(self.wishes(user_id)) >= MAX_WISHES:
            return f"찜은 {MAX_WISHES}개까지 할 수 있어요. `/찜`에서 몇 개 빼 주세요."
        percent = price.percent if price is not None else 0
        db.execute(
            "INSERT INTO steam_wishes VALUES (?, ?, ?, ?, ?)",
            (user_id, appid, title, percent, self._clock() if percent else 0),
        )
        if price is not None and percent:
            return (
                f"{name} 찜했어요. 지금 할인 중이에요: {price_text(price)}\n"
                "더 크게 할인하거나 다음 할인이 시작되면 알려드려요. 목록은 `/찜`에서 봐요."
            )
        return f"{name} 찜했어요. {MIN_PERCENT}% 이상 할인하면 알려드려요. 목록은 `/찜`에서 봐요."

    def wishes(self, user_id: int) -> list[tuple[int, str]]:
        return self.store.conn.execute(
            "SELECT appid, title FROM steam_wishes WHERE user_id = ? ORDER BY title", (user_id,)
        ).fetchall()

    async def _wish_card(self, user_id: int) -> ui.Card:
        wished = self.wishes(user_id)
        prices = await self.api.prices([appid for appid, _ in wished]) if wished else {}
        # Read again: a button may have been pressed while Steam was answering.
        return wish_card(self, self.wishes(user_id), prices)

    async def show_wishes(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._answer(interaction, await self._wish_card(interaction.user.id), ephemeral=True)

    async def press_unwish(self, interaction: discord.Interaction, values: list[str]) -> None:
        await interaction.response.defer()
        self.store.conn.executemany(
            "DELETE FROM steam_wishes WHERE user_id = ? AND appid = ?",
            [(interaction.user.id, int(value)) for value in values],
        )
        view = await self._wish_card(interaction.user.id)
        try:
            await interaction.edit_original_response(view=view, allowed_mentions=ui.NO_MENTIONS)
        finally:
            view.stop()

    # alerts -------------------------------------------------------------

    def _channel(self, guild: discord.Guild) -> Any:
        return guild.get_channel(int(self.store.get_setting(CHANNEL_KEY) or 0))

    def set_channel(self, channel: discord.TextChannel) -> None:
        self.store.set_setting(CHANNEL_KEY, str(channel.id))
        self.store.set_setting(NEXT_SALES_KEY, "0")
        self.store.set_setting(NEXT_FREE_KEY, "0")

    def on_channel_delete(self, channel_id: int) -> None:
        if self.store.get_setting(CHANNEL_KEY) == str(channel_id):
            self.store.set_setting(CHANNEL_KEY, "")

    async def tick(self, guild: discord.Guild) -> None:
        """The work waits for other servers, so it runs beside the caller's tick."""
        if guild.unavailable or (self._job is not None and not self._job.done()):
            return
        self._job = asyncio.create_task(self._work(guild))

    async def _work(self, guild: discord.Guild) -> None:
        try:
            await self.close_ended(guild)
            if self._channel(guild) is None:
                return
            now = self._clock()
            if now >= float(self.store.get_setting(NEXT_FREE_KEY) or 0):
                self._plan(NEXT_FREE_KEY, FREE_INTERVAL, await self.check_free(guild))
            awake = datetime.fromtimestamp(now, KST).hour >= FIRST_ALERT_HOUR_KST
            if awake and now >= float(self.store.get_setting(NEXT_SALES_KEY) or 0):
                self._plan(NEXT_SALES_KEY, SALES_INTERVAL, await self.check_sales(guild))
        except Exception:
            log.exception("steam check failed")

    def _plan(self, key: str, interval: float, worked: bool) -> None:
        self.store.set_setting(key, str(self._clock() + (interval if worked else RETRY_INTERVAL)))

    async def check_sales(self, guild: discord.Guild) -> bool:
        """False when something failed and should be tried again soon."""
        db = self.store.conn
        if guild.chunked and not guild.unavailable:  # otherwise members may merely be unknown
            for (uid,) in db.execute("SELECT DISTINCT user_id FROM steam_wishes").fetchall():
                if guild.get_member(uid) is None:
                    db.execute("DELETE FROM steam_wishes WHERE user_id = ?", (uid,))
        appids = [row[0] for row in db.execute("SELECT DISTINCT appid FROM steam_wishes")]
        prices = await self.api.prices(appids, fresh=True)
        if prices is None:
            return False
        waiting = [
            (price.percent, appid)
            for appid, price in prices.items()
            if price.percent >= MIN_PERCENT and self._untold(appid, price.percent)
        ]
        now = self._clock()
        db.executemany(
            "UPDATE steam_wishes SET on_sale_at = ? WHERE appid = ? AND told > 0 AND on_sale_at > ?",
            [(now, a, now - SALE_FORGOTTEN_AFTER) for a, p in prices.items() if p.percent],
        )
        worked = True
        for percent, appid in sorted(waiting, reverse=True)[:SALE_CARDS_PER_CHECK]:
            try:
                worked &= await self._announce_sale(guild, appid, prices[appid])
            except Exception:
                log.exception("could not announce the sale of %s", appid)
                worked = False
        return worked

    def _untold(self, appid: int, percent: int) -> list[tuple[int, int, float]]:
        """(user, told, on_sale_at) of everyone who does not know this discount yet."""
        return self.store.conn.execute(
            "SELECT user_id, told, on_sale_at FROM steam_wishes"
            " WHERE appid = ? AND (told < ? OR on_sale_at <= ?) ORDER BY user_id",
            (appid, percent, self._clock() - SALE_FORGOTTEN_AFTER),
        ).fetchall()

    async def _announce_sale(self, guild: discord.Guild, appid: int, price: Price) -> bool:
        shown = await self.api.overview(appid)
        channel = self._channel(guild)
        if shown is None or channel is None:
            return False
        # The cached details may date from before the sale.
        shown = replace(shown, game=replace(shown.game, price=price))
        before = self._untold(appid, price.percent)
        if not before:
            return True
        db, users, now = self.store.conn, [row[0] for row in before], self._clock()
        db.executemany(
            "UPDATE steam_wishes SET told = ?, on_sale_at = ? WHERE user_id = ? AND appid = ?",
            [(price.percent, now, uid, appid) for uid in users],
        )
        try:
            message = await ui.post(
                channel,
                game_card(self, shown, self._clock(), users),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[discord.Object(uid) for uid in users]
                ),
            )
        except Exception:
            db.executemany(  # not the wishes that were made anew meanwhile
                "UPDATE steam_wishes SET told = ?, on_sale_at = ?"
                " WHERE user_id = ? AND appid = ? AND told = ? AND on_sale_at = ?",
                [(told, seen, uid, appid, price.percent, now) for uid, told, seen in before],
            )
            raise
        self._remember(message.id, shown.game)
        return True

    async def check_free(self, guild: discord.Guild) -> bool:
        gifts = await self.api.giveaways()
        if gifts is None:
            return False
        now, worked = self._clock(), True
        upcoming = [g for g in gifts if g.starts_at > now]
        for gift in gifts:
            if gift.starts_at <= now < gift.ends_at:
                try:
                    await self._announce_free(guild, gift, upcoming)
                except Exception:
                    log.exception("could not announce the free game %s", gift.offer_id)
                    worked = False
        return worked

    async def _announce_free(
        self, guild: discord.Guild, gift: Giveaway, upcoming: list[Giveaway]
    ) -> None:
        db, channel = self.store.conn, self._channel(guild)
        if channel is None:
            return
        key = (gift.offer_id, gift.starts_at)
        # Compared by period, not by exact start, in case Epic corrects the times.
        known = db.execute(
            "SELECT 1 FROM steam_free WHERE offer_id = ? AND starts_at < ? AND ends_at > ?",
            (gift.offer_id, gift.ends_at, gift.starts_at),
        ).fetchone()
        if known:
            return
        db.execute(
            "INSERT INTO steam_free VALUES (?, ?, ?, ?, ?, NULL)",
            (*key, gift.ends_at, json.dumps(asdict(gift)), channel.id),
        )
        try:
            message = await ui.post(channel, free_card(gift, upcoming))
        except Exception:
            db.execute("DELETE FROM steam_free WHERE offer_id = ? AND starts_at = ?", key)
            raise
        db.execute(
            "UPDATE steam_free SET message_id = ? WHERE offer_id = ? AND starts_at = ?",
            (message.id, *key),
        )

    async def close_ended(self, guild: discord.Guild) -> None:
        """Turn the cards of free games that are over grey."""
        rows = self.store.conn.execute(
            "SELECT details, channel_id, message_id FROM steam_free"
            " WHERE ends_at <= ? AND message_id IS NOT NULL",
            (self._clock(),),
        ).fetchall()
        for details, channel_id, message_id in rows:
            channel: Any = guild.get_channel(channel_id)
            try:
                if channel is not None:
                    gift = Giveaway(**json.loads(details))
                    await ui.redraw(
                        channel.get_partial_message(message_id), free_card(gift, over=True)
                    )
            except discord.Forbidden:
                pass  # no access any more; leave the card as it is
            except Exception:
                log.warning("could not close the free game card %s", message_id, exc_info=True)
                continue
            self.store.conn.execute(
                "UPDATE steam_free SET message_id = NULL WHERE message_id = ?", (message_id,)
            )

    # wiring -------------------------------------------------------------

    def views(self) -> list[discord.ui.LayoutView]:
        rows = (
            game_buttons(self, store_url(0)),
            discord.ui.ActionRow(UnwishSelect(self, [])),
        )
        return [ui.Card().fill("스팀", rows=rows)]

    def commands(self) -> list[app_commands.Command | app_commands.Group]:
        return [build_game_command(self), build_wish_command(self), build_settings_group(self)]


def build_game_command(steam: Steam) -> app_commands.Command:
    async def suggest(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await steam.suggest(interaction.user.id, current)

    @app_commands.command(name="스팀", description="스팀 게임의 가격, 같이 하기, 한국어, 평가 보기")
    @app_commands.guild_only()
    @app_commands.rename(name="이름")
    @app_commands.describe(name="게임 이름을 적으면 목록이 나와요")
    @app_commands.autocomplete(name=suggest)
    async def command(
        interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]
    ) -> None:
        try:
            await steam.show_game(interaction, name)
        except Exception as error:
            await ui.report(interaction, error)

    return command


def build_wish_command(steam: Steam) -> app_commands.Command:
    @app_commands.command(name="찜", description="내가 찜한 게임과 지금 가격 보기")
    @app_commands.guild_only()
    async def command(interaction: discord.Interaction) -> None:
        try:
            await steam.show_wishes(interaction)
        except Exception as error:
            await ui.report(interaction, error)

    return command


def build_settings_group(steam: Steam) -> app_commands.Group:
    group = app_commands.Group(
        name="스팀설정",
        description="찜한 게임 할인과 무료 게임 알림",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @group.command(name="알림채널", description="할인과 무료 게임을 알릴 채널 고르기")
    @app_commands.rename(channel="채널")
    async def channel_command(
        interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        access = channel.permissions_for(interaction.guild.me)
        missing = [label for name, label in NEEDED_PERMISSIONS if not getattr(access, name)]
        if missing:
            await ui.reply(interaction, f"그 채널에서 봇 권한이 부족해요: {', '.join(missing)}")
            return
        steam.set_channel(channel)
        await ui.reply(
            interaction,
            f"이제 {channel.mention}에 찜한 게임 할인과 에픽 무료 게임을 알려요.\n"
            "지금 무료인 게임은 곧 올라가요.",
        )

    return group


# previews -----------------------------------------------------------------


def previews() -> dict[str, ui.Card]:
    now = time.time()
    day = 86400
    art = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{}/header.jpg"
    valheim = Overview(
        Game(
            appid=892970,
            title="Valheim",
            image=art.format(892970),
            description="북유럽 신화에서 영감을 얻은 세계를 탐험하는 생존 게임이에요. 친구들과 배를 만들고 "
            "집을 짓고 거대한 보스에 맞서 보세요.",
            price=Price(32000, 25600, 20),
            modes=("온라인 협동", "혼자서도 가능"),
            korean="text",
        ),
        Extras("매우 긍정적", 93, 504246, int(now + 6 * day)),
        21874,
    )
    full_price = replace(
        valheim,
        game=Game(
            appid=1966720,
            title="Lethal Company",
            image=art.format(1966720),
            description="버려진 위성에서 고철을 모아 회사에 파는 협동 공포 게임이에요.",
            price=Price(11000, 11000, 0),
            modes=("온라인 협동", "혼자서도 가능"),
            korean="none",
        ),
        extras=Extras("압도적으로 긍정적", 96, 412669),
        players=3300,
    )
    free = Overview(
        Game(730, "Counter-Strike 2", art.format(730), is_free=True, modes=("여럿이 함께",), korean="text"),
        Extras("매우 긍정적", 86, 5394722),
        1024311,
    )
    coming = Overview(Game(10, "아직 안 나온 게임", release="2027년 3월", modes=("온라인 협동",)))
    longest = Overview(
        replace(valheim.game, title="*아주_긴* 제목 " * 20, description="아주 긴 설명이 이어져요. " * 60),
        valheim.extras,
        valheim.players,
    )
    gift = Giveaway(
        "a", "Fortune Seller", "https://store.epicgames.com/ko/p/fortune-seller-218103",
        "https://cdn1.epicgames.com/spt-assets/3c0718aa4b08464eb049d8c05afab31b/fortune-seller-dsox8.jpg",
        "작은 점집을 꾸리며 손님의 운명을 바꾸는 이야기 게임이에요.", 15500, now - 3600, now + day,
    )
    later = replace(gift, title="Mystery Game 9", starts_at=now + day, ends_at=now + 2 * day)
    wishes = [(892970, "Valheim"), (1966720, "Lethal Company"), (3527290, "PEAK")]
    prices = {892970: Price(32000, 25600, 20), 1966720: Price(11000, 11000, 0)}
    many = [(4000000 + n, f"[{n}] 아주 긴 이름을 가진 게임 " * 4) for n in range(MAX_WISHES)]
    many_prices = {appid: Price(129000, 64500, 50) for appid, _ in many}
    return {
        "게임 할인 중": game_card(None, valheim, now),
        "게임 정가": game_card(None, full_price, now),
        "게임 무료": game_card(None, free, now),
        "게임 출시 전": game_card(None, coming, now),
        "게임 가장 긴 글": game_card(None, longest, now),
        "찜 할인 알림": game_card(None, valheim, now, [1, 2, 3]),
        "찜 할인 알림 모두": game_card(None, longest, now, range(10**18, 10**18 + 60)),
        "찜 목록": wish_card(None, wishes, prices),
        "찜 목록 가격 못 가져옴": wish_card(None, wishes, None),
        "찜 목록 가득": wish_card(None, many, many_prices),
        "찜 없음": wish_card(None, [], {}),
        "무료 게임": free_card(gift, [later]),
        "무료 게임 원가 모름": free_card(replace(gift, original=0)),
        "무료 게임 끝남": free_card(gift, over=True),
        "무료 게임 가장 긴 글": free_card(
            replace(gift, title="*긴_제목* " * 30, description="긴 설명 " * 200), [later, later, later]
        ),
    }
