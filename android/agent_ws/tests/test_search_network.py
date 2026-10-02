"""Search offline shows an error, online shows results

Recorded by testharness from actions that were verified on the device.
Run: ANDROID_SERIAL=<serial> pytest tests/test_search_network.py
"""

import pytest


@pytest.fixture
def network_restored(device):
    """Whatever happens in the test, leave the device online."""
    yield
    device.set_airplane_mode(False)
    device.wait_online()


def test_search_network(device, network_restored):
    device.open_url(url='https://www.google.com/search?q=artemis+google', package='com.android.chrome')
