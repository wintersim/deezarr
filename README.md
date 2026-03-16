# Deezarr

A bridge between [Lidarr](https://lidarr.audio/) and [Deezer](https://www.deezer.com/). Deezarr acts as both a **Newznab indexer** and a **SABnzbd download client**, so Lidarr can search and download music from Deezer without any extra configuration beyond adding it as a standard indexer + download client.

## How it works

```
Lidarr ──search──> Deezarr (Newznab API) ──> Deezer Search API
Lidarr ──grab────> Deezarr (SABnzbd API)  ──> Deemix (downloads FLAC/MP3)
Lidarr <──poll───  Deezarr (queue/history) <── Download state (SQLite)
Lidarr <──import── reads completed files from download directory
```

Lidarr thinks it's talking to a normal Newznab indexer and SABnzbd instance. Under the hood, Deezarr translates searches to the Deezer API and downloads via [deemix](https://github.com/bambanah/deemix).

## Requirements

- Python 3.11+
- A Deezer account with an ARL token (see [Getting your ARL token](#getting-your-arl-token))
- Deezer HiFi/Premium+ subscription (for FLAC downloads)

## Installation

### Development

```bash
git clone <repo-url> deezarr
cd deezarr

python3 -m venv .venv
.venv/bin/pip install -e .
```

### Production (systemd)

An installer script and systemd service file are included. On the target server:

```bash
sudo ./install.sh
```

This will:
- Create a `deezarr` system user in the `media` group
- Install the application to `/opt/deezarr`
- Set up a Python virtualenv and install dependencies
- Install and enable the `deezarr` systemd service

Then edit the config and start:

```bash
sudo nano /opt/deezarr/config.json
sudo systemctl start deezarr
```

Manage the service:

```bash
sudo systemctl status deezarr     # check status
sudo systemctl restart deezarr    # restart after config changes
journalctl -u deezarr -f          # follow logs
```

## Configuration

Copy the example config and fill in your details:

```bash
cp config.example.json config.json
```

Edit `config.json`:

```json
{
    "deezer_arl": "YOUR_DEEZER_ARL_TOKEN_HERE",
    "download_dir": "/var/tmp/deezarr",
    "host": "0.0.0.0",
    "port": 8484,
    "quality": "FLAC"
}
```

| Setting | Description | Default |
|---------|-------------|---------|
| `deezer_arl` | Your Deezer ARL session token | *(required)* |
| `download_dir` | Where downloaded albums are staged. Lidarr must have read/write access. | `/downloads/deezarr` |
| `host` | Listen address | `0.0.0.0` |
| `port` | Listen port | `8484` |
| `quality` | Audio quality: `FLAC`, `MP3_320`, or `MP3_128` | `FLAC` |
| `quality_fallback` | Automatically fall back to the next available quality when preferred isn't available (FLAC → MP3_320 → MP3_128). | `true` |
| `api_key` | If set, all API requests must supply `?apikey=<value>`. Leave empty to allow unauthenticated access (fine on a trusted LAN). | *(empty — open)* |

All settings can also be set via environment variables:

| Env var | Maps to |
|---------|---------|
| `DEEZER_ARL` | `deezer_arl` |
| `DOWNLOAD_DIR` | `download_dir` |
| `DEEZARR_HOST` | `host` |
| `DEEZARR_PORT` | `port` |
| `DEEZARR_QUALITY` | `quality` |
| `DEEZARR_QUALITY_FALLBACK` | `quality_fallback` |
| `DEEZARR_API_KEY` | `api_key` |

Environment variables take priority over `config.json`.

### Permissions

Lidarr needs read/write access to `download_dir` so it can import (move) completed downloads into your library. When running as a systemd service:

- The service runs as the `deezarr` user in the `media` group with `UMask=0002`, so all downloaded files are group-writable.
- Make sure Lidarr's user is also in the `media` group (or whichever group you configure).
- If your `download_dir` is outside `/opt/deezarr` and `/var/tmp/deezarr`, add it to `ReadWritePaths` in the systemd unit file (`/etc/systemd/system/deezarr.service`), since `ProtectSystem=strict` blocks writes elsewhere.

### Notes

- **Database**: Download state is tracked in a SQLite database at `~/.local/share/deezarr/deezarr.db` (not in the download directory, to avoid SQLite locking issues on network mounts).
- **Network mounts**: If `download_dir` is on a network mount (NFS/CIFS/SMB), Deezarr auto-detects this and downloads to a local temp directory first, then copies the files over. This avoids issues with file tagging and metadata operations on network filesystems.

## Running

```bash
.venv/bin/python -m deezarr.main
# or, if installed with pip:
deezarr
```

You should see:

```
Deezarr started on 0.0.0.0:8484
  Indexer:          http://0.0.0.0:8484/api?t=caps
  Download client:  http://0.0.0.0:8484/sabnzbd/api?mode=version
  Download dir:     /var/tmp/deezarr
  Quality:          FLAC
```

## Lidarr Setup

### 1. Add Indexer

Go to **Settings > Indexers > Add > Newznab** (under "Usenet"):

| Field | Value |
|-------|-------|
| Name | `Deezarr` |
| URL | `http://<deezarr-host>:8484` |
| API Key | `deezarr` *(any value works)* |
| Categories | Music |

Click **Test** to verify the connection, then **Save**.

### 2. Add Download Client

Go to **Settings > Download Clients > Add > SABnzbd**:

| Field | Value |
|-------|-------|
| Name | `Deezarr` |
| Host | `<deezarr-host>` |
| Port | `8484` |
| API Key | `deezarr` *(any value works)* |
| Category | `music` |

Click **Test** to verify, then **Save**.

### 3. Root Folder

Make sure the `download_dir` you configured in Deezarr is accessible to Lidarr. If they're on the same machine, just use the same path. If they're on different machines, use a shared mount / network volume.

### 4. Start Using

That's it! You can now:
- Go to **Artist > Add New** in Lidarr and search for an artist
- Lidarr will search Deezarr (which queries Deezer) for available albums
- When you grab/monitor an album, Lidarr sends it to Deezarr's download client
- Deezarr downloads the FLAC files from Deezer
- Lidarr picks up the completed download and imports it into your library

## Deploying to a Remote Server

A deploy script is included for pushing to a remote server via SSH:

```bash
DEEZARR_HOST=user@myserver ./deploy.sh
# or with a custom install dir:
DEEZARR_HOST=user@myserver DEEZARR_DIR=/opt/deezarr ./deploy.sh
```

For production, run the installer after deploying:

```bash
ssh user@myserver
cd ~/deezarr
sudo ./install.sh
```

## Getting Your ARL Token

The ARL is a session cookie from your Deezer account. To get it:

1. Log in to [deezer.com](https://www.deezer.com/) in your browser
2. Open Developer Tools (F12)
3. Go to **Application** (Chrome) or **Storage** (Firefox) > **Cookies** > `https://www.deezer.com`
4. Find the cookie named `arl`
5. Copy its value — this is your ARL token

The ARL token expires periodically (typically after a few months). If downloads start failing, get a fresh one.

## API Endpoints

### Indexer (Newznab)

| Endpoint | Description |
|----------|-------------|
| `GET /api?t=caps` | Indexer capabilities |
| `GET /api?t=search&q=...` | Free-text album search |
| `GET /api?t=music&artist=...&album=...` | Music-specific search |
| `GET /api?t=get&id=<deezer_album_id>` | Download fake NZB for album |

### Download Client (SABnzbd)

Both `/sabnzbd/api` and `/api` (with a `mode` parameter) are supported. Lidarr uses the latter.

| Endpoint | Description |
|----------|-------------|
| `GET /api?mode=version` | SABnzbd version (connection test) |
| `POST /api?mode=addfile` | Submit NZB to start download |
| `GET /api?mode=queue` | Active downloads |
| `GET /api?mode=history` | Completed downloads |
| `GET /api?mode=get_config` | Configuration (categories) |

## Troubleshooting

**Lidarr "Test" fails on the indexer**
- Check that Deezarr is running and reachable from the Lidarr host
- Verify the URL includes the port (e.g. `http://192.168.0.150:8484`)
- Do not include `/api` in the URL — Lidarr adds it automatically

**Lidarr "Test" fails on the download client**
- Same as above — check host/port connectivity
- Make sure you selected SABnzbd (not another client type)

**Downloads fail / "Login failed"**
- Your ARL token may have expired — get a fresh one from your browser
- Check the Deezarr logs for error messages

**Lidarr doesn't import completed downloads**
- Verify `download_dir` is accessible to Lidarr with read/write permissions
- Check that the path Lidarr sees matches what Deezarr reports (relevant if using Docker or different mount points)

**Permission denied during import**
- Lidarr needs to be able to read and delete files in `download_dir`
- Make sure Lidarr's user is in the same group as deezarr (default: `media`)
- The systemd service uses `UMask=0002` so files are group-writable — verify with `ls -la` in the download dir
- If using a custom `download_dir`, make sure it's listed in `ReadWritePaths` in the systemd unit

**Lidarr shows stuck items in the queue**
- Use Lidarr's "Remove from download client" option — Deezarr supports the SABnzbd history delete command

**Database errors / "database is locked"**
- The SQLite database is stored at `~/.local/share/deezarr/deezarr.db`. If you see locking errors, make sure this path is on a local filesystem (not a network mount)
- You can safely delete the database file to reset all state — Deezarr will recreate it on startup

**FLAC downloads fail but MP3 works**
- FLAC requires a Deezer HiFi/Premium+ subscription
- Set `quality` to `MP3_320` if you don't have a lossless-capable plan
