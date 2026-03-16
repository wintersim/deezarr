import logging
import sys
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from .config import load_config
from .deezer_service import DeezerService
from .downloader import router as downloader_router
from .indexer import router as indexer_router
from .queue import DownloadQueue

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("deezarr")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = app.state.config

    # Initialize Deezer service
    deezer_service = DeezerService(config)
    if not deezer_service.login():
        logger.error("Cannot start: Deezer login failed. Check your ARL token.")
        sys.exit(1)

    app.state.deezer_service = deezer_service

    # Initialize download queue
    download_queue = DownloadQueue(config, deezer_service)
    await download_queue.start()
    app.state.download_queue = download_queue

    logger.info("Deezarr started on %s:%d", config.host, config.port)
    logger.info("  Indexer:          http://%s:%d/api?t=caps", config.host, config.port)
    logger.info("  Download client:  http://%s:%d/sabnzbd/api?mode=version", config.host, config.port)
    logger.info("  Download dir:     %s", config.download_dir)
    logger.info("  Quality:          %s", config.quality)

    yield

    await download_queue.stop()
    logger.info("Deezarr stopped")


def create_app() -> FastAPI:
    config = load_config()

    app = FastAPI(title="Deezarr", version="0.1.0", lifespan=lifespan)
    app.state.config = config

    app.include_router(indexer_router)
    app.include_router(downloader_router)

    @app.get("/")
    async def root():
        return {
            "name": "deezarr",
            "version": "0.1.0",
            "status": "running",
            "indexer": "/api?t=caps",
            "download_client": "/sabnzbd/api?mode=version",
        }

    return app


def run():
    config = load_config()
    app = create_app()
    uvicorn.run(app, host=config.host, port=config.port)


if __name__ == "__main__":
    run()
