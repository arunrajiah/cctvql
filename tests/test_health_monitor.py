"""Tests for cctvql.core.health_monitor — reachability and feed-quality checks."""

from __future__ import annotations

import io
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cctvql.core.health_monitor import (
    HealthMonitor,
    HealthStatus,
    _mean_brightness,
    _phash,
    _phash_similarity,
    _analyze_feed,
    _imaging_available,
)
from cctvql.core.schema import Camera, CameraStatus


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_jpeg(brightness: int = 128, width: int = 8, height: int = 8) -> bytes:
    """Create a tiny solid-colour JPEG for testing."""
    try:
        from PIL import Image
        img = Image.new("RGB", (width, height), color=(brightness, brightness, brightness))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=95)
        return buf.getvalue()
    except ImportError:
        pytest.skip("Pillow not installed")


def _make_registry(*cameras: Camera, adapter_name: str = "test") -> MagicMock:
    adapter = MagicMock()
    adapter.list_cameras = AsyncMock(return_value=list(cameras))
    adapter.get_snapshot_url = AsyncMock(return_value=None)
    registry = MagicMock()
    registry._adapters = {adapter_name: adapter}
    return registry, adapter


def _make_notifiers() -> MagicMock:
    notifiers = MagicMock()
    notifiers.broadcast = AsyncMock()
    return notifiers


def _make_camera(name: str = "cam1", snapshot_url: str | None = None) -> Camera:
    return Camera(
        id=name,
        name=name,
        status=CameraStatus.ONLINE,
        snapshot_url=snapshot_url,
    )


# ---------------------------------------------------------------------------
# Unit tests for image helpers (skipped if Pillow/numpy absent)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
class TestImageHelpers:
    def test_black_frame_brightness(self):
        data = _make_jpeg(brightness=0)
        assert _mean_brightness(data) < 8.0

    def test_bright_frame_brightness(self):
        data = _make_jpeg(brightness=200)
        assert _mean_brightness(data) > 8.0

    def test_identical_frames_high_similarity(self):
        data = _make_jpeg(brightness=128)
        h1 = _phash(data)
        h2 = _phash(data)
        assert _phash_similarity(h1, h2) == 1.0

    def test_different_frames_low_similarity(self):
        h1 = _phash(_make_jpeg(brightness=0))
        h2 = _phash(_make_jpeg(brightness=255))
        assert _phash_similarity(h1, h2) < 0.98


# ---------------------------------------------------------------------------
# _analyze_feed
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
async def test_analyze_feed_black():
    black = _make_jpeg(brightness=0)
    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=black)):
        status, _ = await _analyze_feed("http://cam/snap.jpg", prev_hash=None)
    assert status == HealthStatus.BLACK_FEED


@pytest.mark.asyncio
@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
async def test_analyze_feed_frozen():
    frame = _make_jpeg(brightness=128)
    # Compute the hash as the monitor would on the first good frame
    first_hash = _phash(frame)
    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=frame)):
        status, _ = await _analyze_feed("http://cam/snap.jpg", prev_hash=first_hash)
    assert status == HealthStatus.FROZEN_FEED


@pytest.mark.asyncio
@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
async def test_analyze_feed_healthy():
    frame1 = _make_jpeg(brightness=100)
    frame2 = _make_jpeg(brightness=200)
    h1 = _phash(frame1)
    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=frame2)):
        status, new_hash = await _analyze_feed("http://cam/snap.jpg", prev_hash=h1)
    assert status is None
    assert new_hash is not None


@pytest.mark.asyncio
async def test_analyze_feed_snapshot_fetch_failure():
    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=None)):
        status, h = await _analyze_feed("http://cam/snap.jpg", prev_hash=None)
    assert status is None
    assert h is None


# ---------------------------------------------------------------------------
# HealthMonitor integration-style tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_monitor_online():
    cam = _make_camera("cam1")
    registry, adapter = _make_registry(cam)
    notifiers = _make_notifiers()
    monitor = HealthMonitor(registry, notifiers, check_feed=False)

    await monitor._check_all()

    statuses = {h.camera_name: h.status for h in monitor.get_status()}
    assert statuses["cam1"] == HealthStatus.ONLINE


