# ---------------------------------------------------------------------------
# FILE: src/cogs/stats.py
# ---------------------------------------------------------------------------
from __future__ import annotations
import discord
from discord import app_commands
from discord.ext import commands
from typing import Literal
import datetime
from discord.utils import escape_markdown
from src.data.db import recent_plays, top_tracks
from src.data.db import get_conn
from src.ui.pagination import PaginatedView

# ===== Embed + Formatting Helpers ===========================================
EMBED_COLOR_STATS = 0xfeb236
EMBED_COLOR_ERROR   = 0x8d9db6
RANGE_TO_SECONDS = {
    "day": 24 * 3600,
    "week": 7 * 24 * 3600,
    "month": 30 * 24 * 3600,
    "year": 365 * 24 * 3600,
    "all": None,
}

def _dt_from_epoch(sec: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc)

def _title_link(title: str | None, url: str | None) -> str:
    t = escape_markdown((title or "Untitled").strip())
    u = (url or "").strip()
    if u.startswith("http"):
        return f"**[{t}]({u})**"
    return f"**{t}**"

class PaginatedHistoryView(PaginatedView):
    """
    Paginated view for play history display.
    """
    
    def __init__(
        self,
        *,
        rows: list[dict],
        timeout: float | None = 300.0,
    ):
        self.rows = rows
        super().__init__(
            total_items=len(rows),
            items_per_page=15,
            timeout=timeout,
        )
    
    def _build_embed(self) -> discord.Embed:
        """Build the embed for the current page."""
        if not self.rows:
            return discord.Embed(
                title="⏯️ Recent Plays",
                description="No history yet.",
                color=EMBED_COLOR_ERROR
            )
        
        # Calculate start and end indices for current page
        start_idx = self.current_page * self.items_per_page
        end_idx = min(start_idx + self.items_per_page, len(self.rows))
        
        lines = []
        for r in self.rows[start_idx:end_idx]:
            started = _dt_from_epoch(int(r["started_at"]))
            when = discord.utils.format_dt(started, style="R")
            artist = f"by {r['artist']}" if r.get("artist") else ""
            link = _title_link(r.get("title") or r.get("track_id"), r.get("source_url"))
            lines.append(f"- {link} {artist} at {when}")
        
        description = "\n".join(lines) if lines else "No items on this page."
        
        embed = discord.Embed(
            title="⏯️ Recent Plays",
            description=description,
            color=EMBED_COLOR_STATS
        )
        
        # Add footer with page info
        if self.total_pages > 1:
            embed.set_footer(
                text=f"Page {self.current_page + 1} of {self.total_pages} • "
                     f"Showing items {start_idx + 1}-{end_idx} of {len(self.rows)}"
            )
        else:
            embed.set_footer(text=f"Total: {len(self.rows)} item{'s' if len(self.rows) != 1 else ''}")
        
        return embed


class PaginatedTopView(PaginatedView):
    """
    Paginated view for top tracks display.
    """
    
    def __init__(
        self,
        *,
        rows: list[dict],
        range_label: str,
        timeout: float | None = 300.0,
    ):
        self.rows = rows
        self.range_label = range_label
        super().__init__(
            total_items=len(rows),
            items_per_page=15,
            timeout=timeout,
        )
    
    def _build_embed(self) -> discord.Embed:
        """Build the embed for the current page."""
        if not self.rows:
            return discord.Embed(
                title=f"✨ Top Tracks ({self.range_label})",
                description="No plays in that range.",
                color=EMBED_COLOR_ERROR
            )
        
        # Calculate start and end indices for current page
        start_idx = self.current_page * self.items_per_page
        end_idx = min(start_idx + self.items_per_page, len(self.rows))
        
        lines = []
        for i, r in enumerate(self.rows[start_idx:end_idx], start=start_idx + 1):
            artist = f"{r['artist']}" if r.get("artist") else ""
            link = _title_link(r.get("title") or r.get("track_id"), r.get("source_url"))
            plays = r["plays"]
            lines.append(f"{i}. **{link}** by {artist} *({plays} plays)*")
        
        description = "\n".join(lines) if lines else "No items on this page."
        
        embed = discord.Embed(
            title=f"✨ Top Tracks ({self.range_label})",
            description=description,
            color=EMBED_COLOR_STATS
        )
        
        # Add footer with page info
        if self.total_pages > 1:
            embed.set_footer(
                text=f"Page {self.current_page + 1} of {self.total_pages} • "
                     f"Showing items {start_idx + 1}-{end_idx} of {len(self.rows)}"
            )
        else:
            embed.set_footer(text=f"Total: {len(self.rows)} item{'s' if len(self.rows) != 1 else ''}")
        
        return embed


class Stats(commands.Cog):
    """History and Top commands for Suno Radio."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def _prune_orphan_tracks(self) -> int:
        """Delete tracks that have no remaining plays AND no likes. Returns rows deleted."""
        conn = get_conn()
        cur = conn.execute("""
            DELETE FROM tracks
            WHERE id NOT IN (SELECT DISTINCT track_id FROM plays)
              AND id NOT IN (SELECT DISTINCT track_id FROM likes)
        """)
        return cur.rowcount or 0

    @app_commands.command(name="history", description="Show recent radio plays for this server")
    @app_commands.describe(limit="How many rows (default 20, max 50)")
    async def history(self, interaction: discord.Interaction, limit: int = 20):
        limit = max(1, min(50, limit))
        rows = recent_plays(guild_id=interaction.guild_id, limit=limit)
        if not rows:
            await interaction.response.send_message("No history yet.")
            return

        view = PaginatedHistoryView(rows=rows)
        await interaction.response.send_message(embed=view._build_embed(), view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="top", description="Top played tracks for this server")
    @app_commands.describe(range="Time window", limit="How many rows (default 20, max 25)")
    async def top(self, interaction: discord.Interaction, range: Literal["day", "week", "month", "year", "all"] = "week", limit: int = 20):
        limit = max(1, min(25, limit))
        secs = RANGE_TO_SECONDS[range]
        rows = top_tracks(guild_id=interaction.guild_id, since_seconds=secs, limit=limit)
        if not rows:
            await interaction.response.send_message("No plays in that range.")
            return

        view = PaginatedTopView(rows=rows, range_label=range)
        await interaction.response.send_message(embed=view._build_embed(), view=view)
        view.message = await interaction.original_response()

    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.command(name="history_clear", description="Admin: clear play history")
    @app_commands.describe(scope="What to clear: 'guild' (this server) or 'all' (everything)")
    async def history_clear(self, interaction: discord.Interaction, scope: str = "guild"):
        scope = (scope or "guild").lower()
        conn = get_conn()
        if scope not in ("guild", "all"):
            await interaction.response.send_message(
                "Invalid scope. Use `guild` or `all`.", ephemeral=True
            )
            return

        try:
            if scope == "guild":
                cur = conn.execute("DELETE FROM plays WHERE guild_id = ?", (str(interaction.guild_id),))
                pruned = self._prune_orphan_tracks()
                await interaction.response.send_message(
                    f"✅ Cleared **{cur.rowcount or 0}** play(s) for this server. "
                    f"Pruned **{pruned}** orphan track(s).",
                    ephemeral=True
                )
            else:  # all
                conn.execute("DELETE FROM plays")
                pruned = self._prune_orphan_tracks()
                await interaction.response.send_message(
                    f"🧨 Cleared ALL play history. "
                    f"Pruned **{pruned}** orphan track(s) (tracks with no plays or likes).",
                    ephemeral=True
                )
        except Exception as e:
            await interaction.response.send_message(f"❌ Failed to clear history: {e}", ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(Stats(bot))