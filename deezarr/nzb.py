"""Fake NZB generation and parsing.

We encode the Deezer album ID into a minimal NZB-like XML file.
Lidarr treats this as an opaque blob — it downloads the NZB from the indexer
and sends it to the download client (us), where we extract the album ID.
"""

import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape


def generate_nzb(deezer_id: int, title: str, artist: str) -> str:
    """Generate a fake NZB file containing the Deezer album ID."""
    title_esc = escape(title)
    artist_esc = escape(artist)
    subject_esc = escape(f"{artist} - {title}").replace('"', '&quot;')
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">
  <head>
    <meta type="deezarr_id">{deezer_id}</meta>
    <meta type="title">{title_esc}</meta>
    <meta type="artist">{artist_esc}</meta>
  </head>
  <file poster="deezarr" date="1" subject="{subject_esc}">
    <groups><group>alt.binaries.music</group></groups>
    <segments>
      <segment bytes="1" number="1">{deezer_id}@deezarr</segment>
    </segments>
  </file>
</nzb>"""


def parse_nzb(nzb_content: str | bytes) -> dict | None:
    """Extract Deezer album ID and metadata from a fake NZB file."""
    if isinstance(nzb_content, bytes):
        nzb_content = nzb_content.decode("utf-8", errors="replace")

    try:
        root = ET.fromstring(nzb_content)
    except ET.ParseError:
        return None

    ns = {"nzb": "http://www.newzbin.com/DTD/2003/nzb"}
    result = {}

    for meta in root.findall(".//nzb:head/nzb:meta", ns):
        meta_type = meta.get("type", "")
        if meta_type == "deezarr_id":
            try:
                result["deezer_id"] = int(meta.text)
            except (ValueError, TypeError):
                pass
        elif meta_type == "title":
            result["title"] = meta.text
        elif meta_type == "artist":
            result["artist"] = meta.text

    # Fallback: extract from segment
    if "deezer_id" not in result:
        for seg in root.findall(".//nzb:segment", ns):
            text = seg.text or ""
            if "@deezarr" in text:
                try:
                    result["deezer_id"] = int(text.split("@")[0])
                except (ValueError, TypeError):
                    pass
                break

    return result if "deezer_id" in result else None
