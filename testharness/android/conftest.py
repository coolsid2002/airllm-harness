"""pytest fixtures for generated Android tests. Set ANDROID_SERIAL to pick a device."""

import pytest

from droid import Device


@pytest.fixture
def device():
    return Device()
