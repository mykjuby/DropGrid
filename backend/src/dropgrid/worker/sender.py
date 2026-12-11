"""Opt-in sender process; independent of the read-only publication monitor."""

import asyncio
import logging
import signal
from datetime import datetime
from uuid import UUID

from asyncpg import PostgresError
from sqlalchemy.exc import SQLAlchemyError

from dropgrid.config import Settings
from dropgrid.db.session import Database
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.photos import WallPhotoUploader
from dropgrid.integrations.vk.token_storage import AccountTokenCipher, DBTokenProvider
from dropgrid.logging import configure_logging
from dropgrid.photos.images import LocalMediaStorage
from dropgrid.services.sending import CampaignSender, autostart

logger = logging.getLogger(__name__)


async def wait_for_poll(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def send_loop(sender: CampaignSender, stop: asyncio.Event, seconds: float) -> None:
    while not stop.is_set():
        try:
            await sender.tick()
        except (SQLAlchemyError, PostgresError, OSError, TimeoutError):
            logger.warning("Sender cycle interrupted; persisted phases govern recovery")
        await wait_for_poll(stop, seconds)


async def start_ready_campaigns(
    db: Database, storage: LocalMediaStorage, settings: Settings, stop: asyncio.Event
) -> None:
    checked: dict[UUID, datetime] = {}
    while not stop.is_set():
        try:
            await autostart(db.sessions, storage, settings, checked)
        except (SQLAlchemyError, PostgresError, OSError, TimeoutError):
            # No exception bodies: they can contain SQL parameters/credentials.
            logger.warning("Sender could not check for ready campaigns")
        await wait_for_poll(stop, settings.worker_poll_seconds)


async def run(settings: Settings, stop: asyncio.Event) -> None:
    db = Database(settings)
    async with VKClient(settings) as client, WallPhotoUploader(client) as uploader:
        storage = LocalMediaStorage(settings.media_storage_dir)
        sender = CampaignSender(
            db.sessions,
            client,
            DBTokenProvider(db.sessions, AccountTokenCipher(settings.app_secret_key)),
            storage,
            uploader,
        )
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(start_ready_campaigns(db, storage, settings, stop))
                for _ in range(settings.vk_sender_concurrency):
                    tasks.create_task(send_loop(sender, stop, settings.worker_poll_seconds))
        finally:
            await db.close()


async def main() -> None:
    configure_logging()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run(Settings(), stop)


if __name__ == "__main__":
    asyncio.run(main())
