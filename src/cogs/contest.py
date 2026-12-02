"""
Anonymous song contests.

Lifecycle:
  1. `/contest add <suno url>`  (anyone)  -> stores an entry, never echoes the link
                                              (MP3 upload required the first time)
  2. `/contest play`            (anyone)  -> plays every entry in order, anonymously
                                              (shows only "Entry N" + title), then posts
                                              a ranking card. Each person orders every
                                              song except their own.
  3. `/contest results`         (admin)   -> sums the ranking points, reveals the entries
                                              and the artist/link/submitter, and announces
                                              the winner

Modeled on the Games cog (active-state gating + Suno playback + button voting) and the
music cog's `request` command (anonymous Suno-URL submission + dedup).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import escape_markdown

from src.utils import contest_images as cimg
from src.utils.extractor import extract_song_info
from src.data.db import (
    get_contest,
    list_active_contests,
    resolve_active_contest,
    create_contest,
    set_contest_status,
    set_contest_name,
    set_contest_voting_message,
    close_contest_submissions,
    set_contest_deadline,
    close_due_submissions,
    submissions_are_open,
    add_contest_entry,
    count_entries,
    get_contest_entries,
    assign_entry_numbers,
    update_entry_metadata,
    get_entry_owner,
    get_user_entry,
    get_entry_by_artist,
    replace_user_entry,
    get_user_ranking,
    set_user_ranking,
    tally_votes,
    sample_radio_tracks,
)

log = logging.getLogger(__name__)

# A select menu can hold at most 25 options. Larger ballots page through them.
MAX_SELECT_OPTIONS = 25
# `/contest test` restages a contest with this exact name. A differently named
# contest is left alone.
TEST_CONTEST_NAME = "Test contest"
TEST_CONTEST_MIN = 2
TEST_CONTEST_MAX = 25

_CONTEST_OPTION = "Optional. Leave blank to use the only open contest"


async def _autocomplete_contest_name(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    if interaction.guild_id is None:
        return []
    current_l = (current or "").strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for contest in list_active_contests(guild_id=interaction.guild_id):
        label = (contest.get("name") or "").strip()
        if not label:
            continue
        if current_l and current_l not in label.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=label[:100]))
    return choices[:25]

_SUNO_SONG_RE = re.compile(r"suno\.com/song/([0-9a-fA-F\-]{36})")

EMBED_COLOR_INFO = 0x5865F2
EMBED_COLOR_OK = 0x2ECC71
EMBED_COLOR_ERR = 0xE74C3C
EMBED_COLOR_GOLD = 0xFFD700
EMBED_COLOR_PLAYING = 0x580FD6

_DEADLINE_CLEAR = frozenset({"clear", "none", "off", "remove", "unset"})


def _parse_submission_deadline(when: str) -> tuple[int | None, str | None]:
    """Parse a deadline string -> unix seconds (UTC), or None to clear.

    Returns (timestamp, error_message). On success error is None.
    """
    raw = (when or "").strip()
    if not raw:
        return None, "Please provide a date/time, or `clear` to remove the deadline."
    if raw.lower() in _DEADLINE_CLEAR:
        return None, None

    if raw.isdigit() and len(raw) >= 10:
        try:
            ts = int(raw)
            if ts <= int(datetime.now(timezone.utc).timestamp()):
                return None, "That time is already in the past."
            return ts, None
        except ValueError:
            pass

    patterns = (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
    )
    parsed = None
    for fmt in patterns:
        try:
            parsed = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue
    if parsed is None:
        return None, (
            "Couldn't read that date. Try `YYYY-MM-DD`, `YYYY-MM-DD 18:00`, "
            "`MM/DD/YYYY`, or `clear` to remove a deadline. Times are **UTC**."
        )
    ts = int(parsed.timestamp())
    if ts <= int(datetime.now(timezone.utc).timestamp()):
        return None, "That time is already in the past."
    return ts, None


def _format_deadline(close_at: int | None) -> str:
    if not close_at:
        return "No deadline"
    return f"<t:{int(close_at)}:F> (<t:{int(close_at)}:R>)"


def _submissions_closed_message(contest: dict) -> str:
    if contest.get("status") == "submissions_closed":
        return "Submissions are closed for this contest. Ask an admin to run `/contest play` when you're ready."
    return "This contest is already playing, or ranking is open."


def _fallback_extract_suno_song_id(url: str) -> tuple[str | None, str | None]:
    """Best-effort Suno song-id parse used only if the music cog is unavailable."""
    if not url:
        return None, None
    u = url.strip()
    if u.startswith("<") and u.endswith(">"):
        u = u[1:-1].strip()
    m = _SUNO_SONG_RE.search(u)
    if not m:
        return None, None
    song_id = m.group(1).lower()
    return f"https://suno.com/song/{song_id}", song_id


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def place_name(place: int) -> str:
    """1st/2nd/3rd wear medal names. Every later place is an ordinal."""
    return {1: "Gold", 2: "Silver", 3: "Bronze"}.get(place, _ordinal(place))


def ranking_footer(label: str, ballots: int) -> str:
    noun = "ranking" if ballots == 1 else "rankings"
    return f"{label} • {ballots} {noun}"


def _entry_letter(entry: dict | None) -> str:
    if not entry or not entry.get("entry_no"):
        return "?"
    return cimg.entry_label(entry["entry_no"])


def format_ranking_lines(rows: list[tuple[int, int, dict | None]]) -> str:
    """rows are (place, points, entry) from most liked to least."""
    lines = []
    for place, points, entry in rows:
        pt = "pt" if points == 1 else "pts"
        lines.append(
            f"**{place_name(place)}** · Entry {_entry_letter(entry)} · {points} {pt}"
        )
    return "\n".join(lines)


class ContestRankSelect(discord.ui.Select):
    """Pick the next song in a private most-liked-to-least ranking."""

    def __init__(self, *, entries: list[dict], place: int):
        options = []
        for e in entries:
            title = (e.get("title") or "Untitled")[:90]
            options.append(
                discord.SelectOption(
                    label=f"Entry {_entry_letter(e)}",
                    description=title,
                    value=str(e["id"]),
                )
            )
        super().__init__(
            placeholder=f"{place_name(place)} — pick a song",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view: "ContestRankView" = self.view  # type: ignore[assignment]
        chosen = int(self.values[0])
        if chosen in view.order or chosen not in view.eligible_ids:
            view.page = 0
            view.rebuild()
            await interaction.response.edit_message(content=view.render_text(), view=view)
            return
        view.order.append(chosen)
        view.page = 0
        if len(view.order) == len(view.eligible):
            try:
                stored = set_user_ranking(
                    contest_id=view.contest_id,
                    user_id=interaction.user.id,
                    ordered_entry_ids=view.order,
                )
            except ValueError as e:
                log.warning("[contest] ranking rejected: %s", e)
                view.order.clear()
                view.rebuild()
                await interaction.response.edit_message(content=str(e), view=view)
                return
            except Exception as e:
                log.warning("[contest] set ranking failed: %s", e)
                view.order.clear()
                view.rebuild()
                await interaction.response.edit_message(
                    content="Could not save your ranking, please try again.", view=view
                )
                return
            view.saved = stored
            view.order.clear()
            await interaction.response.edit_message(
                content="Your ranking is saved:\n" + view.format_stored(stored),
                view=None,
            )
            await view.refresh_public_footer()
            return
        view.rebuild()
        await interaction.response.edit_message(content=view.render_text(), view=view)


class ContestRankStartOver(discord.ui.Button):
    def __init__(self):
        super().__init__(style=discord.ButtonStyle.secondary, label="Start over", row=2)

    async def callback(self, interaction: discord.Interaction):
        view: "ContestRankView" = self.view  # type: ignore[assignment]
        view.order.clear()
        view.page = 0
        view.rebuild()
        await interaction.response.edit_message(content=view.render_text(), view=view)


class ContestRankMore(discord.ui.Button):
    def __init__(self, *, page: int, pages: int):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=f"More songs ({page + 1}/{pages})",
            row=2,
        )

    async def callback(self, interaction: discord.Interaction):
        view: "ContestRankView" = self.view  # type: ignore[assignment]
        remaining = view.remaining()
        pages = max(1, (len(remaining) + MAX_SELECT_OPTIONS - 1) // MAX_SELECT_OPTIONS)
        view.page = (view.page + 1) % pages
        view.rebuild()
        await interaction.response.edit_message(content=view.render_text(), view=view)


class ContestRankView(discord.ui.View):
    """Ephemeral ballot: place every eligible song, favorite first.

    The voter's own submissions are shown as a greyed-out row and are absent
    from the picker. Nothing is written until the order is complete, so leaving
    halfway keeps the previous ranking.
    """

    def __init__(
        self,
        *,
        contest_id: int,
        eligible: list[dict],
        own: list[dict],
        saved: list[dict],
        public_message,
        label: str | None = None,
    ):
        super().__init__(timeout=180)
        self.contest_id = contest_id
        self.public_message = public_message
        self.label = label or cimg.CONTEST_LABEL
        self.eligible = eligible
        self.eligible_ids = [e["id"] for e in eligible]
        self.own = own
        self.saved = saved
        self.by_id = {e["id"]: e for e in eligible}
        self.by_id.update({e["id"]: e for e in own})
        self.order: list[int] = []
        self.page = 0
        self.rebuild()

    def remaining(self) -> list[dict]:
        placed = set(self.order)
        return [e for e in self.eligible if e["id"] not in placed]

    def rebuild(self) -> None:
        self.clear_items()
        remaining = self.remaining()
        if remaining:
            pages = max(1, (len(remaining) + MAX_SELECT_OPTIONS - 1) // MAX_SELECT_OPTIONS)
            if self.page >= pages:
                self.page = 0
            start = self.page * MAX_SELECT_OPTIONS
            chunk = remaining[start : start + MAX_SELECT_OPTIONS]
            self.add_item(ContestRankSelect(entries=chunk, place=len(self.order) + 1))
            if pages > 1:
                self.add_item(ContestRankMore(page=self.page, pages=pages))
        if self.own:
            if len(self.own) == 1:
                own_label = f"Entry {_entry_letter(self.own[0])} is your song"
            else:
                own_label = f"{len(self.own)} of your songs are left off"
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    label=own_label[:80],
                    disabled=True,
                    row=1,
                )
            )
        if self.order:
            self.add_item(ContestRankStartOver())

    def format_stored(self, stored: list[dict]) -> str:
        rows = [
            (int(r["place"]), int(r["points"]), self.by_id.get(r["entry_id"]))
            for r in stored
        ]
        return format_ranking_lines(rows)

    def render_text(self) -> str:
        if not self.eligible:
            return "Every entry here is yours, so there's nothing for you to rank."
        n = len(self.eligible)
        if self.order:
            rows = [
                (i + 1, n - i, self.by_id.get(eid))
                for i, eid in enumerate(self.order)
            ]
            nxt = place_name(len(self.order) + 1)
            text = "New ranking, not saved yet:\n" + format_ranking_lines(rows)
            text += f"\n\nNext pick is **{nxt}**."
            if self.saved:
                text += " Your saved ranking stays until you finish this one."
            return text
        intro = (
            "Order every song except yours, most liked first. "
            "1st is gold, 2nd is silver, 3rd is bronze, and last place is worth 1 point. "
            "Your ranking saves when you place the last song."
        )
        if self.saved:
            return "Your saved ranking:\n" + self.format_stored(self.saved) + "\n\n" + intro
        return intro

    async def refresh_public_footer(self):
        try:
            totals = tally_votes(contest_id=self.contest_id)
            m = self.public_message
            if m and m.embeds:
                embed = m.embeds[0]
                embed.set_footer(text=ranking_footer(self.label, int(totals["ballots"])))
                # `attachments=[]` keeps the already-embedded images inside the embed
                # (their URLs are now CDN links). Without it, editing a message that
                # used attachment:// images makes Discord re-show those files as a
                # loose gallery above the embed (duplicate images).
                await m.edit(embed=embed, attachments=[])
        except Exception as e:
            log.debug("[contest] footer refresh failed: %s", e)


class OpenBallotButton(discord.ui.Button):
    def __init__(self):
        super().__init__(style=discord.ButtonStyle.primary, label="Rank the songs", custom_id="contest_open_ballot")

    async def callback(self, interaction: discord.Interaction):
        view: "ContestVoteView" = self.view  # type: ignore[assignment]
        if interaction.user.bot:
            return await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        own = [e for e in view.entries if str(e.get("submitted_by") or "") == uid]
        own_ids = {e["id"] for e in own}
        eligible = [e for e in view.entries if e["id"] not in own_ids]
        try:
            saved = get_user_ranking(contest_id=view.contest_id, user_id=interaction.user.id)
        except Exception as e:
            log.warning("[contest] get ranking failed: %s", e)
            saved = []
        ballot = ContestRankView(
            contest_id=view.contest_id,
            eligible=eligible,
            own=own,
            saved=saved,
            public_message=interaction.message,
            label=view.label,
        )
        await interaction.response.send_message(
            content=ballot.render_text(),
            view=ballot,
            ephemeral=True,
        )


class ContestVoteView(discord.ui.View):
    """Public ranking card: one button that opens a private ordering ballot.

    Rankings persist to the DB so results survive a restart.
    """

    def __init__(self, *, contest_id: int, entries: list[dict], timeout: float | None = None, label: str | None = None):
        super().__init__(timeout=timeout)
        self.contest_id = contest_id
        self.entries = entries
        self.label = label or cimg.CONTEST_LABEL
        self.add_item(OpenBallotButton())


class Contest(commands.Cog):
    """Anonymous song contests."""

    def __init__(self, bot):
        self.bot = bot
        # guild_id -> True ONLY while entries are actively being played (blocks the
        # radio for the duration of a listening party). Cleared once the party ends
        # so the radio resumes and voting can stay open across multiple parties.
        self.active_contests: dict[int, bool] = {}
        # guild_id present while a listening party is in progress (concurrency guard).
        self._playing: set[int] = set()

    async def cog_load(self):
        self._deadline_check.start()

    async def cog_unload(self):
        self._deadline_check.cancel()

    @tasks.loop(minutes=1)
    async def _deadline_check(self):
        try:
            n = close_due_submissions()
            if n:
                log.info("[contest] auto-closed submissions on %s contest(s)", n)
        except Exception as e:
            log.warning("[contest] deadline check failed: %s", e)

    @_deadline_check.before_loop
    async def _deadline_check_before(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ helpers

    def is_contest_active(self, guild_id: int) -> bool:
        """Parallel to Games.is_game_active — used by the music cog to back off."""
        return guild_id in self.active_contests

    @staticmethod
    def _is_admin(member: discord.Member) -> bool:
        try:
            perms = member.guild_permissions
            return bool(perms.administrator or perms.manage_guild)
        except Exception:
            return False

    async def _canonicalize_suno(self, url: str) -> tuple[str | None, str | None]:
        """Validate/normalize a Suno URL -> (canonical_url, song_id)."""
        loop = asyncio.get_event_loop()
        music_cog = self.bot.get_cog("Music")
        if music_cog and hasattr(music_cog, "_extract_suno_song_id"):
            try:
                return await loop.run_in_executor(None, music_cog._extract_suno_song_id, url)
            except Exception as e:
                log.debug("[contest] music cog canonicalize failed: %s", e)
        return _fallback_extract_suno_song_id(url)

    async def _deny_if_not_admin(self, ctx: commands.Context) -> bool:
        """Return True (and reply) if the invoker is not an admin."""
        if self._is_admin(ctx.author):
            return False
        embed = discord.Embed(
            title="Admins only",
            description="Only server admins can manage contests.",
            color=EMBED_COLOR_ERR,
        )
        await self._reply(ctx, embed=embed, ephemeral=True)
        return True

    async def _ctx(self, interaction: discord.Interaction) -> commands.Context:
        return await commands.Context.from_interaction(interaction)

    async def _reply(self, ctx: commands.Context, *, embed: discord.Embed, ephemeral: bool = False, **kwargs):
        """Reply for slash-invoked contest commands (always via Interaction)."""
        inter = ctx.interaction
        if inter is None:
            return await ctx.send(embed=embed, **kwargs)
        if inter.response.is_done():
            return await inter.followup.send(embed=embed, ephemeral=ephemeral, **kwargs)
        return await inter.response.send_message(embed=embed, ephemeral=ephemeral, **kwargs)

    @staticmethod
    def _attach(embed: discord.Embed, path: str | None, files: list, *, name: str, as_thumbnail: bool = False) -> None:
        """Attach a local image/GIF to `embed`, appending the File to `files`.

        No-op if the path is missing, so callers can attach several optional
        assets to one embed and send whatever ended up in `files`.
        """
        if not path or not os.path.isfile(path):
            return
        fname = name + (os.path.splitext(path)[1].lower() or ".png")
        if as_thumbnail:
            embed.set_thumbnail(url=f"attachment://{fname}")
        else:
            embed.set_image(url=f"attachment://{fname}")
        try:
            files.append(discord.File(path, filename=fname))
        except Exception as e:
            log.debug("[contest] could not attach image %s: %s", path, e)

    @staticmethod
    def _files_kwargs(files: list) -> dict:
        """Send kwargs for an optional list of attachments (empty -> no kwarg)."""
        return {"files": files} if files else {}

    def _get_music_cog(self):
        return self.bot.get_cog("Music")

    @staticmethod
    def _open_contest_names(contests: list[dict]) -> str:
        labels = []
        for contest in contests:
            name = (contest.get("name") or "").strip()
            labels.append(f"**{escape_markdown(name)}**" if name else "**unnamed**")
        if len(labels) == 1:
            return labels[0]
        if len(labels) == 2:
            return f"{labels[0]} and {labels[1]}"
        return ", ".join(labels[:-1]) + f", and {labels[-1]}"

    def _contest_choice_error(self, result: dict, typed: str) -> str | None:
        code = result.get("error")
        if code == "missing_name":
            return (
                f"More than one contest is open ({self._open_contest_names(result['contests'])}). "
                "Pass the contest name so I know which one."
            )
        if code == "unknown_name":
            clean = (typed or "").strip()
            if result["contests"]:
                return (
                    f"No open contest is named **{escape_markdown(clean)}**. "
                    f"Open now: {self._open_contest_names(result['contests'])}."
                )
            return f"No open contest is named **{escape_markdown(clean)}**."
        return None

    async def _reply_contest_choice(self, ctx: commands.Context, message: str) -> None:
        await self._reply(
            ctx,
            embed=discord.Embed(title="Which contest?", description=message, color=EMBED_COLOR_ERR),
            ephemeral=True,
        )

    def _name_taken(self, contests: list[dict], name: str, *, except_id: int | None = None) -> bool:
        key = name.strip().lower()
        for contest in contests:
            if except_id is not None and contest["id"] == except_id:
                continue
            if (contest.get("name") or "").strip().lower() == key:
                return True
        return False

    async def _release_playback_if_idle(self, ctx: commands.Context, guild_id: int) -> None:
        """Hand the radio back when no contest is still in a listening party."""
        still_playing = any(
            c.get("status") == "playing" for c in list_active_contests(guild_id=guild_id)
        )
        if still_playing:
            return
        self.active_contests.pop(guild_id, None)
        self._playing.discard(guild_id)
        await self._restore_radio(ctx)

    async def _delete_voting_card(self, ctx: commands.Context, contest: dict) -> None:
        """Remove the previous ranking card, if we still have its message id."""
        channel_id = contest.get("voting_channel_id")
        message_id = contest.get("voting_message_id")
        if not channel_id or not message_id or ctx.guild is None:
            return
        try:
            channel = ctx.guild.get_channel(int(channel_id))
            if channel is None:
                channel = await ctx.guild.fetch_channel(int(channel_id))
            message = await channel.fetch_message(int(message_id))
            await message.delete()
        except Exception as e:
            log.debug("[contest] could not delete ranking card: %s", e)

    async def _restore_radio(self, ctx: commands.Context) -> None:
        """Hand control back to the music cog once the contest is over."""
        music_cog = self._get_music_cog()
        if not music_cog:
            return
        try:
            if hasattr(music_cog, "_clear_now_playing_if_guild"):
                music_cog._clear_now_playing_if_guild(ctx.guild.id)
            if ctx.voice_client and ctx.voice_client.is_playing():
                ctx.voice_client.stop()
            if music_cog.queues.get(ctx.guild.id):
                radio_ctx = music_cog._ctx_for_autofill(ctx.guild.id, fallback_ctx=ctx)
                await music_cog.play_next(radio_ctx)
            elif hasattr(music_cog, "_schedule_autofill_if_idle"):
                music_cog._schedule_autofill_if_idle(ctx)
        except Exception as e:
            log.warning("[contest] radio restore failed: %s", e)

    # ------------------------------------------------------------------ commands (slash only)

    contest = app_commands.Group(
        name="contest",
        description="Anonymous song contests. Use a subcommand: add, play, results, …",
        guild_only=True,
    )

    @contest.command(name="help", description="How contests work")
    async def contest_help(self, interaction: discord.Interaction):
        ctx = await self._ctx(interaction)
        embed = discord.Embed(
            title="Anonymous Song Contests",
            description=(
                "Submit songs anonymously, play them back without revealing who made "
                "them, rank every song except your own, then reveal the winner."
            ),
            color=EMBED_COLOR_INFO,
        )
        embed.add_field(
            name="Anyone",
            value=(
                "`/contest add` — paste the Suno URL and upload the MP3 (required the first time; "
                "one entry per artist; regular members get one entry, admins can add several / "
                "on others' behalf; your link is never shown publicly). "
                "When more than one contest is open, pass the contest name\n"
                "`/contest play` — host a listening party (plays all entries, then opens ranking); "
                "repeatable. Pass the contest name when more than one is open\n"
                "`/contest status` — show one contest, or every open contest"
            ),
            inline=False,
        )
        embed.add_field(
            name="Admins",
            value=(
                "`/contest new` — start a contest. Any number can be open when each has a name\n"
                "`/contest test` — stage a test contest from radio songs. It can sit beside the real ones\n"
                "`/contest close` — stop accepting new entries (contest stays open)\n"
                "`/contest deadline` — set/clear an auto-close time (UTC)\n"
                "`/contest name` — name or rename a contest\n"
                "`/contest entries` — privately list the submitted entries\n"
                "`/contest submitters` — list the entered artists (no songs/links)\n"
                "`/contest results` — reveal entries and announce the winner (run any time)\n"
                "`/contest cancel` — cancel one contest. Pass its name when more than one is open"
            ),
            inline=False,
        )
        await self._reply(ctx, embed=embed, ephemeral=True)

    @contest.command(name="add", description="Add a Suno song to the contest (anonymous)")
    @app_commands.describe(
        url="A Suno song URL (e.g. https://suno.com/song/...)",
        file="MP3 of this Suno song (required the first time; Discord file picker)",
        contest=_CONTEST_OPTION,
    )
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    async def contest_add(
        self,
        interaction: discord.Interaction,
        url: str,
        file: discord.Attachment | None = None,
        contest: str = "",
    ):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Server only",
                    description="Contests can only be used in a server.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        if not (url or "").strip():
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Missing URL",
                    description=(
                        "Use `/contest add` with a Suno song URL and an MP3 upload "
                        "(required the first time that song is not already in `songs/`)."
                    ),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        gid = ctx.guild.id
        picked = resolve_active_contest(guild_id=gid, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]

        # Defer early — canonicalization / MP3 download may take a beat.
        if not interaction.response.is_done():
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
            except Exception as e:
                log.debug("[contest] add defer failed: %s", e)

        if contest_row and not submissions_are_open(contest_row):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Submissions closed",
                    description=_submissions_closed_message(contest_row),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        canonical_url, song_id = await self._canonicalize_suno(url)
        if not canonical_url or not song_id:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Suno only",
                    description=(
                        "Only Suno song URLs are supported.\n"
                        "Example: `https://suno.com/song/<id>` or `https://suno.com/s/<short>`."
                    ),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        from src.utils.song_cache import SongCacheError, ensure_suno_mp3

        try:
            await ensure_suno_mp3(song_id, file, command_hint="/contest add")
        except SongCacheError as e:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="MP3 required",
                    description=str(e),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        # Lazily create the contest on first submission.
        if contest_row is None:
            contest_id = create_contest(guild_id=gid, created_by=ctx.author.id)
        else:
            contest_id = contest_row["id"]

        is_admin = self._is_admin(ctx.author)

        # Resolve metadata now (title/artist) so we can dedup by artist and show
        # titles before playback. Best-effort — falls back gracefully if it fails.
        title = artist = cover = None
        try:
            loop = asyncio.get_event_loop()
            song = await loop.run_in_executor(None, extract_song_info, canonical_url)
            if song:
                title = song.get("title")
                artist = song.get("artist") or song.get("author")
                cover = song.get("thumbnail") or song.get("image_url")
        except Exception as e:
            log.debug("[contest] add metadata resolve failed: %s", e)

        # Exact-song dedup (applies to everyone): the same song can't be entered twice.
        owner = get_entry_owner(contest_id=contest_id, song_id=song_id)
        if owner is not None:
            if not is_admin and str(owner) == str(ctx.author.id):
                title_txt, desc_txt = ("Already your entry", "That song is already your current entry in this contest.")
            else:
                title_txt, desc_txt = ("Already entered", "That exact song is already an entry in this contest.")
            await self._reply(
                ctx,
                embed=discord.Embed(title=title_txt, description=desc_txt, color=EMBED_COLOR_INFO),
                ephemeral=True,
            )
            return

        # Duplicate check is by ARTIST (not by submitter).
        artist_entry = get_entry_by_artist(contest_id=contest_id, artist=artist) if artist else None
        target_entry_id: int | None = None

        if is_admin:
            # Admins can add many entries (e.g. on someone's behalf or for testing).
            # Uniqueness is per-artist: another song by an already-entered artist
            # replaces that artist's entry.
            if artist_entry:
                replace_user_entry(entry_id=artist_entry["id"], url=canonical_url, song_id=song_id)
                target_entry_id = artist_entry["id"]
                action = "replaced"
            else:
                target_entry_id = add_contest_entry(
                    contest_id=contest_id,
                    url=canonical_url,
                    song_id=song_id,
                    submitted_by=ctx.author.id,
                    submitted_by_name=str(ctx.author),
                )
                action = "added"
        else:
            # Regular users: can't take an artist someone else already entered.
            if artist_entry and str(artist_entry.get("submitted_by")) != str(ctx.author.id):
                await self._reply(
                    ctx,
                    embed=discord.Embed(
                        title="Artist already entered",
                        description="A song by that artist is already in this contest.",
                        color=EMBED_COLOR_INFO,
                    ),
                    ephemeral=True,
                )
                return
            # One entry per user: a new submission replaces their previous one.
            existing = get_user_entry(contest_id=contest_id, submitted_by=ctx.author.id)
            if existing:
                replace_user_entry(entry_id=existing["id"], url=canonical_url, song_id=song_id)
                target_entry_id = existing["id"]
                action = "replaced"
            else:
                target_entry_id = add_contest_entry(
                    contest_id=contest_id,
                    url=canonical_url,
                    song_id=song_id,
                    submitted_by=ctx.author.id,
                    submitted_by_name=str(ctx.author),
                )
                action = "added"

        # Store the resolved metadata on the entry (replace_user_entry clears it).
        if target_entry_id is not None:
            update_entry_metadata(entry_id=target_entry_id, title=title, artist=artist, cover_url=cover)
            # Pre-generate the blurred "?" thumbnail now (cached on disk, keyed by
            # song id) so the first listening party plays back instantly instead of
            # rendering covers mid-party. Best-effort — never blocks the submission.
            if cover:
                try:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(
                        None,
                        lambda: cimg.make_mystery_cover(cover_url=cover, song_id=song_id),
                    )
                except Exception as e:
                    log.debug("[contest] pre-generate mystery cover failed: %s", e)

        total = count_entries(contest_id=contest_id)

        verb = "updated" if action == "replaced" else "added"

        # Never echo the link — keep submissions anonymous (ephemeral slash reply).
        artist_label = f" by **{escape_markdown(artist)}**" if artist else ""
        if action == "replaced":
            if is_admin:
                desc = f"Updated the existing entry{artist_label} with this song. **{total}** entries total."
            else:
                desc = f"Your entry was updated to your new song. **{total}** entries total."
        else:
            if is_admin:
                desc = f"Added the song{artist_label} to the contest. There are now **{total}** entries."
            else:
                desc = f"Your song is in the contest. There are now **{total}** entries."
        embed = discord.Embed(
            title=f"Entry {verb}",
            description=desc,
            color=EMBED_COLOR_OK,
        )
        await self._reply(ctx, embed=embed, ephemeral=True)

        log.info("[contest] guild=%s entry %s (song_id=%s, total=%s)", gid, action, song_id, total)

    @contest.command(name="status", description="Show contest status")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    async def contest_status(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if not (contest or "").strip():
            open_contests = list_active_contests(guild_id=ctx.guild.id)
            if len(open_contests) > 1:
                lines = []
                for row in open_contests:
                    total = count_entries(contest_id=row["id"])
                    label = {
                        "collecting": "Collecting submissions",
                        "submissions_closed": "Submissions closed",
                        "playing": "Playing entries",
                        "voting": "Ranking open",
                    }.get(row["status"], row["status"])
                    name = (row.get("name") or "").strip() or "Unnamed"
                    lines.append(f"**{escape_markdown(name)}** — {label}, {total} entries")
                await self._reply(
                    ctx,
                    embed=discord.Embed(
                        title="Contests open",
                        description="\n".join(lines),
                        color=EMBED_COLOR_INFO,
                    ),
                    ephemeral=True,
                )
                return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running. Add a song with `/contest add` (Suno URL + MP3) to start one.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return
        total = count_entries(contest_id=contest_row["id"])
        status_label = {
            "collecting": "Collecting submissions",
            "submissions_closed": "Submissions closed",
            "playing": "Playing entries",
            "voting": "Ranking open",
        }.get(contest_row["status"], contest_row["status"])
        lines = [f"**State:** {status_label}", f"**Entries:** {total}"]
        if contest_row.get("submissions_close_at"):
            lines.append(f"**Deadline:** {_format_deadline(contest_row['submissions_close_at'])}")
        embed = discord.Embed(
            title="Contest status",
            description="\n".join(lines),
            color=EMBED_COLOR_INFO,
        )
        if contest_row.get("name"):
            embed.set_author(name=contest_row["name"])
        await self._reply(ctx, embed=embed, ephemeral=True)

    @contest.command(name="entries", description="List the contest entries privately (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_entries(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        # Admin-only + ephemeral so listing entries never breaks anonymity in chat.
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return

        entries = get_contest_entries(contest_id=contest_row["id"], ordered=True)
        if not entries:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No entries yet",
                    description="Nobody has submitted a song yet.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return

        lines = []
        for i, e in enumerate(entries, start=1):
            label = cimg.entry_label(e["entry_no"]) if e.get("entry_no") else i
            title = e.get("title") or "(resolves when you run /contest play)"
            submitter = e.get("submitted_by_name") or (f"<@{e['submitted_by']}>" if e.get("submitted_by") else "Unknown")
            url = e.get("url") or ""
            line = f"**{label}.** {escape_markdown(title)} — by {escape_markdown(str(submitter))}"
            if url:
                line += f"\n   {url}"
            lines.append(line)

        embed = discord.Embed(
            title=f"Contest entries ({len(entries)})",
            description="\n".join(lines)[:4000],
            color=EMBED_COLOR_INFO,
        )
        embed.set_footer(text="Links shown for verification")
        if contest_row.get("name"):
            embed.set_author(name=contest_row["name"])
        await self._reply(ctx, embed=embed, ephemeral=True)

    @contest.command(name="submitters", description="List who has submitted — no song titles or links (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_submitters(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running.",
                    color=EMBED_COLOR_INFO,
                ),
            )
            return

        entries = get_contest_entries(contest_id=contest_row["id"], ordered=True)
        if not entries:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No entries yet",
                    description="Nobody has submitted a song yet.",
                    color=EMBED_COLOR_INFO,
                ),
            )
            return

        # List the ARTISTS (not the submitting user) so admins entering songs on
        # someone's behalf still see the right names to match sign-ups against.
        artists: list[str] = []
        seen: set[str] = set()
        unresolved = 0
        for e in entries:
            artist = (e.get("artist") or "").strip()
            if not artist:
                unresolved += 1
                continue
            key = artist.lower()
            if key in seen:
                continue
            seen.add(key)
            artists.append(artist)

        artists.sort(key=str.lower)
        lines = [f"• {escape_markdown(a)}" for a in artists]
        if unresolved:
            lines.append(
                f"• *{unresolved} entr{'y' if unresolved == 1 else 'ies'} not resolved yet "
                "— run `/contest play` or re-add to resolve the artist*"
            )
        if not lines:
            lines.append("*No artists resolved yet — run `/contest play` to resolve them.*")

        embed = discord.Embed(
            title=f"Contest artists ({len(artists)})",
            description="\n".join(lines)[:4000],
            color=EMBED_COLOR_INFO,
        )
        if contest_row.get("name"):
            embed.set_author(name=contest_row["name"])
        await self._reply(ctx, embed=embed)

    @contest.command(name="new", description="Start a contest. Any number can be open if each is named")
    @app_commands.describe(name="Name for the contest. Required when another is already open")
    @app_commands.default_permissions(manage_guild=True)
    async def contest_new(self, interaction: discord.Interaction, name: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        open_contests = list_active_contests(guild_id=ctx.guild.id)
        clean = name.strip()
        if open_contests:
            if any(not (c.get("name") or "").strip() for c in open_contests):
                await self._reply(
                    ctx,
                    embed=discord.Embed(
                        title="Name the open contest first",
                        description=(
                            "Every open contest needs a name before another one starts. "
                            "Run `/contest name` on the unnamed one, then start the new one with a name."
                        ),
                        color=EMBED_COLOR_ERR,
                    ),
                    ephemeral=True,
                )
                return
            if not clean:
                await self._reply(
                    ctx,
                    embed=discord.Embed(
                        title="Name the new contest",
                        description=(
                            f"{self._open_contest_names(open_contests)} "
                            f"{'is' if len(open_contests) == 1 else 'are'} already open. "
                            "Pass a different name for the new contest."
                        ),
                        color=EMBED_COLOR_ERR,
                    ),
                    ephemeral=True,
                )
                return
            if self._name_taken(open_contests, clean):
                await self._reply(
                    ctx,
                    embed=discord.Embed(
                        title="Name already in use",
                        description="An open contest already has that name.",
                        color=EMBED_COLOR_ERR,
                    ),
                    ephemeral=True,
                )
                return
            contest_id = create_contest(guild_id=ctx.guild.id, name=clean, created_by=ctx.author.id)
            embed = discord.Embed(
                title="Contest started",
                description=(
                    f"**{escape_markdown(clean)}** is open for submissions, next to "
                    f"{self._open_contest_names(open_contests)}. Pass the contest name with add, play, "
                    "and the other commands."
                ),
                color=EMBED_COLOR_OK,
            )
            embed.set_author(name=clean)
            await self._reply(ctx, embed=embed)
            log.info("[contest] guild=%s contest %s started alongside %s", ctx.guild.id, contest_id, len(open_contests))
            return

        contest_id = create_contest(guild_id=ctx.guild.id, name=(clean or None), created_by=ctx.author.id)
        embed = discord.Embed(
            title="New contest started",
            description=(
                "Submissions are open. Anyone can add a song with `/contest add` (Suno URL + MP3). "
                "Give it a name if you want more than one contest open at the same time."
            ),
            color=EMBED_COLOR_OK,
        )
        if clean:
            embed.set_author(name=clean)
        await self._reply(ctx, embed=embed)
        log.info("[contest] guild=%s new contest %s", ctx.guild.id, contest_id)

    @contest.command(name="test", description="Stage a test contest from radio songs and open ranking (admin)")
    @app_commands.describe(count="How many songs to enter (2–25, default 6)")
    @app_commands.default_permissions(manage_guild=True)
    async def contest_test(
        self,
        interaction: discord.Interaction,
        count: app_commands.Range[int, 2, 25] = 6,
    ):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return

        gid = ctx.guild.id
        open_contests = list_active_contests(guild_id=gid)
        if gid in self._playing or any(c.get("status") == "playing" for c in open_contests):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Party in progress",
                    description="A listening party is playing right now. Let it finish before staging a test.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return
        test_open = next(
            (
                c for c in open_contests
                if (c.get("name") or "").strip().lower() == TEST_CONTEST_NAME.lower()
            ),
            None,
        )
        others = [c for c in open_contests if test_open is None or c["id"] != test_open["id"]]
        if test_open is None and any(not (c.get("name") or "").strip() for c in others):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Name the open contest first",
                    description=(
                        "A test contest can sit beside the open one once that one has a name. "
                        "Run `/contest name`, then `/contest test`."
                    ),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        from src.utils.song_cache import list_cached_uuids

        wanted = int(count)
        picked = sample_radio_tracks(
            track_ids=list_cached_uuids(),
            guild_id=gid,
            limit=wanted,
        )
        if len(picked) < TEST_CONTEST_MIN:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Not enough songs",
                    description=(
                        "Need at least 2 radio songs that already have a saved MP3. "
                        f"Found {len(picked)}."
                    ),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        if test_open:
            await self._delete_voting_card(ctx, test_open)
            set_contest_status(contest_id=test_open["id"], status="closed")
        contest_id = create_contest(
            guild_id=gid,
            name=TEST_CONTEST_NAME,
            created_by=ctx.author.id,
        )
        invoker_id = str(ctx.author.id)
        for index, track in enumerate(picked):
            song_id = track["track_id"]
            if index == 0:
                submitted_by, submitted_by_name = invoker_id, str(ctx.author)
            else:
                submitted_by, submitted_by_name = f"test:{song_id}", "Test entry"
            entry_id = add_contest_entry(
                contest_id=contest_id,
                url=track["source_url"],
                song_id=song_id,
                submitted_by=submitted_by,
                submitted_by_name=submitted_by_name,
            )
            update_entry_metadata(
                entry_id=entry_id,
                title=track.get("title"),
                artist=track.get("artist"),
                cover_url=track.get("cover_url"),
            )
        assign_entry_numbers(contest_id=contest_id)
        set_contest_status(contest_id=contest_id, status="voting")

        mine = next(
            (
                e
                for e in get_contest_entries(contest_id=contest_id, ordered=True)
                if str(e.get("submitted_by") or "") == invoker_id
            ),
            None,
        )
        yours = ""
        if mine:
            letter = cimg.entry_label(mine["entry_no"]) if mine.get("entry_no") else "?"
            title = escape_markdown(mine.get("title") or "Untitled")
            yours = f"\nYour song is **Entry {letter}** ({title}), so your ballot leaves it off."
        short = ""
        if len(picked) < wanted:
            short = f" Only {len(picked)} saved songs were available."
        beside = ""
        if others:
            verb = "stays" if len(others) == 1 else "stay"
            beside = f" {self._open_contest_names(others)} {verb} open."
        await self._reply(
            ctx,
            embed=discord.Embed(
                title="Test contest staged",
                description=(
                    f"Entered **{len(picked)}** radio songs and opened ranking.{short}{yours}{beside}\n"
                    "Run `/contest test` again to restage. `/contest play` plays these songs. "
                    "`/contest results` reveals the winner."
                ),
                color=EMBED_COLOR_OK,
            ),
            ephemeral=True,
        )
        await self._post_voting_card(ctx, contest_id)
        log.info("[contest] guild=%s staged test contest %s (%s songs)", gid, contest_id, len(picked))

    @contest.command(name="name", description="Name or rename a contest (admin)")
    @app_commands.describe(
        name="The new name (leave empty to clear it, when only one contest is open)",
        contest=_CONTEST_OPTION,
    )
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_name(self, interaction: discord.Interaction, name: str = "", contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running. Start one with `/contest new` or `/contest add`.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return
        clean = name.strip()
        if clean and self._name_taken(picked["contests"], clean, except_id=contest_row["id"]):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Name already in use",
                    description="Another open contest already has that name.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return
        if not clean and any(c["id"] != contest_row["id"] for c in picked["contests"]):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Name required",
                    description="Every open contest needs a name.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return
        set_contest_name(contest_id=contest_row["id"], name=clean or None)
        if clean:
            embed = discord.Embed(
                title="Contest renamed",
                description=(
                    f"This contest is now called **{escape_markdown(clean)}**. "
                    "It'll show on the ranking and results cards (and any new listening parties)."
                ),
                color=EMBED_COLOR_OK,
            )
            embed.set_author(name=clean)
        else:
            embed = discord.Embed(
                title="Contest name cleared",
                description=f"The cards will show **{escape_markdown(cimg.CONTEST_LABEL)}** again.",
                color=EMBED_COLOR_OK,
            )
        await self._reply(ctx, embed=embed)
        log.info("[contest] guild=%s renamed contest %s to %r", ctx.guild.id, contest_row["id"], clean)

    @contest.command(name="close", description="Close submissions now (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_close_submissions(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return
        if not submissions_are_open(contest_row):
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Already closed",
                    description="Submissions are already closed for this contest.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return
        close_contest_submissions(contest_id=contest_row["id"])
        total = count_entries(contest_id=contest_row["id"])
        embed = discord.Embed(
            title="Submissions closed",
            description=(
                f"Nobody can add more songs. **{total}** entries are locked in.\n"
                "Run `/contest play` when you're ready for a listening party."
            ),
            color=EMBED_COLOR_OK,
        )
        if contest_row.get("name"):
            embed.set_author(name=contest_row["name"])
        await self._reply(ctx, embed=embed)
        log.info("[contest] guild=%s closed submissions on contest %s", ctx.guild.id, contest_row["id"])

    @contest.command(name="deadline", description="Set or clear the submissions deadline (admin)")
    @app_commands.describe(
        when="Date/time in UTC (e.g. 2026-07-15 or 2026-07-15 18:00), or clear to remove",
        contest=_CONTEST_OPTION,
    )
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_deadline(self, interaction: discord.Interaction, when: str = "", contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No active contest",
                    description="There's no contest running.",
                    color=EMBED_COLOR_INFO,
                ),
                ephemeral=True,
            )
            return
        if contest_row["status"] != "collecting":
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Submissions already closed",
                    description="You can only set a deadline while submissions are still open.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return
        if not (when or "").strip():
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Missing deadline",
                    description=(
                        "Usage: `/contest deadline 2026-07-15 18:00`\n"
                        "Or `/contest deadline clear` to remove the deadline. Times are **UTC**."
                    ),
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        close_at, err = _parse_submission_deadline(when)
        if err:
            await self._reply(
                ctx,
                embed=discord.Embed(title="Invalid deadline", description=err, color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        set_contest_deadline(contest_id=contest_row["id"], close_at=close_at)
        if close_at is None:
            embed = discord.Embed(
                title="Deadline cleared",
                description="Submissions stay open until you run `/contest close` or start playing.",
                color=EMBED_COLOR_OK,
            )
        else:
            embed = discord.Embed(
                title="Deadline set",
                description=(
                    f"Submissions will close automatically at {_format_deadline(close_at)}.\n"
                    "You can still run `/contest close` to shut them early."
                ),
                color=EMBED_COLOR_OK,
            )
        if contest_row.get("name"):
            embed.set_author(name=contest_row["name"])
        await self._reply(ctx, embed=embed)
        log.info("[contest] guild=%s contest %s deadline=%s", ctx.guild.id, contest_row["id"], close_at)

    @contest.command(name="cancel", description="Cancel one open contest (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_cancel(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest_row = picked["contest"]
        if not contest_row:
            await self._reply(
                ctx,
                embed=discord.Embed(title="Nothing to cancel", description="No contest is running.", color=EMBED_COLOR_INFO),
                ephemeral=True,
            )
            return
        await self._delete_voting_card(ctx, contest_row)
        set_contest_status(contest_id=contest_row["id"], status="closed")
        label = (contest_row.get("name") or "").strip()
        detail = f"**{escape_markdown(label)}** has been cancelled." if label else "The contest has been cancelled."
        remaining = [c for c in picked["contests"] if c["id"] != contest_row["id"]]
        if remaining:
            detail += f" {self._open_contest_names(remaining)} stays open."
        await self._reply(
            ctx,
            embed=discord.Embed(title="Contest cancelled", description=detail, color=EMBED_COLOR_INFO),
        )
        await self._release_playback_if_idle(ctx, ctx.guild.id)
        log.info("[contest] guild=%s cancelled contest %s", ctx.guild.id, contest_row["id"])

    @contest.command(name="play", description="Host a listening party: play all entries anonymously, then open ranking (repeatable)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    async def contest_play(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return

        gid = ctx.guild.id
        picked = resolve_active_contest(guild_id=gid, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest = picked["contest"]
        if not contest:
            await self._reply(
                ctx,
                embed=discord.Embed(title="No contest", description="There's no contest to play.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        if gid in self._playing:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="Party in progress",
                    description="A listening party is already playing right now. Let it finish first.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        # Need the invoker in a voice channel.
        if not getattr(ctx.author, "voice", None) or not ctx.author.voice.channel:
            await self._reply(
                ctx,
                embed=discord.Embed(title="Join voice first", description="You must be in a voice channel to play the contest.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        contest_id = contest["id"]
        total = assign_entry_numbers(contest_id=contest_id)
        if total == 0:
            await self._reply(
                ctx,
                embed=discord.Embed(
                    title="No entries",
                    description="Add some songs with `/contest add` (Suno URL + MP3) first.",
                    color=EMBED_COLOR_ERR,
                ),
                ephemeral=True,
            )
            return

        if not interaction.response.is_done():
            try:
                await interaction.response.defer(thinking=True)
            except Exception as e:
                log.debug("[contest] play defer failed: %s", e)

        # Connect / take over voice.
        vc = ctx.voice_client
        try:
            if not vc:
                vc = await ctx.author.voice.channel.connect()
            elif vc.channel.id != ctx.author.voice.channel.id:
                await vc.move_to(ctx.author.voice.channel)
        except Exception as e:
            await self._reply(
                ctx,
                embed=discord.Embed(title="Voice error", description=f"Could not connect to voice: {e}", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        self._playing.add(gid)
        try:
            # Take control away from the radio for the duration of the party.
            # IMPORTANT: flag the contest as active BEFORE stopping the radio.
            # Stopping the voice client fires the music cog's `after_playing`
            # callback, which would otherwise immediately start the next radio
            # song — and then our `vc.play()` below fails with "Already playing
            # audio". The active flag makes that callback back off.
            self.active_contests[gid] = True
            set_contest_status(contest_id=contest_id, status="playing")

            music_cog = self._get_music_cog()
            if music_cog:
                try:
                    if hasattr(music_cog, "_cancel_autofill_task"):
                        music_cog._cancel_autofill_task(gid)
                    if hasattr(music_cog, "_clear_now_playing_if_guild"):
                        music_cog._clear_now_playing_if_guild(gid)
                except Exception as e:
                    log.debug("[contest] could not pause radio: %s", e)

            if vc.is_playing() or vc.is_paused():
                vc.stop()
            # Wait for the voice client to actually free up before we start playing.
            await self._wait_until_idle(vc)

            start_embed = discord.Embed(
                title="🎧 Listening party starting",
                description=(
                    f"Playing **{total}** entries anonymously. Ranking opens at the end — "
                    "and you can run `/contest play` again later for another listening party. "
                    "Run `/contest results` whenever you're ready to reveal the winner."
                ),
                color=EMBED_COLOR_PLAYING,
            )
            start_embed.set_author(name=cimg.contest_label(contest))
            start_files: list = []
            self._attach(start_embed, cimg.resolve_poster(contest), start_files, name="contest_poster")
            await self._reply(ctx, embed=start_embed, **self._files_kwargs(start_files))

            await self._play_entries(ctx, contest_id)
        except Exception as e:
            log.exception("[contest] playback crashed: %s", e)
            try:
                await ctx.channel.send(
                    embed=discord.Embed(title="Contest error", description=f"Playback failed: {e}", color=EMBED_COLOR_ERR)
                )
            except Exception:
                pass
        finally:
            # Party over: release the radio (but keep the contest open for voting
            # and possible future parties — only `results`/`cancel` close it).
            self.active_contests.pop(gid, None)
            self._playing.discard(gid)
            await self._restore_radio(ctx)

    async def _play_entries(self, ctx: commands.Context, contest_id: int) -> None:
        gid = ctx.guild.id
        contest = get_contest(contest_id=contest_id)
        label = cimg.contest_label(contest)
        entries = get_contest_entries(contest_id=contest_id, ordered=True)
        total = len(entries)
        loop = asyncio.get_event_loop()

        for entry in entries:
            if not self.is_contest_active(gid):
                log.info("[contest] guild=%s playback aborted", gid)
                return
            vc = ctx.voice_client
            if not vc or not vc.is_connected():
                log.warning("[contest] guild=%s lost voice during playback", gid)
                self.active_contests.pop(gid, None)
                return

            # Resolve metadata + a playable URL (network call -> executor).
            song = None
            try:
                song = await loop.run_in_executor(None, extract_song_info, entry["url"])
            except Exception as e:
                log.warning("[contest] resolve failed for entry %s: %s", entry["id"], e)

            if song:
                update_entry_metadata(
                    entry_id=entry["id"],
                    title=song.get("title"),
                    artist=song.get("artist") or song.get("author"),
                    cover_url=song.get("thumbnail") or song.get("image_url"),
                )

            from src.utils.song_cache import cached_path_str, extract_uuid

            audio_url = None
            song_id = (entry.get("song_id") or "").strip() or None
            if not song_id:
                song_id = extract_uuid(entry.get("url") or "")
            if song_id:
                audio_url = cached_path_str(song_id)
            if not audio_url:
                log.warning("[contest] no local cache for entry %s, skipping", entry["id"])
                skip_embed = discord.Embed(
                    title="Entry skipped",
                    description="(This entry could not be played.)",
                    color=cimg.entry_color(entry["entry_no"]),
                )
                skip_embed.set_author(name=f"🎵 Entry {cimg.entry_label(entry['entry_no'])}")
                skip_embed.set_footer(text=f"{entry['entry_no']} out of {total} entries")
                skip_embed.timestamp = discord.utils.utcnow()
                skip_files: list = []
                self._attach(skip_embed, cimg.get_width_spacer(), skip_files, name="spacer")
                await ctx.channel.send(embed=skip_embed, **self._files_kwargs(skip_files))
                continue

            title = (song or {}).get("title") or entry.get("title") or "Untitled"
            done = asyncio.Event()

            def _after(err, _done=done):
                if err:
                    log.error("[contest] play error: %s", err)
                try:
                    loop.call_soon_threadsafe(_done.set)
                except Exception:
                    pass

            # Make sure the voice client is free before playing (guards against a
            # lingering stream from the previous entry or the radio).
            if vc.is_playing() or vc.is_paused():
                vc.stop()
                await self._wait_until_idle(vc)

            ffmpeg_opts = self._ffmpeg_options(audio_url)
            try:
                source = discord.FFmpegPCMAudio(audio_url, **ffmpeg_opts)
                source = discord.PCMVolumeTransformer(source, volume=1.0)
                vc.play(source, after=_after)
            except Exception as e:
                log.error("[contest] failed to start entry %s: %s", entry["id"], e)
                continue

            # Anonymous now-playing card, styled like the radio's Now Playing card:
            # a big song title, an anonymized "by <alias>", Duration + Contest columns,
            # and a "# out of # entries" footer. No real artist, link, or submitter.
            letter = cimg.entry_label(entry["entry_no"])
            np_embed = discord.Embed(
                title=f"🎵 Now Playing · Entry {letter}",
                description=f"**{escape_markdown(title)}**",
                color=cimg.entry_color(entry["entry_no"]),
            )
            dur = cimg.format_duration((song or {}).get("duration"))
            np_embed.add_field(name="Duration", value=dur or "—", inline=True)
            np_embed.add_field(name="Contest", value=label, inline=True)
            np_embed.set_footer(text=f"{entry['entry_no']} out of {total} entries")
            np_embed.timestamp = discord.utils.utcnow()

            cover_url = (
                (song or {}).get("thumbnail")
                or (song or {}).get("image_url")
                or entry.get("cover_url")
            )
            thumb_path = None
            if cover_url:
                try:
                    thumb_path = await loop.run_in_executor(
                        None,
                        lambda: cimg.make_mystery_cover(
                            cover_url=cover_url, song_id=entry.get("song_id")
                        ),
                    )
                except Exception as e:
                    log.debug("[contest] mystery cover failed for entry %s: %s", entry["id"], e)
            if not thumb_path:
                thumb_path = cimg.resolve_entry_thumb(contest)

            np_files: list = []
            self._attach(np_embed, thumb_path, np_files, name=f"entry_{entry['entry_no']}", as_thumbnail=True)
            # Transparent strip so every entry card is the same width.
            self._attach(np_embed, cimg.get_width_spacer(), np_files, name="spacer")
            await ctx.channel.send(embed=np_embed, **self._files_kwargs(np_files))

            # Wait for the song to finish (with a generous safety timeout based
            # on duration so a stuck stream can't hang the whole contest).
            duration = (song or {}).get("duration")
            try:
                timeout = float(duration) + 30 if duration else None
            except (TypeError, ValueError):
                timeout = None
            try:
                await asyncio.wait_for(done.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                log.warning("[contest] entry %s exceeded timeout, advancing", entry["id"])
                try:
                    if vc.is_playing():
                        vc.stop()
                except Exception:
                    pass

        if not self.is_contest_active(gid):
            return

        set_contest_status(contest_id=contest_id, status="voting")
        await self._post_voting_card(ctx, contest_id)

    async def _post_voting_card(self, ctx: commands.Context, contest_id: int) -> None:
        contest = get_contest(contest_id=contest_id)
        label = cimg.contest_label(contest)
        entries = get_contest_entries(contest_id=contest_id, ordered=True)
        lines = []
        for e in entries:
            title = (e.get("title") or "Untitled")[:80]
            lines.append(f"- **Entry {cimg.entry_label(e['entry_no'])}**: {escape_markdown(title)}")
        embed = discord.Embed(
            title="🗳️ Ranking is open!",
            description=(
                "Press **Rank the songs** below and order every entry except yours, "
                "from most liked to least. 1st is gold, 2nd is silver, 3rd is bronze, "
                "and last place is still worth 1 point. Reopen it any time to rank again "
                "before results.\n\n"
                + "\n".join(lines)
            ),
            color=EMBED_COLOR_GOLD,
        )
        embed.set_author(name=label)
        try:
            _ballots_now = tally_votes(contest_id=contest_id)["ballots"]
        except Exception:
            _ballots_now = 0
        embed.set_footer(text=ranking_footer(label, int(_ballots_now)))
        vote_files: list = []
        self._attach(embed, cimg.resolve_poster(contest), vote_files, name="contest_poster", as_thumbnail=True)
        # No main image on the voting card — it gets stripped the moment someone
        # votes (the card edits to update the tally, which drops attachments).
        # A transparent spacer keeps the card width consistent.
        self._attach(embed, cimg.get_width_spacer(), vote_files, name="spacer")
        view = ContestVoteView(contest_id=contest_id, entries=entries, label=label)
        msg = await ctx.channel.send(embed=embed, view=view, **self._files_kwargs(vote_files))
        try:
            set_contest_voting_message(contest_id=contest_id, channel_id=msg.channel.id, message_id=msg.id)
        except Exception as e:
            log.debug("[contest] could not store voting message id: %s", e)

    @contest.command(name="vote", description="(Re)post the ranking card (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_vote(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return
        picked = resolve_active_contest(guild_id=ctx.guild.id, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest = picked["contest"]
        if not contest:
            await self._reply(
                ctx,
                embed=discord.Embed(title="No contest", description="There's no contest running.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return
        if count_entries(contest_id=contest["id"]) == 0:
            await self._reply(
                ctx,
                embed=discord.Embed(title="No entries", description="There are no entries to rank.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return
        # Make sure entries are numbered even if play was skipped.
        assign_entry_numbers(contest_id=contest["id"])
        set_contest_status(contest_id=contest["id"], status="voting")
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message("Ranking card posted.", ephemeral=True)
        await self._post_voting_card(ctx, contest["id"])

    @contest.command(name="results", description="Reveal entries and announce the winner (admin)")
    @app_commands.describe(contest=_CONTEST_OPTION)
    @app_commands.autocomplete(contest=_autocomplete_contest_name)
    @app_commands.default_permissions(manage_guild=True)
    async def contest_results(self, interaction: discord.Interaction, contest: str = ""):
        ctx = await self._ctx(interaction)
        if ctx.guild is None:
            return
        if await self._deny_if_not_admin(ctx):
            return

        gid = ctx.guild.id
        picked = resolve_active_contest(guild_id=gid, name=contest)
        choice_err = self._contest_choice_error(picked, contest)
        if choice_err:
            await self._reply_contest_choice(ctx, choice_err)
            return
        contest = picked["contest"]
        if not contest:
            await self._reply(
                ctx,
                embed=discord.Embed(title="No contest", description="There's no contest to finish.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        contest_id = contest["id"]
        entries = get_contest_entries(contest_id=contest_id, ordered=True)
        if not entries:
            await self._reply(
                ctx,
                embed=discord.Embed(title="No entries", description="This contest had no entries.", color=EMBED_COLOR_ERR),
                ephemeral=True,
            )
            return

        totals = tally_votes(contest_id=contest_id)
        by_entry = totals["by_entry"]
        medal_counts = totals["medals"]
        ballots = int(totals["ballots"])

        # Acknowledge slash so we can post the public reveal afterwards.
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            try:
                await ctx.interaction.response.send_message("Posting results…", ephemeral=True)
            except Exception:
                pass

        max_points = max((by_entry.get(e["id"], 0) for e in entries), default=0)
        winners = [e for e in entries if by_entry.get(e["id"], 0) == max_points and max_points > 0]

        # Headline (winner / tie / no-winner) shown as an H2 at the top of the card.
        if not winners:
            headline_title = "🏁 Contest Over — no rankings were cast"
            color = EMBED_COLOR_INFO
        elif len(winners) == 1:
            headline_title = "🏆 We have a winner!"
            color = EMBED_COLOR_GOLD
        else:
            headline_title = "🏆 It's a tie!"
            color = EMBED_COLOR_GOLD

        # Highest points first. Songs with the same total share a finishing medal,
        # so a tie is not split into a sole 1st and 2nd.
        ranked = sorted(entries, key=lambda e: (-by_entry.get(e["id"], 0), e.get("entry_no") or 0))
        finish_icons = ["🥇", "🥈", "🥉"]
        point_groups: list[int] = []
        for e in ranked:
            pts = by_entry.get(e["id"], 0)
            if pts > 0 and pts not in point_groups:
                point_groups.append(pts)
        result_lines = []
        for e in ranked:
            points = by_entry.get(e["id"], 0)
            letter = _entry_letter(e)
            title = e.get("title") or "Untitled"
            artist = e.get("artist") or "Unknown"
            url = e.get("url") or ""
            link = f"[{escape_markdown(title)}]({url})" if url else f"**{escape_markdown(title)}**"
            icon = ""
            if points > 0:
                group = point_groups.index(points)
                if group < len(finish_icons):
                    icon = f"{finish_icons[group]} "
            awards = medal_counts.get(e["id"], {})
            award_bits = []
            for key in ("gold", "silver", "bronze"):
                n = int(awards.get(key, 0) or 0)
                if n:
                    award_bits.append(f"{n} {key}")
            award = f" · {', '.join(award_bits)}" if award_bits else ""
            pt = "pt" if points == 1 else "pts"
            result_lines.append(
                f"- {icon}**Entry {letter}**: {link} by {escape_markdown(artist)} "
                f"— **{points}** {pt}{award}"
            )

        description = "\n".join(result_lines)
        if len(description) > 4096:
            description = description[:4093] + "…"

        results = discord.Embed(title=headline_title, description=description, color=color)
        results.set_footer(text=ranking_footer(cimg.contest_label(contest), ballots))

        results_files: list = []
        # Thumbnail: the winner's real cover on a clean win, else the contest poster.
        poster_as_thumb = False
        if len(winners) == 1 and winners[0].get("cover_url"):
            results.set_thumbnail(url=winners[0]["cover_url"])
        else:
            before = len(results_files)
            self._attach(results, cimg.resolve_poster(contest), results_files, name="contest_poster", as_thumbnail=True)
            poster_as_thumb = len(results_files) > before

        # Main image: celebration GIF on a winner/tie, else the poster, else a
        # transparent spacer so the card still matches the others' width.
        if winners:
            self._attach(results, cimg.resolve_winner_gif(contest), results_files, name="winner")
        if getattr(results.image, "url", None) is None and not poster_as_thumb:
            self._attach(results, cimg.resolve_poster(contest), results_files, name="poster_img")
        if getattr(results.image, "url", None) is None:
            self._attach(results, cimg.get_width_spacer(), results_files, name="spacer")

        await ctx.channel.send(embed=results, **self._files_kwargs(results_files))

        set_contest_status(contest_id=contest_id, status="closed")
        await self._release_playback_if_idle(ctx, gid)
        log.info("[contest] guild=%s results posted (ballots=%s, winners=%s)", gid, ballots, len(winners))

    # ------------------------------------------------------------------ audio

    @staticmethod
    async def _wait_until_idle(vc, timeout: float = 3.0) -> None:
        """Wait until the voice client is no longer playing/paused (bounded)."""
        elapsed = 0.0
        step = 0.1
        while vc and (vc.is_playing() or vc.is_paused()) and elapsed < timeout:
            await asyncio.sleep(step)
            elapsed += step

    def _ffmpeg_options(self, url: str) -> dict:
        """FFmpeg options for full-song playback. Reuses the music cog's tuned
        options when available; otherwise a safe default."""
        music_cog = self._get_music_cog()
        if music_cog and hasattr(music_cog, "_build_ffmpeg_options"):
            try:
                is_hls = ".m3u8" in url or "/hls" in url.lower()
                is_local = (
                    url.startswith("songs/")
                    or url.startswith("./songs/")
                    or (
                        not url.startswith(("http://", "https://"))
                        and os.path.isfile(url)
                    )
                )
                return music_cog._build_ffmpeg_options(is_hls=is_hls, is_local=is_local)
            except Exception as e:
                log.debug("[contest] could not reuse ffmpeg options: %s", e)
        return {
            "before_options": (
                "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
                if url.startswith(("http://", "https://"))
                else "-nostdin"
            ),
            "options": "-vn",
        }


async def setup(bot):
    await bot.add_cog(Contest(bot))
