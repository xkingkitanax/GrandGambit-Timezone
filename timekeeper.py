"""Storage and calendar helpers, independent of Discord's network API."""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, reset_tzpath

# Use the installed tzdata package consistently on every operating system.
# Windows has no built-in IANA database; Linux system copies can be outdated.
reset_tzpath(())

ROOT = Path(__file__).resolve().parent
REGIONS = json.loads((ROOT / "timezones.json").read_text(encoding="utf-8"))
REGION_BY_ID = {region["id"]: region for region in REGIONS}
ZONES = {zone["id"]: zone for region in REGIONS for zone in region["zones"]}
PAGE_LIMIT = 3500  # headroom below Discord's 4,096-character embed description limit


@dataclass(frozen=True)
class Selection:
    user_id: int
    zone: str
    revision: str


@dataclass(frozen=True)
class Panel:
    channel_id: int
    message_ids: tuple[int, ...]


class Store:
    """SQLite commits each change immediately; no Discord token is stored here."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS selections(
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    zone TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS panels(
                    guild_id INTEGER PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    message_ids TEXT NOT NULL
                );
            """)

    def save(self, guild_id: int, user_id: int, zone: str) -> None:
        if zone not in ZONES:
            raise ValueError("Unknown time zone")
        with self.db:
            self.db.execute("""
                INSERT INTO selections VALUES (?, ?, ?, ?)
                ON CONFLICT (guild_id, user_id)
                DO UPDATE SET zone=excluded.zone, revision=excluded.revision
            """, (guild_id, user_id, zone, uuid.uuid4().hex))

    def remove(self, guild_id: int, user_id: int, revision: str | None = None) -> bool:
        query = "DELETE FROM selections WHERE guild_id=? AND user_id=?"
        args = [guild_id, user_id]
        if revision is not None:
            query += " AND revision=?"
            args.append(revision)
        with self.db:
            return self.db.execute(query, args).rowcount > 0

    def selections(self, guild_id: int) -> list[Selection]:
        return [Selection(*row) for row in self.db.execute(
            "SELECT user_id, zone, revision FROM selections WHERE guild_id=? ORDER BY user_id",
            (guild_id,),
        )]

    def get_panel(self, guild_id: int) -> Panel | None:
        row = self.db.execute(
            "SELECT channel_id, message_ids FROM panels WHERE guild_id=?", (guild_id,)
        ).fetchone()
        return Panel(row[0], tuple(json.loads(row[1]))) if row else None

    def save_panel(self, guild_id: int, channel_id: int, ids: list[int]) -> None:
        with self.db:
            self.db.execute("""
                INSERT INTO panels VALUES (?, ?, ?)
                ON CONFLICT (guild_id) DO UPDATE SET
                    channel_id=excluded.channel_id, message_ids=excluded.message_ids
            """, (guild_id, channel_id, json.dumps(ids)))

    def close(self) -> None:
        self.db.close()


def local_time(zone: str, now: datetime) -> datetime:
    return now.astimezone(ZoneInfo(zone))


def day_icon(local: datetime) -> str:
    """Approximate day/night by civil clock, not sunlight or online status."""
    return "☀️" if 6 <= local.hour < 18 else "🌙"


def clock_text(local: datetime) -> str:
    hour = local.hour % 12 or 12
    am_pm = "AM" if local.hour < 12 else "PM"
    offset = local.utcoffset()
    seconds = int(offset.total_seconds()) if offset is not None else 0
    sign = "+" if seconds >= 0 else "−"
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return (
        f"{hour}:{local.minute:02} {am_pm} · {local.strftime('%a %d %b')} "
        f"· UTC{sign}{hours:02}:{minutes:02}"
    )


def safe_label(label: str) -> str:
    # Labels come from trusted bundled data, not member-provided strings.
    return label.replace("*", "\\*").replace("_", "\\_").replace("`", "\\`")


def build_pages(selections: list[Selection], now: datetime | None = None,
                limit: int = PAGE_LIMIT) -> list[str]:
    """Pack complete time-zone groups into Discord-sized pages without dropping anyone."""
    now = now or datetime.now(timezone.utc)
    groups: dict[str, list[int]] = defaultdict(list)
    for selection in selections:
        if selection.zone in ZONES:
            groups[selection.zone].append(selection.user_id)
    if not groups:
        return ["No members have registered yet. Select a region below to add your time zone!"]
    order = sorted(groups, key=lambda z: (
        -local_time(z, now).utcoffset().total_seconds(), ZONES[z]["label"].casefold()
    ))
    blocks: list[str] = []
    for zone in order:
        local = local_time(zone, now)
        header = f"{day_icon(local)} **{safe_label(ZONES[zone]['label'])}**\n"
        header += f"`{clock_text(local)}` · {len(groups[zone])} member(s)\n"
        current = header
        for user_id in sorted(groups[zone]):
            token = f"<@{user_id}>"
            sep = "" if current.endswith("\n") else ", "
            if len(current) + len(sep) + len(token) > limit:
                blocks.append(current)
                current = header + "↳ Continued: " + token
            else:
                current += sep + token
        blocks.append(current)
    pages: list[str] = []
    page = ""
    for block in blocks:
        if page and len(page) + 2 + len(block) > limit:
            pages.append(page)
            page = ""
        page += ("\n\n" if page else "") + block
    if page:
        pages.append(page)
    return pages
