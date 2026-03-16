"""SABnzbd-compatible download client API for Lidarr.

Lidarr adds this as a SABnzbd download client. We handle:
  GET  /sabnzbd/api?mode=version       -> version string
  GET  /sabnzbd/api?mode=queue         -> active downloads
  GET  /sabnzbd/api?mode=history       -> completed downloads
  GET  /sabnzbd/api?mode=fullstatus    -> server status
  GET  /sabnzbd/api?mode=get_config    -> config (categories)
  POST /sabnzbd/api?mode=addfile       -> add NZB (start download)
"""

import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, File, Query, Request, UploadFile, Response

from .nzb import parse_nzb
from .queue import DownloadQueue

logger = logging.getLogger(__name__)
router = APIRouter()

FAKE_VERSION = "4.3.3"


def _get_queue(request: Request) -> DownloadQueue:
    return request.app.state.download_queue


_MAX_NZB_BYTES = 1 * 1024 * 1024  # 1 MB — real NZBs are tiny; cap to prevent memory abuse


def _check_apikey(request: Request) -> bool:
    """Return True if the request is authorised (same logic as indexer)."""
    import hmac
    configured = request.app.state.config.api_key
    if not configured:
        return True
    apikey = request.query_params.get("apikey", "")
    return hmac.compare_digest(configured, apikey)


@router.api_route("/sabnzbd/api", methods=["GET", "POST"])
async def sabnzbd_api(request: Request):
    if not _check_apikey(request):
        return Response(content='{"status": false, "error": "Unauthorized"}', status_code=401,
                        media_type="application/json")

    params = request.query_params
    mode = params.get("mode", "").lower()
    cat = params.get("cat", "")
    try:
        limit = int(params.get("limit", "50"))
    except (ValueError, TypeError):
        limit = 50

    if mode == "version":
        return {"version": FAKE_VERSION}

    if mode == "auth":
        return {"auth": "apikey", "status": True}

    if mode in ("addfile", "addlocalfile", "addurl"):
        return await _handle_add(request, cat)

    if mode == "queue":
        name = params.get("name", "")
        value = params.get("value", "")
        if name == "delete" and value:
            return await _handle_queue_delete(request, value)
        return await _handle_queue(request)

    if mode == "history":
        name = params.get("name", "")
        value = params.get("value", "")
        if name == "delete" and value:
            return await _handle_history_delete(request, value)
        return await _handle_history(request, limit)

    if mode == "fullstatus":
        return _handle_fullstatus()

    if mode == "get_config":
        return _handle_config(request)

    if mode == "server_stats":
        return {"day": 0, "week": 0, "month": 0, "total": 0}

    if mode in ("pause", "resume", "restart"):
        return {"status": True}

    if mode == "config":
        # Lidarr sometimes hits mode=config&name=set_config&section=...
        return {"status": True}

    logger.debug("Unhandled SABnzbd mode: %s", mode)
    return {"status": True}


async def _handle_add(request: Request, category: str) -> dict:
    """Handle NZB file upload from Lidarr."""
    queue = _get_queue(request)

    # Try to get uploaded file from multipart form
    nzb_content = None
    form = await request.form()

    # Lidarr sends the NZB as a file upload named "name"
    for field_name in ("name", "nzbfile"):
        field = form.get(field_name)
        if field and hasattr(field, "read"):
            nzb_content = await field.read()
            break

    if nzb_content is None:
        # Maybe it's in the body directly
        nzb_content = await request.body()

    if nzb_content and len(nzb_content) > _MAX_NZB_BYTES:
        logger.error("NZB content too large (%d bytes)", len(nzb_content))
        return {"status": False, "error": "NZB too large", "nzo_ids": []}

    if not nzb_content:
        logger.error("No NZB content received")
        return {"status": False, "error": "No NZB content", "nzo_ids": []}

    parsed = parse_nzb(nzb_content)
    if parsed is None:
        logger.error("Failed to parse NZB content")
        return {"status": False, "error": "Invalid NZB", "nzo_ids": []}

    deezer_id = parsed["deezer_id"]
    title = parsed.get("title", "Unknown Album")
    artist = parsed.get("artist", "Unknown Artist")

    job_id = await queue.add(deezer_id, title, artist)
    logger.info("Added download job %s for deezer:%d (%s - %s)", job_id, deezer_id, artist, title)

    return {"status": True, "nzo_ids": [job_id]}


async def _handle_queue_delete(request: Request, job_id: str) -> dict:
    """Delete a queued or in-progress job."""
    queue = _get_queue(request)
    await queue.delete(job_id)
    logger.info("Deleted queued job %s", job_id)
    return {"status": True}


async def _handle_history_delete(request: Request, job_id: str) -> dict:
    """Delete a job from history."""
    queue = _get_queue(request)
    await queue.delete(job_id)
    logger.info("Deleted job %s from history", job_id)
    return {"status": True}


