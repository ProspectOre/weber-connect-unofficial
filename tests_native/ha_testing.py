"""Home Assistant's test helpers, under one name for every supported version.

Home Assistant publishes pytest-homeassistant from 2026.11. Older versions need
the retired pytest-homeassistant-custom-component. The two can't be installed together.
"""

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        mock_restore_cache_with_extra_data,
    )
except ModuleNotFoundError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        mock_restore_cache_with_extra_data,
    )

__all__ = ["MockConfigEntry", "mock_restore_cache_with_extra_data"]
