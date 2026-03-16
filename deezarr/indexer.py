"""Newznab-compatible indexer API for Lidarr.

Lidarr adds this as a Newznab indexer. We handle:
  GET /api?t=caps          -> capabilities XML
  GET /api?t=search&q=...  -> free-text search
  GET /api?t=music&artist=...&album=... -> music search
  GET /api?t=get&id=...    -> download fake NZB file
"""

import logging
import re
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from fastapi import APIRouter, Query, Request, Response

from .deezer_service import AlbumResult, DeezerService, RateLimitError
from .nzb import generate_nzb

logger = logging.getLogger(__name__)
router = APIRouter()

# Only allow hostnames/IPs that look like real host headers.
# Blocks header injection (newlines, stray XML) from X-Forwarded-Host.
_HOST_RE = re.compile(r'^[a-zA-Z0-9._:\[\]-]{1,253}$')


def _get_deezer(request: Request) -> DeezerService:
    return request.app.state.deezer_service


_QUALITY_LABELS = {
    "FLAC": "FLAC",
    "MP3_320": "MP3 320",
    "MP3_128": "MP3 128",
}

CAPS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server version="1.0" title="Deezarr" strapline="Deezer search for Lidarr"
          email="" url="" image=""/>
  <limits max="100" default="25"/>
  <registration available="no" open="no"/>
  <searching>
    <search available="yes" supportedParams="q"/>
    <music-search available="yes" supportedParams="q,artist,album,year"/>
  </searching>
  <categories>
    <category id="3000" name="Audio">
      <subcat id="3010" name="MP3"/>
      <subcat id="3040" name="Lossless"/>
    </category>
  </categories>
</caps>"""


def _build_results_xml(albums: list[AlbumResult], base_url: str, offset: int = 0, quality: str = "FLAC") -> str:
    """Build Newznab RSS XML response from album results."""
    quality_label = _QUALITY_LABELS.get(quality.upper(), quality.upper())
    items = []
    for album in albums:
        size = _estimate_size(album.track_count)
        pub_date = _format_date(album.year)
        # escape() handles &, <, > but not " — use replace for attribute values
        title_escaped = escape(f"{album.artist} - {album.title} ({album.year}) [{quality_label}]")
        artist_escaped = escape(album.artist).replace('"', '&quot;')
        album_escaped = escape(album.title).replace('"', '&quot;')

        # The enclosure URL is what Lidarr downloads as the "NZB"
        nzb_url = f"{base_url}/api?t=get&amp;id={album.deezer_id}"

        items.append(f"""    <item>
      <title>{title_escaped}</title>
      <guid>{album.deezer_id}</guid>
      <link>{nzb_url}</link>
      <pubDate>{pub_date}</pubDate>
      <category>Audio &gt; Lossless</category>
      <enclosure url="{nzb_url}" length="{size}" type="application/x-nzb"/>
      <newznab:attr name="size" value="{size}"/>
      <newznab:attr name="category" value="3040"/>
      <newznab:attr name="artist" value="{artist_escaped}"/>
      <newznab:attr name="album" value="{album_escaped}"/>
      <newznab:attr name="year" value="{album.year}"/>
      <newznab:attr name="files" value="{album.track_count}"/>
    </item>""")

    items_xml = "\n".join(items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
  <channel>
    <title>Deezarr</title>
    <description>Deezer search results</description>
    <newznab:response offset="{offset}" total="{len(albums)}"/>
{items_xml}
  </channel>
</rss>"""


def _estimate_size(track_count: int) -> int:
    """Estimate album size in bytes (FLAC ~35MB per track)."""
    return track_count * 35_000_000


def _format_date(year: str) -> str:
    """Format a year string as RFC 2822 date."""
    try:
        dt = datetime(int(year), 1, 1, tzinfo=timezone.utc)
        return dt.strftime("%a, %d %b %Y %H:%M:%S %z")
    except (ValueError, TypeError):
        return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")


