"""Download queue manager backed by SQLite.

Manages the lifecycle of download jobs:
  queued -> downloading -> completed / failed
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from .config import Config
from .deezer_service import DeezerService, DownloadListener, RateLimitError

logger = logging.getLogger(__name__)

# Seconds to wait between download retry attempts (3 retries total).
# Chosen to give Deezer's rate-limit window time to reset.
_RETRY_DELAYS = (60, 120, 300)

# Allowlist for columns that _update_status may write.
# Prevents SQL injection via dynamic column names.
_ALLOWED_UPDATE_COLUMNS = frozenset({
    "status", "progress", "total_tracks", "output_path",
    "error", "started_at", "completed_at",
})

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS downloads (
    id TEXT PRIMARY KEY,
    deezer_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    progress INTEGER NOT NULL DEFAULT 0,
    total_tracks INTEGER NOT NULL DEFAULT 0,
    output_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    completed_at TEXT NOT NULL DEFAULT ''
)
"""

MIGRATE_STARTED_AT = """
ALTER TABLE downloads ADD COLUMN started_at TEXT NOT NULL DEFAULT ''
"""


class DownloadQueue:
    def __init__(self, config: Config, deezer_service: DeezerService):
        self.config = config
        self.deezer = deezer_service
        self._db: aiosqlite.Connection | None = None
        self._worker_task: asyncio.Task | None = None

    async def start(self):
        """Initialize the database and start the background worker."""
        try:
            self.config.download_path.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            logger.error(
                "Cannot create download directory '%s' — permission denied. "
                "Check that the path exists and is writable, or change 'download_dir' in config.json.",
                self.config.download_dir,
            )
            raise SystemExit(1)
        except OSError as e:
            logger.error(
                "Cannot create download directory '%s': %s. "
                "Check that the path is valid and the parent directory exists.",
                self.config.download_dir, e,
            )
            raise SystemExit(1)

        self._db = await aiosqlite.connect(str(self.config.db_path))
        self._db.row_factory = aiosqlite.Row
        await self._db.execute(CREATE_TABLE)
        await self._db.commit()

        # Migrate: add started_at column if missing
        try:
            await self._db.execute(MIGRATE_STARTED_AT)
            await self._db.commit()
        except Exception:
            pass  # Column already exists

        # Reset any downloads stuck in "downloading" state (from a previous crash)
        await self._db.execute(
            "UPDATE downloads SET status = 'queued' WHERE status = 'downloading'"
        )
        await self._db.commit()

        self._worker_task = asyncio.create_task(self._worker())
        logger.info("Download queue started")

    async def stop(self):
        """Stop the background worker and close the database."""
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        if self._db:
            await self._db.close()
        logger.info("Download queue stopped")

    async def add(self, deezer_id: int, title: str, artist: str) -> str:
        """Add a download to the queue. Returns the job ID (nzo_id for SABnzbd compat)."""
        job_id = f"deezarr_{uuid.uuid4().hex[:12]}"
        now = datetime.now(timezone.utc).isoformat()

        await self._db.execute(
            """INSERT INTO downloads (id, deezer_id, title, artist, status, created_at)
               VALUES (?, ?, ?, ?, 'queued', ?)""",
            (job_id, deezer_id, title, artist, now),
        )
        await self._db.commit()
        logger.info("Queued download: %s - %s (deezer:%d) as %s", artist, title, deezer_id, job_id)
        return job_id

    async def delete(self, job_id: str):
        """Delete a job from the database."""
        await self._db.execute("DELETE FROM downloads WHERE id = ?", (job_id,))
        await self._db.commit()

    async def get_queue(self) -> list[dict]:
        """Get all active (queued + downloading) jobs."""
        cursor = await self._db.execute(
            "SELECT * FROM downloads WHERE status IN ('queued', 'downloading') ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_history(self, limit: int = 50) -> list[dict]:
        """Get completed and failed jobs."""
        cursor = await self._db.execute(
            "SELECT * FROM downloads WHERE status IN ('completed', 'failed') ORDER BY completed_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_job(self, job_id: str) -> dict | None:
        cursor = await self._db.execute("SELECT * FROM downloads WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def _update_status(self, job_id: str, status: str, **kwargs):
        sets = ["status = ?"]
        values = [status]
        for key, val in kwargs.items():
            if key not in _ALLOWED_UPDATE_COLUMNS:
                raise ValueError(f"Column '{key}' is not in the update allowlist")
            sets.append(f"{key} = ?")
            values.append(val)
        values.append(job_id)

        await self._db.execute(
            f"UPDATE downloads SET {', '.join(sets)} WHERE id = ?",
            values,
        )
        await self._db.commit()

    async def _worker(self):
        """Background worker that processes one download at a time."""
        logger.info("Download worker started")
        while True:
            try:
                # Find next queued job
                cursor = await self._db.execute(
                    "SELECT * FROM downloads WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
                )
                row = await cursor.fetchone()

                if row is None:
                    await asyncio.sleep(2)
                    continue

                job = dict(row)
                job_id = job["id"]
                deezer_id = job["deezer_id"]

                logger.info("Starting download: %s (%s)", job["title"], job_id)
                now = datetime.now(timezone.utc).isoformat()
                await self._update_status(job_id, "downloading", started_at=now)

                # Get album info for track count (best-effort — ignore rate limit here)
                try:
                    album_info = self.deezer.get_album_info(deezer_id)
                except RateLimitError:
                    logger.warning("Rate limited fetching album info for %d, proceeding without track count", deezer_id)
                    album_info = None
                if album_info:
                    await self._update_status(
                        job_id, "downloading",
                        total_tracks=album_info.track_count,
                    )

                # Progress is captured in a plain dict by the download thread,
                # then flushed to DB every 2s by an async task. This avoids any
                # threading issues with run_coroutine_threadsafe + aiosqlite.
                progress_state = {"pct": 0}

                def on_progress(key, value):
                    if key != "updateQueue" or not isinstance(value, dict):
                        return
                    # deemix sends {"progress": X} as the overall album byte-level
                    # progress (0→100%, monotonically increasing across all tracks).
                    # This is what "Download at X%" in the logs comes from.
                    if "progress" in value:
                        pct = min(int(value["progress"]), 99)
                        progress_state["pct"] = pct

                listener = DownloadListener(callback=on_progress)

                async def _flush_progress():
                    while True:
                        await asyncio.sleep(2)
                        pct = progress_state["pct"]
                        if pct > 0:
                            await self._update_status(job_id, "downloading", progress=pct)

                # Retry loop: attempt download up to 1 + len(_RETRY_DELAYS) times.
                # On RateLimitError or None result, wait and retry before giving up.
                output_dir = self.config.download_path
                result = None
                last_error = "Download returned no result"
                max_attempts = len(_RETRY_DELAYS) + 1

                for attempt in range(1, max_attempts + 1):
                    progress_state["pct"] = 0
                    progress_task = asyncio.create_task(_flush_progress())
                    try:
                        result = await asyncio.to_thread(
                            self.deezer.download_album, deezer_id, output_dir, listener
                        )
                    except RateLimitError as e:
                        last_error = f"Rate limited by Deezer: {e}"
                        logger.warning("Rate limited on attempt %d/%d for %s", attempt, max_attempts, job["title"])
                        result = None
                    finally:
                        progress_task.cancel()
                        try:
                            await progress_task
                        except asyncio.CancelledError:
                            pass

                    if result is not None:
                        break  # success

                    if attempt < max_attempts:
                        delay = _RETRY_DELAYS[attempt - 1]
                        logger.warning(
                            "Download failed (attempt %d/%d), retrying in %ds: %s",
                            attempt, max_attempts, delay, last_error,
                        )
                        await self._update_status(
                            job_id, "downloading",
                            error=f"Attempt {attempt}/{max_attempts} failed — retrying in {delay}s ({last_error})",
                        )
                        await asyncio.sleep(delay)
                        await self._update_status(job_id, "downloading", error="")

                if result is not None:
                    # Find the actual album folder that was created
                    album_path = self._find_album_folder(output_dir, job)
                    now = datetime.now(timezone.utc).isoformat()
                    await self._update_status(
                        job_id, "completed",
                        output_path=str(album_path),
                        progress=100,
                        completed_at=now,
                        error="",
                    )
                    logger.info("Download completed: %s -> %s", job["title"], album_path)
                else:
                    now = datetime.now(timezone.utc).isoformat()
                    await self._update_status(
                        job_id, "failed",
                        error=last_error,
                        completed_at=now,
                    )
                    logger.error("Download failed after %d attempts: %s — %s", max_attempts, job["title"], last_error)

            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Worker error")
                await asyncio.sleep(5)

    def _find_album_folder(self, output_dir: Path, job: dict) -> str:
        """Find the album folder deemix created under output_dir/Artist/Album/.

        First tries to match by artist+album name (case-insensitive), then falls
        back to the most recently modified subdirectory.
        """
        artist = job.get("artist", "").lower()
        title = job.get("title", "").lower()

        try:
            dirs = []
            for artist_dir in output_dir.iterdir():
                if not artist_dir.is_dir() or artist_dir.name.startswith("."):
                    continue
                for album_dir in artist_dir.iterdir():
                    if not album_dir.is_dir():
                        continue
                    # Exact name match wins immediately
                    if (artist_dir.name.lower() == artist
                            and album_dir.name.lower() == title):
                        return str(album_dir)
                    dirs.append(album_dir)

            # Partial name match (deemix may sanitize the folder name)
            for album_dir in dirs:
                artist_dir = album_dir.parent
                if (artist in artist_dir.name.lower()
                        and title in album_dir.name.lower()):
                    return str(album_dir)

            if dirs:
                # Last resort: most recently modified
                newest = max(dirs, key=lambda d: d.stat().st_mtime)
                return str(newest)
        except Exception:
            logger.exception("Error finding album folder")

        return str(output_dir)
