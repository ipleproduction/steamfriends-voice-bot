"""Discord client, slash commands, API server and the background tick."""

from __future__ import annotations

import asyncio
import io
import logging
import signal
import time
from typing import Awaitable, Callable, Iterable, Iterator

import discord
from aiohttp import web
from discord import app_commands

from . import ui
from .activity import Activity
from .anon import Anon
from .fleeting import Fleeting
from .announcer import ANNOUNCE_CHANNEL_KEY, Announcer, LookupUnavailable, PermanentSendError
from .api import make_app
from .callroom import CallRooms, MemberCount, RoomPanel, build_call_group
from .config import Config
from .entrance import Entrance, build_entrance_group
from .guestroom import GuestRooms, build_guest_group
from .guide import build_guide_command
from .meetup import Meetups
from .party import Parties
from .report import Ranking, coverage_note, csv_bytes, format_duration, ranking, short_kst
from .serverlog import ServerLog, build_log_group
from .service import StatsService
from .stats import MonthStats, month_of, parse_month, previous_month
from .steam import Steam
from .store import Store
from .teams import Teams
from .tickets import ClosedTicket, OpenTicket, Panel, Tickets, build_ticket_group
from .tracker import Occupant, Tracker, desired_states
from .tts import TTS
from .verify import SiteClient, Verifier, VerifyView, build_verify_group

log = logging.getLogger("voicebot")

ANNOUNCE_RETRY_SECONDS = 600


def ranking_card(r: Ranking) -> ui.Card:
    blocks = ["\n".join(r.lines)] + ([f"*{r.note}*"] if r.note else [])
    return ui.card(f"🏆 {r.title}", "", *blocks, footer=r.footer)


def texts(components: Iterable[object]) -> Iterator[str]:
    """Every text in the cards of a received message."""
    for component in components:
        if isinstance(component, discord.TextDisplay):
            yield component.content
        yield from texts(getattr(component, "children", ()))


