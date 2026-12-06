import os
import sys

# Add the app directory to sys.path so `from detect import ...` and
# `from sync import ...` resolve the same way they do inside the container.
APP_DIR = os.path.join(
    os.path.dirname(__file__), os.pardir, "photosync", "rootfs", "app"
)
sys.path.insert(0, os.path.abspath(APP_DIR))


import pytest
from unittest import mock


@pytest.fixture(autouse=True)
def _fake_mounted_drive(request):
    """Tests use fake mount paths like /mnt/usb. Treat them as mounted USB
    drives unless a test opts out with @pytest.mark.real_mount_check."""
    if request.node.get_closest_marker("real_mount_check"):
        yield
        return
    import sync
    real_stat = sync.os.stat

    def _stat(path, *a, **kw):
        try:
            return real_stat(path, *a, **kw)
        except OSError:
            return mock.MagicMock(st_dev=1)

    with mock.patch.object(sync, "_drive_mounted", return_value=True), \
         mock.patch.object(sync.os, "stat", side_effect=_stat):
        yield


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_mount_check: run with the real _drive_mounted check")