def _get_base_url(request: Request) -> str:
    """Build the base URL from the incoming request."""
    raw_scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    # Only accept http/https to prevent scheme injection
    scheme = raw_scheme if raw_scheme in ("http", "https") else "http"

    raw_host = request.headers.get("x-forwarded-host", request.headers.get("host", "localhost"))
    # Validate host to block header injection into XML/URLs
    host = raw_host if _HOST_RE.match(raw_host) else "localhost"
    return f"{scheme}://{host}"


def _check_apikey(request: Request, apikey: str) -> bool:
    """Return True if the request is authorised.

    If no api_key is configured every request is allowed (backwards compatible).
    When api_key is set, the ?apikey= query param must match it exactly.
    Uses a constant-time comparison to prevent timing attacks.
    """
    import hmac
    configured = request.app.state.config.api_key
    if not configured:
        return True
    return hmac.compare_digest(configured, apikey)


@router.api_route("/api", methods=["GET", "POST"])
async def newznab_api(
    request: Request,
    t: str = Query("", description="Action type (Newznab)"),
    mode: str = Query("", description="API mode (SABnzbd)"),
    q: str = Query("", description="Search query"),
    artist: str = Query("", description="Artist name"),
    album: str = Query("", description="Album name"),
    year: str = Query("", description="Release year"),
    id: str = Query("", description="Item ID for get"),
    apikey: str = Query("", description="API key"),
    limit: int = Query(25, description="Max results"),
    offset: int = Query(0, description="Result offset"),
    cat: str = Query("", description="Category filter"),
):
    # If 'mode' is present, this is a SABnzbd request — forward it
    if mode:
        from .downloader import sabnzbd_api
        return await sabnzbd_api(request)

    if not _check_apikey(request, apikey):
        return Response(content="Unauthorized", status_code=401)

    action = t.lower()

    if action == "caps":
        return Response(content=CAPS_XML, media_type="application/xml")

    if action == "get":
        return await _handle_get(request, id)

    if action in ("search", "music", "tvsearch", "movie"):
        return await _handle_search(request, q=q, artist=artist, album=album, limit=limit, offset=offset)

    # Unknown action — return empty results
    return Response(
        content=_build_results_xml([], _get_base_url(request)),
        media_type="application/xml",
    )


async def _handle_search(request: Request, q: str, artist: str, album: str, limit: int, offset: int) -> Response:
    deezer = _get_deezer(request)

    # If no search terms provided (Lidarr self-test), return popular results
    if not q and not artist and not album:
        q = "music"
        limit = min(limit, 5)  # Keep self-test fast

    try:
        albums = deezer.search_album(query=q, artist=artist, album=album, limit=limit)
    except RateLimitError:
        logger.warning("Search rate limited by Deezer")
        # Newznab error code 500 = "Request limit reached"
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?>'
                    '<error code="500" description="Request limit reached — Deezer rate limit, try again later"/>',
            media_type="application/xml",
            status_code=429,
        )

    base_url = _get_base_url(request)
    quality = request.app.state.config.quality
    xml = _build_results_xml(albums, base_url, offset=offset, quality=quality)
    return Response(content=xml, media_type="application/xml")


async def _handle_get(request: Request, item_id: str) -> Response:
    """Return a fake NZB file for the given Deezer album ID."""
    deezer = _get_deezer(request)
    try:
        deezer_id = int(item_id)
    except (ValueError, TypeError):
        return Response(content="Invalid ID", status_code=400)

    album_info = deezer.get_album_info(deezer_id)
    if album_info is None:
        title = "Unknown Album"
        artist = "Unknown Artist"
    else:
        title = album_info.title
        artist = album_info.artist

    nzb_content = generate_nzb(deezer_id, title, artist)
    # Strip non-ASCII and unsafe characters from the filename.
    # HTTP headers are Latin-1 only, so Cyrillic/CJK/etc. must be removed.
    safe_chars = re.compile(r'[^\w\s\-.()\[\]]', re.ASCII)
    safe_artist = safe_chars.sub('', artist)[:100].strip()
    safe_title = safe_chars.sub('', title)[:100].strip()
    filename = f"{safe_artist} - {safe_title}.nzb" if safe_artist or safe_title else f"{deezer_id}.nzb"
    return Response(
        content=nzb_content,
        media_type="application/x-nzb",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