@pytest.mark.asyncio
async def test_health_monitor_offline_on_list_cameras_failure():
    cam = _make_camera("cam1")
    registry, adapter = _make_registry(cam)
    # Second call (the latency probe) raises
    adapter.list_cameras.side_effect = [
        [cam],           # first call in _check_all — succeeds, gives us the camera list
        Exception("unreachable"),  # second call inside _check_camera — marks OFFLINE
    ]
    notifiers = _make_notifiers()
    monitor = HealthMonitor(registry, notifiers, check_feed=False)

    await monitor._check_all()

    statuses = {h.camera_name: h.status for h in monitor.get_status()}
    assert statuses["cam1"] == HealthStatus.OFFLINE


@pytest.mark.asyncio
async def test_health_monitor_offline_notification_sent():
    cam = _make_camera("cam1")
    registry, adapter = _make_registry(cam)
    notifiers = _make_notifiers()
    monitor = HealthMonitor(registry, notifiers, check_feed=False)

    # Seed a previous ONLINE state so the transition fires
    from cctvql.core.health_monitor import CameraHealth
    from datetime import datetime
    monitor._health["test.cam1"] = CameraHealth(
        adapter_name="test",
        camera_name="cam1",
        status=HealthStatus.ONLINE,
        last_check=datetime.utcnow(),
    )

    adapter.list_cameras.side_effect = [
        [cam],
        Exception("gone"),
    ]

    await monitor._check_all()
    notifiers.broadcast.assert_awaited_once()
    payload = notifiers.broadcast.call_args[0][0]
    assert "Offline" in payload.title


@pytest.mark.asyncio
@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
async def test_health_monitor_black_feed_notification():
    black = _make_jpeg(brightness=0)
    cam = _make_camera("cam1", snapshot_url="http://cam/snap.jpg")
    registry, adapter = _make_registry(cam)
    notifiers = _make_notifiers()
    monitor = HealthMonitor(registry, notifiers, check_feed=True)

    # Seed a previous ONLINE state
    from cctvql.core.health_monitor import CameraHealth
    monitor._health["test.cam1"] = CameraHealth(
        adapter_name="test", camera_name="cam1", status=HealthStatus.ONLINE
    )

    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=black)):
        await monitor._check_all()

    statuses = {h.camera_name: h.status for h in monitor.get_status()}
    assert statuses["cam1"] == HealthStatus.BLACK_FEED
    notifiers.broadcast.assert_awaited_once()
    payload = notifiers.broadcast.call_args[0][0]
    assert "Black" in payload.title


@pytest.mark.asyncio
@pytest.mark.skipif(not _imaging_available(), reason="Pillow/numpy not installed")
async def test_health_monitor_frozen_feed_notification():
    frame = _make_jpeg(brightness=150)
    first_hash = _phash(frame)
    cam = _make_camera("cam1", snapshot_url="http://cam/snap.jpg")
    registry, adapter = _make_registry(cam)
    notifiers = _make_notifiers()
    monitor = HealthMonitor(registry, notifiers, check_feed=True)

    from cctvql.core.health_monitor import CameraHealth
    monitor._health["test.cam1"] = CameraHealth(
        adapter_name="test",
        camera_name="cam1",
        status=HealthStatus.ONLINE,
        _prev_frame_hash=first_hash,
    )

    with patch("cctvql.core.health_monitor._fetch_snapshot", AsyncMock(return_value=frame)):
        await monitor._check_all()

    statuses = {h.camera_name: h.status for h in monitor.get_status()}
    assert statuses["cam1"] == HealthStatus.FROZEN_FEED
    notifiers.broadcast.assert_awaited_once()
    payload = notifiers.broadcast.call_args[0][0]
    assert "Frozen" in payload.title


def test_get_status_dict_includes_new_fields():
    from cctvql.core.health_monitor import CameraHealth
    from datetime import datetime
    monitor = HealthMonitor(MagicMock(), MagicMock(), check_feed=False)
    monitor._health["x.cam"] = CameraHealth(
        adapter_name="x",
        camera_name="cam",
        status=HealthStatus.BLACK_FEED,
        last_check=datetime.utcnow(),
        last_good_snapshot_url="http://old/snap.jpg",
    )
    d = monitor.get_status_dict()
    assert d[0]["status"] == "black_feed"
    assert d[0]["last_good_snapshot_url"] == "http://old/snap.jpg"
