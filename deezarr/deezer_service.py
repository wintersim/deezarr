import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from deezer import Deezer, TrackFormats
from deemix import generateDownloadObject
from deemix.downloader import Downloader
from deemix.settings import DEFAULTS as DEFAULT_SETTINGS
from deemix.utils import formatListener

from .config import Config

logger = logging.getLogger(__name__)


class RateLimitError(Exception):
    """Raised when Deezer refuses a request due to rate limiting (HTTP 403/429)."""
    pass


def _is_rate_limited(exc: Exception) -> bool:
    """Heuristic: does this exception look like a Deezer rate limit or quota error?"""
    msg = str(exc).lower()
    return any(t in msg for t in ("403", "429", "quota", "rate limit", "too many requests", "forbidden"))


@dataclass
class AlbumResult:
    deezer_id: int
    title: str
    artist: str
    artist_id: int
    year: str
    track_count: int
    cover_url: str
    link: str
    genre: str = ""
    label: str = ""
    explicit: bool = False


class DownloadListener:
    """Captures deemix download events for progress tracking."""

    def __init__(self, callback=None):
        self.progress = 0
        self.total = 0
        self.current_track = ""
        self.callback = callback

    def send(self, key, value=None):
        if key == "updateQueue":
            if isinstance(value, dict):
                if "downloaded" in value and "size" in value:
                    self.progress = value.get("downloaded", 0)
                    self.total = value.get("size", 0)
                if "progress" in value:
                    self.progress = min(value["progress"], 100)
        elif key == "currentTrack":
            if isinstance(value, dict):
                self.current_track = value.get("title", "")

        if self.callback:
            self.callback(key, value)

        log_str = formatListener(key, value)
        if log_str:
            logger.info(log_str)


