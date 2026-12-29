"""
cctvQL Camera Health Monitor
------------------------------
Periodically probes all registered adapters to check camera reachability,
fetches snapshots to detect black/frozen/covered feeds, and fires
notifications on status transitions.

Feed-quality checks require Pillow + numpy (the ``face`` or ``dev`` extras).
If those packages are absent the monitor still runs but skips feed analysis.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Latency threshold above which a camera is considered DEGRADED (ms)
_DEGRADED_LATENCY_MS = 5000.0

# Feed-quality thresholds
_BLACK_BRIGHTNESS_THRESHOLD = 8.0   # 0-255 mean; below this → BLACK
_FROZEN_SIMILARITY_THRESHOLD = 0.98  # hash-based: fraction of matching bits


def _imaging_available() -> bool:
    try:
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


class HealthStatus(str, Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    DEGRADED = "degraded"
    BLACK_FEED = "black_feed"
    FROZEN_FEED = "frozen_feed"
    UNKNOWN = "unknown"


# Statuses that represent a reachable but unhealthy feed
_FEED_ISSUE_STATUSES = {HealthStatus.BLACK_FEED, HealthStatus.FROZEN_FEED}


@dataclass
class CameraHealth:
    """Health record for a single camera."""

    adapter_name: str
    camera_name: str
    status: HealthStatus = HealthStatus.UNKNOWN
    last_check: datetime | None = None
    last_seen_online: datetime | None = None
    last_good_snapshot_url: str | None = None
    consecutive_failures: int = 0
    latency_ms: float | None = None
    # perceptual hash of the previous good frame (64-bit hex string)
    _prev_frame_hash: str | None = field(default=None, repr=False)
    extra: dict = field(default_factory=dict)


def _mean_brightness(image_bytes: bytes) -> float:
    """Return mean pixel brightness (0-255) of a JPEG/PNG frame."""
    import numpy as np
    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    return float(np.array(img).mean())


def _phash(image_bytes: bytes) -> str:
    """Return a 64-bit perceptual hash of a frame as a hex string."""
    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert("L").resize((8, 8))
    pixels = list(img.getdata())
    avg = sum(pixels) / len(pixels)
    bits = "".join("1" if p >= avg else "0" for p in pixels)
    return f"{int(bits, 2):016x}"


def _phash_similarity(h1: str, h2: str) -> float:
    """Fraction of matching bits between two 64-bit hex hashes."""
    n1, n2 = int(h1, 16), int(h2, 16)
    diff = bin(n1 ^ n2).count("1")
    return 1.0 - diff / 64.0


async def _fetch_snapshot(url: str, timeout: float = 10.0) -> bytes | None:
    """Download a snapshot URL and return raw bytes, or None on failure."""
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content
    except Exception as exc:
        logger.debug("HealthMonitor: snapshot fetch failed (%s): %s", url, exc)
        return None


async def _analyze_feed(
    snapshot_url: str,
    prev_hash: str | None,
) -> tuple[HealthStatus | None, str | None]:
    """
    Fetch snapshot and return (feed_status, new_hash).

    feed_status is None if the feed looks healthy, BLACK_FEED or FROZEN_FEED
    if a problem is detected.  Returns (None, None) when imaging libs are missing
    or the snapshot could not be fetched.
    """
    if not _imaging_available():
        return None, None

    data = await _fetch_snapshot(snapshot_url)
    if not data:
        return None, None

    brightness = _mean_brightness(data)
    if brightness < _BLACK_BRIGHTNESS_THRESHOLD:
        logger.debug("HealthMonitor: black frame detected (brightness=%.1f)", brightness)
        return HealthStatus.BLACK_FEED, prev_hash  # keep old hash; don't update on bad frame

    new_hash = _phash(data)

    if prev_hash is not None:
        similarity = _phash_similarity(prev_hash, new_hash)
        if similarity >= _FROZEN_SIMILARITY_THRESHOLD:
            logger.debug(
                "HealthMonitor: frozen frame detected (similarity=%.3f)", similarity
            )
            return HealthStatus.FROZEN_FEED, new_hash

    return None, new_hash


class HealthMonitor:
    """
    Background service that polls all registered adapters for camera health.

    Checks:
    1. Reachability  — calls list_cameras() and measures latency.
    2. Feed quality  — downloads a snapshot and detects black or frozen frames
                       (requires Pillow + numpy).

    Args:
        adapter_registry: The AdapterRegistry class.
        notifier_registry: The NotifierRegistry class.
        poll_interval:    Seconds between polling cycles (default: 60).
        check_feed:       Enable feed-quality analysis (default: True).
    """

    def __init__(
        self,
        adapter_registry: Any,
        notifier_registry: Any,
        poll_interval: int = 60,
        check_feed: bool = True,
    ) -> None:
        self._registry = adapter_registry
        self._notifiers = notifier_registry
        self._interval = poll_interval
        self._check_feed = check_feed
        self._health: dict[str, CameraHealth] = {}
        self._task: asyncio.Task | None = None
        self._running = False

        if check_feed and not _imaging_available():
            logger.warning(
                "HealthMonitor: feed-quality checks disabled "
                "(install Pillow + numpy via 'pip install cctvql[face]')"
            )

    async def start(self) -> None:
        """Start the background health-check polling loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="cctvql-health-monitor")
        logger.info("HealthMonitor started (poll_interval=%ds)", self._interval)

    async def stop(self) -> None:
        """Stop the background polling loop."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("HealthMonitor stopped.")

    async def _poll_loop(self) -> None:
        """Repeat health checks every self._interval seconds."""
        while self._running:
            try:
                await self._check_all()
            except Exception as exc:
                logger.error("HealthMonitor poll error: %s", exc, exc_info=True)
            await asyncio.sleep(self._interval)

    async def _check_all(self) -> None:
        """Check all adapters and cameras."""
        adapters: dict[str, Any] = {}
        try:
            if hasattr(self._registry, "_adapters"):
                adapters = dict(self._registry._adapters)
        except Exception as exc:
            logger.warning("HealthMonitor: could not read adapter registry: %s", exc)
            return

        for adapter_name, adapter in adapters.items():
            try:
                cameras = await adapter.list_cameras()
            except Exception as exc:
                logger.warning(
                    "HealthMonitor: list_cameras failed for adapter '%s': %s", adapter_name, exc
                )
                cameras = []

            for camera in cameras:
                await self._check_camera(adapter_name, adapter, camera)

    async def _check_camera(self, adapter_name: str, adapter: Any, camera: Any) -> None:
        key = f"{adapter_name}.{camera.name}"
        prev = self._health.get(
            key, CameraHealth(adapter_name=adapter_name, camera_name=camera.name)
        )
        old_status = prev.status
        now = datetime.utcnow()

        # --- Reachability check ---
        start_ts = time.monotonic()
        new_status = HealthStatus.UNKNOWN
        latency_ms: float | None = None

        try:
            await adapter.list_cameras()
            latency_ms = (time.monotonic() - start_ts) * 1000.0
            new_status = HealthStatus.DEGRADED if latency_ms > _DEGRADED_LATENCY_MS else HealthStatus.ONLINE
        except Exception:
            new_status = HealthStatus.OFFLINE

        # --- Feed-quality check (only when reachable) ---
        frame_hash = prev._prev_frame_hash
        last_good_snapshot_url = prev.last_good_snapshot_url

        if self._check_feed and new_status in (HealthStatus.ONLINE, HealthStatus.DEGRADED):
            snapshot_url = getattr(camera, "snapshot_url", None)
            if not snapshot_url:
                try:
                    snapshot_url = await adapter.get_snapshot_url(camera_name=camera.name)
                except Exception:
                    snapshot_url = None

            if snapshot_url:
                feed_status, frame_hash = await _analyze_feed(snapshot_url, frame_hash)
                if feed_status is not None:
                    new_status = feed_status
                else:
                    last_good_snapshot_url = snapshot_url

        # --- Update counters ---
        if new_status in (HealthStatus.OFFLINE, *_FEED_ISSUE_STATUSES):
            consecutive_failures = prev.consecutive_failures + 1
            last_seen_online = prev.last_seen_online
        else:
            consecutive_failures = 0
            last_seen_online = now

        self._health[key] = CameraHealth(
            adapter_name=adapter_name,
            camera_name=camera.name,
            status=new_status,
            last_check=now,
            last_seen_online=last_seen_online,
            last_good_snapshot_url=last_good_snapshot_url,
            consecutive_failures=consecutive_failures,
            latency_ms=latency_ms,
            _prev_frame_hash=frame_hash,
        )

        await self._notify_if_changed(old_status, new_status, camera.name, last_good_snapshot_url)

    async def _notify_if_changed(
        self,
        old_status: HealthStatus,
        new_status: HealthStatus,
        camera_name: str,
        last_good_snapshot_url: str | None,
    ) -> None:
        from cctvql.notifications.base import NotificationPayload

        if old_status == new_status:
            return

        if new_status == HealthStatus.OFFLINE and old_status in (
            HealthStatus.ONLINE,
            HealthStatus.DEGRADED,
            *_FEED_ISSUE_STATUSES,
        ):
            payload = NotificationPayload(
                title=f"Camera Offline: {camera_name}",
                body=f"Camera '{camera_name}' is no longer reachable.",
                camera_name=camera_name,
            )
            await self._notifiers.broadcast(payload)
            logger.warning("HealthMonitor: camera '%s' went OFFLINE", camera_name)

        elif new_status == HealthStatus.ONLINE and old_status in (
            HealthStatus.OFFLINE,
            *_FEED_ISSUE_STATUSES,
        ):
            payload = NotificationPayload(
                title=f"Camera Online: {camera_name}",
                body=f"Camera '{camera_name}' is back online.",
                camera_name=camera_name,
            )
            await self._notifiers.broadcast(payload)
            logger.info("HealthMonitor: camera '%s' came back ONLINE", camera_name)

        elif new_status == HealthStatus.BLACK_FEED and old_status not in _FEED_ISSUE_STATUSES:
            body = f"Camera '{camera_name}' feed is completely black (covered or lens blocked)."
            if last_good_snapshot_url:
                body += f" Last good frame: {last_good_snapshot_url}"
            payload = NotificationPayload(
                title=f"Black Feed: {camera_name}",
                body=body,
                camera_name=camera_name,
            )
            await self._notifiers.broadcast(payload)
            logger.warning("HealthMonitor: camera '%s' has a BLACK feed", camera_name)

        elif new_status == HealthStatus.FROZEN_FEED and old_status not in _FEED_ISSUE_STATUSES:
            body = f"Camera '{camera_name}' feed appears frozen (no movement detected)."
            if last_good_snapshot_url:
                body += f" Last good frame: {last_good_snapshot_url}"
            payload = NotificationPayload(
                title=f"Frozen Feed: {camera_name}",
                body=body,
                camera_name=camera_name,
            )
            await self._notifiers.broadcast(payload)
            logger.warning("HealthMonitor: camera '%s' has a FROZEN feed", camera_name)

    def get_status(self) -> list[CameraHealth]:
        """Return all CameraHealth records."""
        return list(self._health.values())

    def get_status_dict(self) -> list[dict]:
        """Return serializable camera health status list."""
        result = []
        for h in self._health.values():
            result.append(
                {
                    "adapter_name": h.adapter_name,
                    "camera_name": h.camera_name,
                    "status": h.status.value,
                    "last_check": h.last_check.isoformat() if h.last_check else None,
                    "last_seen_online": (
                        h.last_seen_online.isoformat() if h.last_seen_online else None
                    ),
                    "last_good_snapshot_url": h.last_good_snapshot_url,
                    "consecutive_failures": h.consecutive_failures,
                    "latency_ms": h.latency_ms,
                }
            )
        return result
