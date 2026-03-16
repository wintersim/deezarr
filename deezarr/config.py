import json
import os
from dataclasses import dataclass
from pathlib import Path

from deezer import TrackFormats

QUALITY_MAP = {
    "FLAC": TrackFormats.FLAC,
    "MP3_320": TrackFormats.MP3_320,
    "MP3_128": TrackFormats.MP3_128,
}

# Allowlist of config keys accepted from config.json.
# Prevents loading unexpected/internal attributes.
_ALLOWED_CONFIG_KEYS = frozenset({
    "deezer_arl", "download_dir", "host", "port", "quality", "api_key", "quality_fallback",
})


@dataclass
class Config:
    deezer_arl: str = ""
    download_dir: str = "/downloads/deezarr"
    host: str = "0.0.0.0"
    port: int = 8484
    quality: str = "FLAC"
    api_key: str = ""  # If set, all API requests must supply ?apikey=<this>
    quality_fallback: bool = True  # Fall back to lower quality if preferred isn't available

    @property
    def bitrate(self) -> int:
        return QUALITY_MAP.get(self.quality.upper(), TrackFormats.FLAC)

    @property
    def download_path(self) -> Path:
        return Path(self.download_dir)

    @property
    def db_path(self) -> Path:
        # Store DB locally (not on network mounts where SQLite locking fails)
        data_dir = Path.home() / ".local" / "share" / "deezarr"
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir / "deezarr.db"


def load_config() -> Config:
    """Load config from environment variables, falling back to config.json."""
    config = Config()

    # Try config.json — search script dir first, then cwd
    for candidate in (
        Path(__file__).parent.parent / "config.json",
        Path("config.json"),
    ):
        if candidate.exists():
            with open(candidate) as f:
                data = json.load(f)
            for key, value in data.items():
                if key in _ALLOWED_CONFIG_KEYS:
                    setattr(config, key, value)
            break

    # Environment variables override config.json
    if arl := os.environ.get("DEEZER_ARL"):
        config.deezer_arl = arl
    if dl_dir := os.environ.get("DOWNLOAD_DIR"):
        config.download_dir = dl_dir
    if host := os.environ.get("DEEZARR_HOST"):
        config.host = host
    if port := os.environ.get("DEEZARR_PORT"):
        config.port = int(port)
    if quality := os.environ.get("DEEZARR_QUALITY"):
        config.quality = quality
    if api_key := os.environ.get("DEEZARR_API_KEY"):
        config.api_key = api_key
    if (fallback := os.environ.get("DEEZARR_QUALITY_FALLBACK")) is not None:
        config.quality_fallback = fallback.lower() not in ("0", "false", "no")

    return config