class DeezerService:
    def __init__(self, config: Config):
        self.config = config
        self.dz = Deezer()
        self._logged_in = False

    def login(self) -> bool:
        if self._logged_in:
            return True
        if not self.config.deezer_arl:
            logger.error("No Deezer ARL token configured")
            return False
        self._logged_in = self.dz.login_via_arl(self.config.deezer_arl)
        if self._logged_in:
            user = self.dz.current_user
            logger.info("Logged in to Deezer as: %s", user.get("name", "unknown"))
        else:
            logger.error("Failed to log in to Deezer - check your ARL token")
        return self._logged_in

    def search_album(self, query: str = "", artist: str = "", album: str = "", limit: int = 25) -> list[AlbumResult]:
        """Search Deezer for albums. Returns list of AlbumResult.

        Raises RateLimitError if Deezer returns 403/429.
        """
        if not self.login():
            return []

        # Build search query
        if artist and album:
            search_query = f"artist:\"{artist}\" album:\"{album}\""
        elif artist:
            search_query = f"artist:\"{artist}\""
        elif album:
            search_query = f"album:\"{album}\""
        elif query:
            search_query = query
        else:
            return []

        try:
            results = self.dz.api.search_album(search_query, limit=limit)
        except Exception as e:
            if _is_rate_limited(e):
                logger.warning("Deezer search rate limited: %s", e)
                raise RateLimitError(str(e)) from e
            logger.exception("Deezer search failed")
            return []

        albums = []
        for item in results.get("data", []):
            album_id = item["id"]

            # search_album doesn't return release_date, so fetch it per album
            year = ""
            try:
                detail = self.dz.api.get_album(album_id)
                release_date = detail.get("release_date", "")
                year = release_date[:4] if release_date else ""
            except Exception as e:
                if _is_rate_limited(e):
                    logger.warning("Rate limited fetching album details mid-search")
                    raise RateLimitError(str(e)) from e
                pass

            albums.append(AlbumResult(
                deezer_id=album_id,
                title=item.get("title", "Unknown Album"),
                artist=item.get("artist", {}).get("name", "Unknown Artist"),
                artist_id=item.get("artist", {}).get("id", 0),
                year=year,
                track_count=item.get("nb_tracks", 0),
                cover_url=item.get("cover_big", item.get("cover", "")),
                link=item.get("link", f"https://www.deezer.com/album/{album_id}"),
                explicit=item.get("explicit_lyrics", False),
            ))

        logger.info("Found %d albums for query: %s", len(albums), search_query)
        return albums

    def get_album_info(self, album_id: int) -> AlbumResult | None:
        """Get detailed info for a specific album.

        Raises RateLimitError if Deezer returns 403/429.
        """
        if not self.login():
            return None

        try:
            item = self.dz.api.get_album(album_id)
        except Exception as e:
            if _is_rate_limited(e):
                logger.warning("Rate limited fetching album %d", album_id)
                raise RateLimitError(str(e)) from e
            logger.exception("Failed to get album %d", album_id)
            return None

        release_date = item.get("release_date", "")
        year = release_date[:4] if release_date else ""
        genres = item.get("genres", {}).get("data", [])
        genre_str = ", ".join(g.get("name", "") for g in genres)

        return AlbumResult(
            deezer_id=item["id"],
            title=item.get("title", "Unknown Album"),
            artist=item.get("artist", {}).get("name", "Unknown Artist"),
            artist_id=item.get("artist", {}).get("id", 0),
            year=year,
            track_count=item.get("nb_tracks", 0),
            cover_url=item.get("cover_big", item.get("cover", "")),
            link=item.get("link", f"https://www.deezer.com/album/{item['id']}"),
            genre=genre_str,
            label=item.get("label", ""),
            explicit=item.get("explicit_lyrics", False),
        )

    @staticmethod
    def _is_network_mount(path: Path) -> bool:
        """Check if a path is on a network filesystem (NFS/SMB/CIFS)."""
        try:
            result = os.statvfs(str(path))
            # Also check /proc/mounts for the mount type
            path_str = str(path.resolve())
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 3:
                        mount_point = parts[1]
                        fs_type = parts[2]
                        if path_str.startswith(mount_point) and fs_type in (
                            "nfs", "nfs4", "cifs", "smb", "smbfs", "fuse.sshfs", "9p",
                        ):
                            return True
        except (OSError, FileNotFoundError):
            pass
        return False

    def download_album(self, album_id: int, output_dir: Path, listener: DownloadListener | None = None) -> Path | None:
        """Download an album from Deezer. Returns the output directory path.

        If output_dir is on a network mount, downloads to a local temp directory
        first then copies over (avoids tagging failures on NFS/SMB).
        If local, downloads directly to output_dir.

        Raises RateLimitError if Deezer rate limits the download.
        """
        if not self.login():
            return None

        if listener is None:
            listener = DownloadListener()

        os.makedirs(str(output_dir), exist_ok=True)
        use_temp = self._is_network_mount(output_dir)

        if use_temp:
            logger.info("Network mount detected at %s — downloading to temp dir first", output_dir)
            return self._download_via_temp(album_id, output_dir, listener)
        else:
            logger.info("Local path %s — downloading directly", output_dir)
            return self._download_direct(album_id, output_dir, listener)

    def _download_direct(self, album_id: int, output_dir: Path, listener: DownloadListener) -> Path | None:
        """Download directly to output_dir (for local filesystems)."""
        settings = dict(DEFAULT_SETTINGS)
        settings["downloadLocation"] = str(output_dir)
        settings["maxBitrate"] = str(int(self.config.bitrate))
        settings["fallbackBitrate"] = self.config.quality_fallback
        settings["createAlbumFolder"] = True
        settings["createArtistFolder"] = True

        link = f"https://www.deezer.com/album/{album_id}"
        try:
            download_object = generateDownloadObject(self.dz, link, self.config.bitrate, listener=listener)
        except Exception as e:
            if _is_rate_limited(e):
                raise RateLimitError(str(e)) from e
            logger.exception("Failed to generate download object for album %d", album_id)
            return None

        try:
            Downloader(self.dz, download_object, settings, listener).start()
        except Exception as e:
            if _is_rate_limited(e):
                raise RateLimitError(str(e)) from e
            logger.exception("Download failed for album %d", album_id)
            return None

        if download_object.failed > 0:
            logger.warning("Album %d: %d/%d tracks failed", album_id, download_object.failed, download_object.size)

        logger.info("Album %d downloaded to %s", album_id, output_dir)
        return output_dir

    def _download_via_temp(self, album_id: int, output_dir: Path, listener: DownloadListener) -> Path | None:
        """Download to temp dir then copy to output_dir (for network mounts)."""
        # Use /var/tmp (disk-backed) rather than /tmp (often tmpfs/RAM) so large
        # albums don't exhaust memory on systems with small tmpfs.
        with tempfile.TemporaryDirectory(prefix="deezarr_", dir="/var/tmp") as tmp_dir:
            settings = dict(DEFAULT_SETTINGS)
            settings["downloadLocation"] = tmp_dir
            settings["maxBitrate"] = str(int(self.config.bitrate))
            settings["fallbackBitrate"] = self.config.quality_fallback
            settings["createAlbumFolder"] = True
            settings["createArtistFolder"] = True

            link = f"https://www.deezer.com/album/{album_id}"
            try:
                download_object = generateDownloadObject(self.dz, link, self.config.bitrate, listener=listener)
            except Exception as e:
                if _is_rate_limited(e):
                    raise RateLimitError(str(e)) from e
                logger.exception("Failed to generate download object for album %d", album_id)
                return None

            try:
                Downloader(self.dz, download_object, settings, listener).start()
            except Exception as e:
                if _is_rate_limited(e):
                    raise RateLimitError(str(e)) from e
                logger.exception("Download failed for album %d", album_id)
                return None

            if download_object.failed > 0:
                logger.warning("Album %d: %d/%d tracks failed", album_id, download_object.failed, download_object.size)

            try:
                self._copy_tree(Path(tmp_dir), output_dir)
            except Exception:
                logger.exception("Failed to copy downloaded files to %s", output_dir)
                return None

        logger.info("Album %d downloaded to %s", album_id, output_dir)
        return output_dir

    @staticmethod
    def _copy_tree(src: Path, dst: Path):
        """Recursively copy files from src to dst without preserving metadata.
        Works on network mounts where permission/ownership operations fail."""
        for item in src.iterdir():
            dest = dst / item.name
            if item.is_dir():
                os.makedirs(str(dest), exist_ok=True)
                DeezerService._copy_tree(item, dest)
            else:
                with open(str(item), "rb") as fsrc, open(str(dest), "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)

    def estimate_album_size(self, track_count: int) -> int:
        """Estimate album size in bytes based on track count and quality."""
        if self.config.bitrate == TrackFormats.FLAC:
            avg_track_bytes = 35_000_000  # ~35 MB per track for FLAC
        elif self.config.bitrate == TrackFormats.MP3_320:
            avg_track_bytes = 10_000_000  # ~10 MB per track
        else:
            avg_track_bytes = 4_000_000  # ~4 MB per track for 128

        return track_count * avg_track_bytes
