"""Compile-time structural contracts for the production and fake adapters."""

from app.adapters.clock.fake import FakeClockAdapter
from app.adapters.clock.port import ClockPort
from app.adapters.clock.system import SystemClockAdapter
from app.adapters.image.fake import FakeImageAdapter
from app.adapters.image.meta import MetaImageAdapter
from app.adapters.image.port import ImagePort
from app.adapters.language.fake import FakeLanguageAdapter
from app.adapters.language.meta import MetaLanguageAdapter
from app.adapters.language.port import LanguagePort
from app.adapters.media_fetch.fake import FakeMediaFetchAdapter
from app.adapters.media_fetch.http import HTTPMediaFetchAdapter
from app.adapters.media_fetch.port import MediaFetchPort
from app.adapters.queue.fake import FakeQueueAdapter
from app.adapters.queue.port import QueuePort
from app.adapters.queue.redis import RedisQueueAdapter
from app.adapters.storage.fake import FakeStorageAdapter
from app.adapters.storage.local import LocalStorageAdapter
from app.adapters.storage.port import StoragePort
from app.adapters.storage.s3 import S3Adapter
from app.adapters.vision.fake import FakeVisionAdapter
from app.adapters.vision.meta import MetaVisionAdapter
from app.adapters.vision.port import VisionPort

clocks: tuple[type[ClockPort], ...] = (FakeClockAdapter, SystemClockAdapter)
images: tuple[type[ImagePort], ...] = (FakeImageAdapter, MetaImageAdapter)
languages: tuple[type[LanguagePort], ...] = (FakeLanguageAdapter, MetaLanguageAdapter)
media_fetchers: tuple[type[MediaFetchPort], ...] = (FakeMediaFetchAdapter, HTTPMediaFetchAdapter)
queues: tuple[type[QueuePort], ...] = (FakeQueueAdapter, RedisQueueAdapter)
storages: tuple[type[StoragePort], ...] = (FakeStorageAdapter, LocalStorageAdapter, S3Adapter)
vision: tuple[type[VisionPort], ...] = (FakeVisionAdapter, MetaVisionAdapter)