async def _handle_queue(request: Request) -> dict:
    """Return active downloads in SABnzbd queue format."""
    queue = _get_queue(request)
    jobs = await queue.get_queue()

    slots = []
    for job in jobs:
        total = job.get("total_tracks", 0) or 1
        progress = job.get("progress", 0)

        # Estimate ~90 seconds per FLAC track remaining
        tracks_done = total * progress / 100
        remaining = max(0, (total - tracks_done) * 90)

        if job["status"] == "downloading":
            status = "Downloading"
        else:
            status = "Queued"

        h = int(remaining // 3600)
        m = int((remaining % 3600) // 60)
        s = int(remaining % 60)
        timeleft = f"{h:02d}:{m:02d}:{s:02d}"

        # SABnzbd uses MB for sizes
        total_mb = total * 35  # rough FLAC estimate
        left_mb = total_mb * (100 - progress) / 100

        slots.append({
            "nzo_id": job["id"],
            "filename": f"{job['artist']} - {job['title']}",
            "status": status,
            "mb": f"{total_mb:.2f}",
            "mbleft": f"{left_mb:.2f}",
            "percentage": str(progress),
            "timeleft": timeleft,
            "eta": "unknown",
            "avg_age": "0d",
            "size": f"{total_mb:.2f} MB",
            "sizeleft": f"{left_mb:.2f} MB",
            "cat": "music",
            "priority": "Normal",
            "index": 0,
            "missing": 0,
            "script": "None",
            "msgid": "",
            "verbosity": "",
            "unpackopts": "0",
        })

    return {
        "queue": {
            "status": "Downloading" if slots else "Idle",
            "paused": False,
            "noofslots_total": len(slots),
            "noofslots": len(slots),
            "speed": "1 M",
            "size": "0 B",
            "sizeleft": "0 B",
            "timeleft": "0:00:00",
            "mb": "0.00",
            "mbleft": "0.00",
            "diskspace1": "100.00",
            "diskspace2": "100.00",
            "diskspacetotal1": "500.00",
            "diskspacetotal2": "500.00",
            "slots": slots,
            "version": FAKE_VERSION,
        }
    }


async def _handle_history(request: Request, limit: int) -> dict:
    """Return completed downloads in SABnzbd history format."""
    queue = _get_queue(request)
    jobs = await queue.get_history(limit=limit)

    slots = []
    for job in jobs:
        total_mb = (job.get("total_tracks", 0) or 1) * 35
        completed_ts = 0
        if job.get("completed_at"):
            try:
                dt = datetime.fromisoformat(job["completed_at"])
                completed_ts = int(dt.timestamp())
            except (ValueError, TypeError):
                completed_ts = int(time.time())

        failed = job["status"] == "failed"
        slots.append({
            "nzo_id": job["id"],
            "name": f"{job['artist']} - {job['title']}",
            "nzb_name": f"{job['artist']} - {job['title']}.nzb",
            "category": "music",
            "status": "Failed" if failed else "Completed",
            "fail_message": job.get("error", "") if failed else "",
            "size": f"{total_mb:.2f} MB",
            "bytes": total_mb * 1_000_000,
            "download_time": 60,
            "postproc_time": 0,
            "completed": completed_ts,
            "storage": job.get("output_path", ""),
            "path": job.get("output_path", ""),
            "script": "None",
            "script_line": "",
            "script_log": "",
            "action_line": "",
            "loaded": True,
            "id": job["id"],
            "retry": 0,
            "show_details": "True",
            "url": "",
            "url_info": "",
            "meta": None,
            "report": "",
            "completeness": 0,
            "pp": "D",
            "stage_log": [],
        })

    return {
        "history": {
            "noofslots": len(slots),
            "slots": slots,
            "version": FAKE_VERSION,
            "total_size": "0 B",
            "month_size": "0 B",
            "week_size": "0 B",
            "day_size": "0 B",
        }
    }


def _handle_fullstatus() -> dict:
    return {
        "status": {
            "uptime": "1d",
            "color_scheme": "",
            "confighelpuri": "",
            "pid": 1,
            "logfile": "",
            "folders": [],
            "loglevel": "INFO",
            "version": FAKE_VERSION,
        }
    }


def _handle_config(request: Request) -> dict:
    """Return minimal config that Lidarr expects, including categories."""
    download_dir = request.app.state.config.download_dir
    return {
        "config": {
            "misc": {
                "complete_dir": download_dir,
            },
            "categories": [
                {"name": "*", "order": 0, "dir": download_dir, "newzbin": "", "priority": 0},
                {"name": "music", "order": 1, "dir": download_dir, "newzbin": "", "priority": 0},
            ],
        }
    }