class DiscordPoster:
    def __init__(self, client: discord.Client) -> None:
        self.client = client

    async def _channel(self, channel_id: int) -> discord.abc.Messageable:
        channel = self.client.get_channel(channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise RuntimeError(f"channel {channel_id} cannot receive messages")
        return channel

    async def send(self, channel_id: int, ranking: Ranking) -> int:
        try:
            channel = await self._channel(channel_id)
            message = await ui.post(channel, ranking_card(ranking))
        except (discord.NotFound, discord.Forbidden, RuntimeError) as exc:
            raise PermanentSendError(str(exc)) from exc
        # discord.py re-POSTs on 5xx; if Discord had already created the first
        # message, keep the oldest and delete the extras.
        try:
            ours = await self._all_with_marker(channel, ranking.footer.split(" · ")[-1])
            for extra in ours[1:]:
                await extra.delete()
            if ours:
                return ours[0].id
        except discord.HTTPException:
            log.warning("could not check for duplicate ranking posts", exc_info=True)
        return message.id

    async def find(self, channel_id: int, marker: str) -> int | None:
        try:
            channel = await self._channel(channel_id)
            ours = await self._all_with_marker(channel, marker)
        except (discord.NotFound, RuntimeError):
            return None  # the channel is gone: the post is certainly not there
        except discord.Forbidden as exc:
            raise LookupUnavailable(str(exc)) from exc
        return ours[0].id if ours else None

    async def _all_with_marker(self, channel: discord.abc.Messageable, marker: str) -> list[discord.Message]:
        """Our messages carrying `marker`, oldest first."""
        me = self.client.user
        found: list[discord.Message] = []
        async for message in channel.history(limit=200):
            if me is None or message.author.id != me.id:
                continue
            # Posts made before the cards carry the marker in an embed footer.
            footers = [embed.footer.text or "" for embed in message.embeds]
            if any(marker in text for text in (*footers, *texts(message.components))):
                found.append(message)
        return sorted(found, key=lambda m: m.id)


class Commands(app_commands.CommandTree):
    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        command = interaction.command
        if command is None or not command._has_any_error_handlers():
            await ui.report(interaction, error)


class VoiceBot(discord.Client):
    def __init__(self, cfg: Config, store: Store) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.members = True  # privileged: must be on in the developer portal
        intents.message_content = True  # privileged too; for deleted messages in the log
        intents.guild_messages = True
        intents.guild_reactions = True
        intents.moderation = True
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            # No max_ratelimit_timeout: with one, discord.py refuses any route whose window
            # is longer, even with requests left, and channel creation is counted per day.
            # Callers that must not hang set their own timeout.
        )
        self.cfg = cfg
        self.store = store
        self.tracker = Tracker(store, max_silence_seconds=3 * cfg.heartbeat_seconds)
        self.tracker.on_resync = self._resync_now
        self._closing = False
        self._gateway_up = False
        self._announce_task: asyncio.Task | None = None
        self._warned_permanent: str | None = None
        self._install_outage_hooks()
        self.service = StatsService(store, self.tracker, cfg.complete_max_missing_seconds, time.time)
        self.announcer = Announcer(
            store=store,
            poster=DiscordPoster(self),
            month_stats=self.service.month_stats,
            build_ranking=self.build_ranking,
            first_month=self._first_month,
            announce_hour_kst=cfg.announce_hour_kst,
            clock=time.time,
        )
        self.tree = Commands(self)
        self.verifier = (
            Verifier(self, SiteClient(cfg.site_url, cfg.site_bot_key)) if cfg.verification_enabled else None
        )
        self.guest_rooms = GuestRooms(self)
        self.call_rooms = CallRooms(self)
        self.member_count = MemberCount(self)
        self.entrance = Entrance(self)
        self.server_log = ServerLog(self)
        self.tickets = Tickets(self)
        self._log_task: asyncio.Task | None = None
        self.party = Parties(self)
        self.teams = Teams(self)
        self.meetups = Meetups(self)
        self.steam = Steam(self)
        self.streaks = Activity(self)
        self.tts = TTS(self)
        self.anon = Anon(self)
        self.fleeting = Fleeting(self)
        # Each of these has views(), commands() and tick(guild).
        self.features = (
            self.party, self.teams, self.meetups, self.steam, self.streaks, self.tts, self.anon,
            self.fleeting,
        )
        self._jobs: dict[str, asyncio.Task] = {}
        self._runner: web.AppRunner | None = None
        self._tick_task: asyncio.Task | None = None
        self._announce_retry_at = 0.0
        self._warned_no_channel: str | None = None

    # setup / teardown ---------------------------------------------------

    async def setup_hook(self) -> None:
        if self.cfg.guild_id:
            guild = discord.Object(id=self.cfg.guild_id)
            self.tree.add_command(build_group(self), guild=guild)
            self.tree.add_command(build_guest_group(self.guest_rooms), guild=guild)
            self.tree.add_command(build_call_group(self.call_rooms, self.member_count), guild=guild)
            self.add_view(RoomPanel(self.call_rooms))
            self.tree.add_command(build_entrance_group(self.entrance), guild=guild)
            self.tree.add_command(build_log_group(self.server_log), guild=guild)
            self.tree.add_command(build_ticket_group(self.tickets), guild=guild)
            for view in (Panel, OpenTicket, ClosedTicket):
                self.add_view(view(self.tickets))
            self.tree.add_command(build_guide_command(), guild=guild)
            for feature in self.features:
                for command in feature.commands():
                    self.tree.add_command(command, guild=guild)
                for view in feature.views():
                    self.add_view(view)
            if self.verifier is not None:
                self.tree.add_command(build_verify_group(self.verifier), guild=guild)
                self.add_view(VerifyView(self.verifier))
        runner = web.AppRunner(make_app(self.service, self.cfg.api_key, time.time))
        await runner.setup()
        await web.TCPSite(runner, self.cfg.api_host, self.cfg.api_port).start()
        self._runner = runner
        log.info("API listening on %s:%s", self.cfg.api_host, self.cfg.api_port)
        self._tick_task = asyncio.create_task(self._tick_forever())
        self._log_task = asyncio.create_task(self.server_log.run())

    async def close(self) -> None:
        self._closing = True
        self.tracker.shutdown()
        if self._tick_task is not None:
            self._tick_task.cancel()
        if self._log_task is not None:
            self._log_task.cancel()
        for job in self._jobs.values():
            job.cancel()
        await self.steam.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        await super().close()

    async def _sync_commands(self) -> None:
        try:
            await self.tree.sync(guild=discord.Object(id=self.cfg.guild_id))
            log.info("slash commands synced")
        except discord.HTTPException:
            log.exception("slash command sync failed")

    # observation --------------------------------------------------------

    def _guild(self) -> discord.Guild | None:
        if not self.cfg.guild_id:
            return None
        guild = self.get_guild(self.cfg.guild_id)
        if guild is None or guild.unavailable:
            return None
        return guild

    def _snapshot(self, guild: discord.Guild) -> tuple[dict[int, list[Occupant]], dict[int, str]]:
        channels: dict[int, list[Occupant]] = {}
        names: dict[int, str] = {}
        for channel in guild.channels:
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                continue
            occupants = []
            for user_id, vs in channel.voice_states.items():
                member = guild.get_member(user_id)
                if member is not None:
                    if member.bot:
                        continue
                    names[user_id] = member.display_name
                occupants.append(
                    Occupant(
                        user_id=user_id,
                        self_mute=vs.self_mute,
                        self_deaf=vs.self_deaf,
                        server_mute=vs.mute,
                        server_deaf=vs.deaf,
                    )
                )
            if occupants:
                channels[channel.id] = occupants
        return channels, names

    def _sync(self, guild: discord.Guild) -> None:
        if self._closing:
            return
        channels, _ = self._snapshot(guild)
        afk_id = guild.afk_channel.id if guild.afk_channel else None
        self.tracker.sync(desired_states(channels, afk_id, self.store.excluded_channels()))

    def _start_observing(self, fresh: bool = False) -> None:
        """Begin observing if the guild is usable. `fresh` restarts even when already
        observing (used after RESUME, whose replayed events carry no timestamps)."""
        guild = self._guild()
        if self._closing or not self._gateway_up or guild is None:
            return
        if self.tracker.connected and not fresh:
            return
        self.tracker.begin_observation()
        _, names = self._snapshot(guild)
        now = time.time()
        with self.store.transaction():
            for user_id, name in names.items():
                self.store.upsert_name(user_id, name, now)
        self._sync(guild)
        log.info("observing guild %s (%s)", guild.name, guild.id)

    # gateway events -----------------------------------------------------

    @property
    def online(self) -> bool:
        """Whether the cache is current. False while missed events are being replayed."""
        return self._gateway_up

    async def on_connect(self) -> None:
        self._gateway_up = True

    async def on_ready(self) -> None:
        if not self._gateway_up:
            return  # discord.py waits before this event, and the connection was lost meanwhile
        log.info(
            "logged in as %s; guilds: %s",
            self.user,
            ", ".join(f"{g.name} ({g.id})" for g in self.guilds) or "none",
        )
        if not self.cfg.guild_id:
            log.warning("GUILD_ID is not set: setup mode, nothing is recorded")
            return
        for guild in list(self.guilds):
            if guild.id != self.cfg.guild_id:
                log.warning("leaving unexpected guild %s (%s)", guild.name, guild.id)
                await guild.leave()
        if self.get_guild(self.cfg.guild_id) is None:
            log.warning("bot is not in guild %s yet; waiting for an invite", self.cfg.guild_id)
            return
        self._start_observing()
        await self._resume_speech()
        await self._sync_commands()
        guild = self._guild()
        if guild is not None:
            await self.entrance.clear_left_members(guild)

    async def on_guild_available(self, guild: discord.Guild) -> None:
        if guild.id == self.cfg.guild_id:
            self._start_observing()
            await self._resume_speech()

    async def _resume_speech(self) -> None:
        """Reading aloud pauses while the bot cannot see who is in the room."""
        guild = self._guild()
        if guild is None or not self._gateway_up or self._closing:
            return
        try:
            await self.tts.on_reconnect(guild)
        except Exception:
            log.exception("could not resume reading aloud")

    def _install_outage_hooks(self) -> None:
        """Drop our guild's cached voice states when it becomes unavailable, and members
        who left meanwhile when it comes back.

        discord.py keeps the cached Guild across an outage and, when GUILD_CREATE
        brings it back, only adds the voice states it receives, so members who left
        during the outage would linger. The clear must happen when GUILD_DELETE is
        parsed, not in on_guild_unavailable: handlers run as later tasks, after a
        replayed GUILD_CREATE may already have loaded the fresh states.
        A member kept by mistake would leave guild.chunked false for good.
        Private API: discord.py is pinned in requirements.txt.
        """
        parsers = self._connection.parsers
        original = parsers.get("GUILD_DELETE")
        if original is None:
            log.warning("discord.py has no GUILD_DELETE parser; stale voice states are not cleared")
            return

        def guild_delete(data: dict) -> None:
            try:
                if data.get("unavailable") and int(data["id"]) == self.cfg.guild_id:
                    guild = self.get_guild(self.cfg.guild_id)
                    voice_states = getattr(guild, "_voice_states", None)
                    if isinstance(voice_states, dict):
                        voice_states.clear()
            except Exception:
                log.exception("clearing voice states on guild outage failed")
            original(data)

        parsers["GUILD_DELETE"] = guild_delete
        create = parsers["GUILD_CREATE"]

        def guild_create(data: dict) -> None:
            try:
                members = data.get("members", [])
                if int(data["id"]) == self.cfg.guild_id and len(members) == data.get("member_count"):
                    guild = self.get_guild(self.cfg.guild_id)
                    cached = getattr(guild, "_members", None)
                    if isinstance(cached, dict):
                        present = {int(m["user"]["id"]) for m in members}
                        for user_id in cached.keys() - present:
                            del cached[user_id]
            except Exception:
                log.exception("dropping members who left during a guild outage failed")
            create(data)

        parsers["GUILD_CREATE"] = guild_create

    def _resync_now(self) -> None:
        guild = self._guild()
        if guild is not None:
            self._sync(guild)

    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        if guild.id == self.cfg.guild_id:
            self.tracker.mark_disconnected()
            self.tts.on_disconnect()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if not self.cfg.guild_id:
            log.info("joined guild %s (%s)", guild.name, guild.id)
            return
        if guild.id != self.cfg.guild_id:
            log.warning("leaving unexpected guild %s (%s)", guild.name, guild.id)
            await guild.leave()
            return
        self._start_observing()
        await self._sync_commands()

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if guild.id == self.cfg.guild_id:
            log.warning("removed from guild %s; recording stopped", guild.id)
            self.tracker.mark_disconnected()

    async def on_disconnect(self) -> None:
        self._gateway_up = False
        self.tracker.mark_disconnected()
        self.tts.on_disconnect()
        self.anon.caught_up = False

    async def on_resumed(self) -> None:
        self._gateway_up = True
        self._start_observing(fresh=True)
        await self._resume_speech()

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if self._closing or member.guild.id != self.cfg.guild_id:
            return
        if member == member.guild.me:
            await self.tts.on_voice(member, before, after)  # moved or disconnected
        if member.bot:
            if before.channel is not None and before.channel != after.channel:
                await self.call_rooms.keep_locked(before.channel)
            return
        self.store.upsert_name(member.id, member.display_name, time.time())
        self._sync(member.guild)
        self.server_log.on_voice(member, before, after)
        # Together, because `after` is live: a later call would read a newer channel.
        await asyncio.gather(
            self.guest_rooms.on_voice(member, before, after),
            self.call_rooms.on_voice(member, before, after),
            self.tts.on_voice(member, before, after),
        )

    def _ours(self, guild: discord.Guild | None) -> bool:
        return not self._closing and guild is not None and guild.id == self.cfg.guild_id

    async def on_member_join(self, member: discord.Member) -> None:
        if self._ours(member.guild):
            self.server_log.on_join(member)
            await self.entrance.on_join(member)

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id == self.cfg.guild_id and not self._closing:
            self.server_log.on_leave(payload.user)
            guild = self._guild()
            if guild is not None:
                # First, without waiting: they may come back and vote again.
                await self.meetups.on_member_remove(payload.user.id)
                await self.entrance.on_leave(guild, payload.user)

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        guild = self._guild()
        if guild is not None and payload.guild_id == guild.id:
            await self.entrance.on_reaction(guild, payload, add=True)

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        guild = self._guild()
        if guild is not None and payload.guild_id == guild.id:
            await self.entrance.on_reaction(guild, payload, add=False)

    async def on_message(self, message: discord.Message) -> None:
        if self._ours(message.guild):
            self.tts.on_message(message)
            if not self.unnamed(message.channel):
                await self.streaks.on_message(message)
            await asyncio.gather(self.anon.on_message(message), self.fleeting.on_message(message))

    def unnamed(self, channel: Any) -> bool:
        """Channels where nothing may record who wrote."""
        ids = {channel.id, getattr(channel, "parent_id", None)}
        return bool(ids & {*self.anon.channels(), self.fleeting.channel_id()})

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self._forget_messages(payload.guild_id, payload.channel_id, [payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self._forget_messages(payload.guild_id, payload.channel_id, payload.message_ids)

    async def _forget_messages(
        self, guild_id: int | None, channel_id: int, message_ids: Iterable[int]
    ) -> None:
        if guild_id != self.cfg.guild_id or self._closing:
            return
        for message_id in message_ids:
            for feature in (self.party, self.teams, self.meetups):
                feature.on_message_delete(message_id)
            await self.tts.on_message_delete(channel_id, message_id)

    async def on_message_delete(self, message: discord.Message) -> None:
        if self._ours(message.guild):
            self.server_log.on_delete(message)

    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        for message in messages:
            if self._ours(message.guild):
                self.server_log.on_delete(message)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if self._ours(after.guild):
            self.server_log.on_edit(before, after)

    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if self._ours(entry.guild):
            self.server_log.on_audit(entry)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if channel.guild.id == self.cfg.guild_id:
            self.guest_rooms.on_channel_delete(channel.id)
            self.call_rooms.on_channel_delete(channel.id)
            self.member_count.on_channel_delete(channel.id)
            self.tickets.on_channel_delete(channel.id)
            for feature in (self.meetups, self.steam, self.streaks, self.anon):
                feature.on_channel_delete(channel.id)

    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        if after.id == self.cfg.guild_id and before.afk_channel != after.afk_channel:
            self._sync(after)

    # background ---------------------------------------------------------

    def _first_month(self) -> str | None:
        first = self.store.first_observation_start()
        return month_of(first) if first is not None else None

    def build_ranking(self, stats: MonthStats) -> Ranking:
        return ranking(stats, self.service.names_for(stats), self.cfg.announce_top_n)

    async def _tick_forever(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                self._heartbeat_tick()
            except Exception:
                log.exception("heartbeat failed")
            # The announcer runs on its own so slow Discord REST calls never delay
            # the heartbeat (a late heartbeat is treated as a gap).
            if self._announce_task is None or self._announce_task.done():
                self._announce_task = asyncio.create_task(self._announce_tick())
            self._start_jobs()
            await asyncio.sleep(self.cfg.heartbeat_seconds)

    def _heartbeat_tick(self) -> None:
        if self._closing:
            return
        if not self.tracker.connected and self._gateway_up:
            # e.g. an earlier begin_observation failed to commit
            self._start_observing()
        if self.tracker.heartbeat():
            self._resync_now()

    def _start_jobs(self) -> None:
        """One task per feature, so a slow one holds up only itself."""
        # Only with a trustworthy view of who is in voice.
        guild = self._guild()
        if self._closing or guild is None or not self.tracker.connected:
            return
        for job in (
            self.guest_rooms.sweep,
            self.call_rooms.sweep,
            self.member_count.refresh,
            *(feature.tick for feature in self.features),
        ):
            name = f"{type(job.__self__).__name__}.{job.__name__}"
            running = self._jobs.get(name)
            if running is None or running.done():
                self._jobs[name] = asyncio.create_task(self._run_job(name, job, guild))

    async def _run_job(
        self, name: str, job: Callable[[discord.Guild], Awaitable[None]], guild: discord.Guild
    ) -> None:
        try:
            await job(guild)
        except Exception:
            log.exception("%s failed", name)

    async def _announce_tick(self) -> None:
        # Announce only while observing: a disconnected bot sees a truncated month.
        if self._closing or not self.tracker.connected or time.time() < self._announce_retry_at:
            return
        try:
            result = await asyncio.wait_for(self.announcer.run_once(), timeout=120)
        except PermanentSendError as exc:
            self._announce_retry_at = time.time() + ANNOUNCE_RETRY_SECONDS
            key = f"{self.store.get_setting(ANNOUNCE_CHANNEL_KEY)}:{exc}"
            if self._warned_permanent != key:
                self._warned_permanent = key
                log.warning("monthly ranking cannot be posted: %s (set /음성통계 발표채널 again)", exc)
            return
        except Exception:
            self._announce_retry_at = time.time() + ANNOUNCE_RETRY_SECONDS
            log.exception("monthly ranking failed; retrying in %ss", ANNOUNCE_RETRY_SECONDS)
            return
        if result and result.outcome == "no_channel" and self._warned_no_channel != result.month:
            self._warned_no_channel = result.month
            log.warning("%s ranking is due but no announce channel is set", result.month)


def _resolve_month(raw: str | None) -> str:
    if raw is None or not raw.strip():
        return previous_month(time.time())
    return parse_month(raw.strip())


def build_group(bot: VoiceBot) -> app_commands.Group:
    group = app_commands.Group(
        name="음성통계",
        description="음성방 체류시간 통계",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    async def month_or_reply(interaction: discord.Interaction, raw: str | None) -> str | None:
        try:
            return _resolve_month(raw)
        except ValueError:
            await interaction.response.send_message(
                "월은 2026-11처럼 YYYY-MM 형식으로 적어주세요.", ephemeral=True
            )
            return None

    @group.command(name="csv", description="회원별 월 합계 CSV (월을 비우면 지난달)")
    @app_commands.rename(month="월")
    @app_commands.describe(month="YYYY-MM, 예: 2026-11")
    async def csv_command(interaction: discord.Interaction, month: str | None = None) -> None:
        resolved = await month_or_reply(interaction, month)
        if resolved is None:
            return
        stats = bot.service.month_stats(resolved)
        data = csv_bytes(stats, bot.service.names_for(stats))
        note = coverage_note(stats) or "전체 집계"
        await interaction.response.send_message(
            f"{resolved} 음성방 체류시간 ({note})",
            file=discord.File(io.BytesIO(data), filename=f"voice-{resolved}.csv"),
            ephemeral=True,
        )

    @group.command(name="미리보기", description="월 순위 미리보기 (월을 비우면 지난달)")
    @app_commands.rename(month="월")
    @app_commands.describe(month="YYYY-MM, 예: 2026-11")
    async def preview_command(interaction: discord.Interaction, month: str | None = None) -> None:
        resolved = await month_or_reply(interaction, month)
        if resolved is None:
            return
        stats = bot.service.month_stats(resolved)
        await interaction.response.send_message(
            view=ranking_card(bot.build_ranking(stats)), ephemeral=True
        )

    @group.command(name="상태", description="수집 상태와 설정")
    async def status_command(interaction: discord.Interaction) -> None:
        now = time.time()
        current = month_of(now)
        stats = bot.service.month_stats(current)
        first = bot.store.first_observation_start()
        channel_id = bot.store.get_setting(ANNOUNCE_CHANNEL_KEY)
        excluded = sorted(bot.store.excluded_channels())
        lines = [
            f"수집 시작: {short_kst(first)}" if first else "수집 시작: 아직 없음",
            f"디스코드 연결: {'정상' if bot.tracker.connected else '끊김'}",
            f"이번 달({current}) 누락: {format_duration(stats.missing_seconds)}",
            f"발표 채널: <#{channel_id}>" if channel_id else "발표 채널: 미지정",
            "제외 방: " + (", ".join(f"<#{c}>" for c in excluded) or "없음") + " (AFK 채널은 자동 제외)",
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @group.command(name="발표채널", description="월간 순위를 올릴 채널 지정")
    @app_commands.rename(channel="채널")
    async def announce_channel_command(
        interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        perms = channel.permissions_for(channel.guild.me)
        missing = [
            label
            for label, ok in (
                ("채널 보기", perms.view_channel),
                ("메시지 보내기", perms.send_messages),
                ("링크 첨부", perms.embed_links),
                ("메시지 기록 보기", perms.read_message_history),
            )
            if not ok
        ]
        if missing:
            await interaction.response.send_message(
                f"{channel.mention}에서 봇 권한이 부족해서 지정하지 않았어요: {', '.join(missing)}\n"
                "채널 권한에서 봇 역할에 위 권한을 주고 다시 지정해 주세요.",
                ephemeral=True,
            )
            return
        bot.store.set_setting(ANNOUNCE_CHANNEL_KEY, str(channel.id))
        await interaction.response.send_message(
            f"월간 순위 발표 채널을 {channel.mention}(으)로 지정했어요.", ephemeral=True
        )

    @group.command(name="제외추가", description="집계에서 뺄 음성방 추가 (지금부터 적용)")
    @app_commands.rename(channel="채널")
    async def exclude_add_command(
        interaction: discord.Interaction, channel: discord.VoiceChannel | discord.StageChannel
    ) -> None:
        added = bot.store.add_excluded_channel(channel.id, time.time())
        bot._sync(channel.guild)
        text = "제외 방에 추가했어요. 지금부터 집계하지 않아요." if added else "이미 제외된 방이에요."
        await interaction.response.send_message(f"{channel.mention}: {text}", ephemeral=True)

    @group.command(name="제외해제", description="제외했던 음성방을 다시 집계 (지금부터 적용)")
    @app_commands.rename(channel="채널")
    async def exclude_remove_command(
        interaction: discord.Interaction, channel: discord.VoiceChannel | discord.StageChannel
    ) -> None:
        removed = bot.store.remove_excluded_channel(channel.id)
        bot._sync(channel.guild)
        text = "다시 집계해요." if removed else "제외 목록에 없는 방이에요."
        await interaction.response.send_message(f"{channel.mention}: {text}", ephemeral=True)

    return group


async def amain() -> None:
    discord.utils.setup_logging(level=logging.INFO)
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    bot = VoiceBot(cfg, store)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    try:
        async with bot:
            runner = asyncio.create_task(bot.start(cfg.discord_token))
            stopper = asyncio.create_task(stop.wait())
            done, _ = await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if runner in done:
                runner.result()
            log.info("stop requested")
        if not runner.done():
            await asyncio.wait({runner}, timeout=10)
    finally:
        store.close()


def run() -> None:
    asyncio.run(amain())
