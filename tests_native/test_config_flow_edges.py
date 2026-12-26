"""Config-flow recovery, discovery, and options edge contracts."""

from __future__ import annotations

import asyncio
import json
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.weber_connect.bluetooth import WeberBluetoothError
from custom_components.weber_connect.config_flow import (
    _CLOUD_ASSOCIATION_MAX_WAIT,
    _CLOUD_ASSOCIATION_POLL_INTERVAL,
    _CLOUD_PROGRESS_REFRESH_INTERVAL,
    _CLOUD_REQUEST_TIMEOUT,
    OptionsFlow,
    WeberCloudAssociationPending,
    WeberConnectConfigFlow,
)
from custom_components.weber_connect.const import (
    CONF_CONNECTION,
    CONF_CONNECTION_MODE,
    CONF_PROBES,
)
from custom_components.weber_connect.models import CompanionIdentity, PairingResult
from custom_components.weber_connect.options import ConnectionMode, WeberOptions
from custom_components.weber_connect.transport_family import classify_discovery
from custom_components.weber_connect.weber_cloud import CloudConfig, WeberCloudError

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

ADDRESS = "AA:BB:CC:DD:EE:FF"
IDENTITY = CompanionIdentity("11" * 16, "33" * 64)
PAIRING = PairingResult(10, "44" * 16)


def test_cloud_association_retry_budget_is_five_minutes() -> None:
    """Keep setup's user-facing maximum aligned with its request budget."""

    assert _CLOUD_ASSOCIATION_MAX_WAIT == 300.0
    assert _CLOUD_ASSOCIATION_POLL_INTERVAL < _CLOUD_ASSOCIATION_MAX_WAIT
    assert _CLOUD_PROGRESS_REFRESH_INTERVAL == 1.0
    assert _CLOUD_REQUEST_TIMEOUT < _CLOUD_ASSOCIATION_POLL_INTERVAL


def test_smokefire_manifest_wakes_auto_discovery_for_common_name_casing() -> None:
    manifest = json.loads(
        (Path(__file__).parents[1] / "custom_components/weber_connect/manifest.json").read_text()
    )
    names = [row["local_name"] for row in manifest["bluetooth"] if "local_name" in row]
    for advertisement in ("SmokeFire 0638", "SMOKEFIRE-1A2B", "smokefire_0638"):
        assert any(fnmatchcase(advertisement, pattern) for pattern in names)


def test_cloud_countdown_formats_the_shared_deadline(hass: object) -> None:
    instance = flow(hass)
    assert instance._cloud_time_remaining() == "5:00"
    instance._cloud_deadline = 400.0
    with patch(
        "custom_components.weber_connect.config_flow._monotonic_time",
        side_effect=[100.0, 339.0, 401.0],
    ):
        assert instance._cloud_time_remaining() == "5:00"
        assert instance._cloud_time_remaining() == "1:01"
        assert instance._cloud_time_remaining() == "0:00"


def flow(hass: object) -> WeberConnectConfigFlow:
    instance = WeberConnectConfigFlow()
    instance.hass = hass  # type: ignore[assignment]
    instance.context = {}
    return instance


def test_weber_detection_and_discovery_labels_cover_adapter_and_proxy_paths(hass: object) -> None:
    instance = flow(hass)
    assert classify_discovery(SimpleNamespace(manufacturer_data={0x0DF2: b"x"}, name="Unknown"))
    assert classify_discovery(SimpleNamespace(manufacturer_data={}, name="Weber Connect Hub"))
    assert classify_discovery(SimpleNamespace(manufacturer_data=None, name="SmokeFire 0638"))
    assert classify_discovery(SimpleNamespace(manufacturer_data={}, name="SMOKEFIRE-1A2B"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="SmokeFirefly"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="SmokeFireplace"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="Smoke detector"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="June Oven"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="Connect headphones"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={}, name="Other"))

    direct = SimpleNamespace(address=ADDRESS, name=None, source="")
    assert instance._discovery_path(direct) == "Home Assistant Bluetooth"
    assert instance._discovery_label(direct) == f"Bluetooth device ({ADDRESS})"

    proxy = SimpleNamespace(address=ADDRESS, name="Weber Hub", source="proxy-source")
    scanner = SimpleNamespace(name="Patio Proxy")
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_scanner_by_source",
        return_value=scanner,
    ):
        assert instance._discovery_path(proxy) == "Patio Proxy"
        assert instance._discovery_label(proxy) == "Weber Hub · via Patio Proxy"

    proxy.name = "Weber Hub via Patio Proxy"
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_scanner_by_source",
        return_value=scanner,
    ):
        assert instance._discovery_label(proxy) == proxy.name

    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_scanner_by_source",
        return_value=SimpleNamespace(name=""),
    ):
        assert instance._discovery_path(proxy) == "Home Assistant Bluetooth"


@pytest.mark.asyncio
async def test_bluetooth_discovery_and_search_again_paths(hass: object) -> None:
    instance = flow(hass)
    discovery = SimpleNamespace(
        address=ADDRESS,
        name="Weber Hub",
        source="proxy",
        manufacturer_data={0x0DF2: b"x"},
    )
    instance.async_set_unique_id = AsyncMock()
    instance._abort_if_unique_id_configured = MagicMock()
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_scanner_by_source",
        return_value=SimpleNamespace(name="Patio Proxy"),
    ):
        result = await instance.async_step_bluetooth(discovery)  # type: ignore[arg-type]
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["path"] == "Patio Proxy"

    with patch.object(
        instance, "async_step_user", AsyncMock(return_value={"type": "done"})
    ) as user:
        assert await instance.async_step_search_again() == {"type": "done"}
        user.assert_awaited_once()


@pytest.mark.asyncio
async def test_smokefire_auto_and_manual_discovery_share_identity_filter(hass: object) -> None:
    smoke = SimpleNamespace(
        address=ADDRESS, name="SmokeFire 0638", source="", manufacturer_data=None, connectable=True
    )
    near_miss = SimpleNamespace(
        address="11:22:33:44:55:66",
        name="SmokeFireplace",
        source="",
        manufacturer_data={},
        connectable=True,
    )
    unavailable = SimpleNamespace(
        address="22:33:44:55:66:77",
        name="SmokeFire 9999",
        source="",
        manufacturer_data={},
        connectable=False,
    )
    for discovery in (near_miss, unavailable):
        instance = flow(hass)
        instance.async_set_unique_id = AsyncMock()
        result = await instance.async_step_bluetooth(discovery)  # type: ignore[arg-type]
        assert result["type"] is FlowResultType.ABORT
        instance.async_set_unique_id.assert_not_awaited()

    instance = flow(hass)
    instance.async_set_unique_id = AsyncMock()
    instance._abort_if_unique_id_configured = MagicMock()
    result = await instance.async_step_bluetooth(smoke)  # type: ignore[arg-type]
    assert result["step_id"] == "confirm"
    assert instance._address == ADDRESS

    instance = flow(hass)
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
        return_value=[near_miss, unavailable, smoke, smoke],
    ) as discover:
        result = await instance.async_step_user()
    discover.assert_called_once_with(hass, connectable=True)
    assert result["step_id"] == "user"
    assert result["data_schema"].schema
    assert next(iter(result["data_schema"].schema.values())).container == {
        ADDRESS: "SmokeFire 0638",
        "check_nearby": "Check a nearby Bluetooth device",
    }


@pytest.mark.asyncio
async def test_confirm_and_pairing_recovery_impossible_states_are_safe(hass: object) -> None:
    instance = flow(hass)
    result = await instance.async_step_confirm()
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "no_devices"

    with pytest.raises(WeberBluetoothError, match="no longer visible"):
        instance._start_pairing()

    instance._address = ADDRESS
    sentinel = MagicMock()
    instance._pairing_task = sentinel
    instance._start_pairing()
    assert instance._pairing_task is sentinel

    instance._pairing_task = None
    with pytest.raises(WeberBluetoothError, match="not ready"):
        instance._start_pairing()

    with patch.object(instance, "_start_pairing", side_effect=WeberBluetoothError("gone")):
        result = await instance.async_step_pairing()
    assert result["step_id"] == "pairing_failed"

    with patch.object(instance, "_start_pairing", return_value=None):
        result = await instance.async_step_pairing()
    assert result["step_id"] == "pairing_failed"


@pytest.mark.asyncio
async def test_pairing_and_cloud_unexpected_failures_choose_recoverable_steps(hass: object) -> None:
    instance = flow(hass)
    instance._address = ADDRESS
    failed_pairing = hass.async_create_task(asyncio.sleep(0, result=None))  # type: ignore[attr-defined]
    await failed_pairing
    failed_pairing = MagicMock()
    failed_pairing.done.return_value = True
    failed_pairing.__await__ = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    instance._pairing_task = failed_pairing
    with patch.object(instance, "_start_pairing"):
        result = await instance.async_step_pairing()
    assert result["step_id"] == "setup_failed"

    instance = flow(hass)
    failed_cloud = hass.async_create_task(asyncio.sleep(0, result=None))  # type: ignore[attr-defined]
    await failed_cloud
    failed_cloud = MagicMock()
    failed_cloud.done.return_value = True
    failed_cloud.__await__ = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    instance._cloud_task = failed_cloud
    with patch.object(instance, "_start_cloud_setup"):
        result = await instance.async_step_cloud()
    assert result["step_id"] == "setup_failed"


@pytest.mark.asyncio
async def test_cloud_companion_is_registered_before_pairing_and_can_retry(hass: object) -> None:
    instance = flow(hass)
    instance._address = ADDRESS

    client = MagicMock()
    with patch(
        "custom_components.weber_connect.config_flow.WeberCloudClient",
        return_value=client,
    ):
        instance._start_cloud_preparation()
        task = instance._cloud_prepare_task
        assert task is not None
        instance._start_cloud_preparation()
        assert instance._cloud_prepare_task is task
        await task

    assert instance._identity is not None
    assert instance._cloud_config is not None
    client.authenticate.assert_called_once()
    client.close.assert_called_once()

    missing = flow(hass)
    with pytest.raises(WeberCloudError, match="not generated"):
        await missing._async_prepare_cloud_companion()

    pending = hass.async_create_task(asyncio.sleep(3600))  # type: ignore[attr-defined]
    instance._cloud_prepare_task = pending
    with patch.object(instance, "_start_cloud_preparation"):
        result = await instance.async_step_preparing()
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_task"] is pending
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)

    instance._cloud_prepare_task = None

    async def fail_preparation() -> None:
        raise WeberCloudError("offline")

    failed = hass.async_create_task(fail_preparation())  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    instance._cloud_prepare_task = failed
    with patch.object(instance, "_start_cloud_preparation"):
        result = await instance.async_step_preparing()
    assert result["step_id"] == "cloud_preparation_failed"

    async def fail_unexpectedly() -> None:
        raise RuntimeError("boom")

    unexpected = hass.async_create_task(fail_unexpectedly())  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    instance._cloud_prepare_task = unexpected
    with patch.object(instance, "_start_cloud_preparation"):
        result = await instance.async_step_preparing()
    assert result["step_id"] == "setup_failed"

    with patch.object(
        instance,
        "async_step_preparing",
        AsyncMock(return_value={"type": "retrying"}),
    ) as retry:
        assert await instance.async_step_retry_preparation() == {"type": "retrying"}
        retry.assert_awaited_once()

    instance._cloud_task = None
    await instance._async_wait_for_cloud_progress(0)


@pytest.mark.asyncio
async def test_cloud_setup_missing_state_eventual_timeout_and_close(hass: object) -> None:
    instance = flow(hass)
    with pytest.raises(WeberCloudError, match="Physical pairing"):
        await instance._async_cloud_setup()

    instance._address = ADDRESS
    instance._identity = IDENTITY
    instance._pairing_result = PAIRING
    instance._cloud_config = CloudConfig.generate(IDENTITY.companion_id)
    client = MagicMock()
    client.authenticate.return_value = "token"
    client.associated_appliances.return_value = []
    with (
        patch("custom_components.weber_connect.config_flow.WeberCloudClient", return_value=client),
        patch.object(instance, "_async_wait_for_cloud_association", AsyncMock(return_value=None)),
    ):
        with pytest.raises(WeberCloudError, match="has not finished"):
            await instance._async_cloud_setup()
    client.close.assert_called_once()

    immediate_hass = SimpleNamespace(
        async_add_executor_job=AsyncMock(side_effect=lambda target, *args: target(*args))
    )
    instance.hass = immediate_hass  # type: ignore[assignment]
    with (
        patch("custom_components.weber_connect.config_flow.asyncio.sleep", AsyncMock()) as sleep,
        patch(
            "custom_components.weber_connect.config_flow._monotonic_time",
            side_effect=[0.0, 5.0],
        ),
    ):
        assert (
            await instance._async_wait_for_cloud_association(
                client,
                PAIRING.appliance_id,
                deadline=10.0,
            )
            is None
        )
    assert sleep.await_count == 1


@pytest.mark.asyncio
async def test_cloud_progress_missing_task_known_error_and_idempotent_start(hass: object) -> None:
    instance = flow(hass)
    with patch.object(instance, "_start_cloud_setup", return_value=None):
        result = await instance.async_step_cloud()
    assert result["step_id"] == "setup_failed"

    async def fail() -> dict[str, object]:
        raise WeberCloudError("offline")

    task = hass.async_create_task(fail())  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    instance._cloud_task = task
    with patch.object(instance, "_start_cloud_setup"):
        result = await instance.async_step_cloud()
    assert result["step_id"] == "cloud_unavailable"

    async def wait_for_association() -> dict[str, object]:
        raise WeberCloudAssociationPending("not linked")

    task = hass.async_create_task(wait_for_association())  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    instance._cloud_task = task
    with patch.object(instance, "_start_cloud_setup"):
        result = await instance.async_step_cloud()
    assert result["step_id"] == "cloud_not_linked"

    sentinel = MagicMock()
    instance._cloud_task = sentinel
    instance._start_cloud_setup()
    assert instance._cloud_task is sentinel

    pending = hass.async_create_task(asyncio.sleep(3600))  # type: ignore[attr-defined]
    instance._cloud_task = pending
    instance._cloud_deadline = 400.0
    with (
        patch.object(instance, "_start_cloud_setup"),
        patch(
            "custom_components.weber_connect.config_flow._monotonic_time",
            return_value=339.0,
        ),
    ):
        result = await instance.async_step_cloud()
    assert result["description_placeholders"] == {"remaining": "1:01"}
    progress_task = result["progress_task"]
    assert progress_task is not pending
    await progress_task

    with (
        patch.object(instance, "_start_cloud_setup"),
        patch(
            "custom_components.weber_connect.config_flow._monotonic_time",
            return_value=340.0,
        ),
    ):
        result = await instance.async_step_cloud()
    assert result["description_placeholders"] == {"remaining": "1:00"}
    assert result["progress_task"] is not progress_task
    pending.cancel()
    await asyncio.gather(pending, result["progress_task"], return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_menus_reset_complete_and_options(hass: object) -> None:
    instance = flow(hass)
    pairing_failed = await instance.async_step_pairing_failed()
    assert pairing_failed["menu_options"] == [
        "retry_pairing",
        "choose_hub",
        "support",
    ]
    assert pairing_failed["description_placeholders"] == {
        "reason": "The pairing connection ended before setup finished."
    }
    assert (await instance.async_step_cloud_preparation_failed())["menu_options"] == [
        "retry_preparation",
        "start_over",
        "support",
    ]
    assert (await instance.async_step_cloud_not_linked())["menu_options"] == [
        "retry_cloud",
        "start_over",
        "support",
    ]
    assert (await instance.async_step_cloud_unavailable())["menu_options"] == [
        "retry_cloud",
        "start_over",
        "support",
    ]
    assert (await instance.async_step_setup_failed())["menu_options"] == ["start_over", "support"]

    instance._address = ADDRESS
    instance._identity = IDENTITY
    instance._pairing_result = PAIRING
    instance._entry_data = {"ready": True}
    with patch.object(instance, "async_step_user", AsyncMock(return_value={"type": "user"})):
        assert await instance.async_step_choose_hub() == {"type": "user"}
    assert instance._address is None
    assert instance._identity is None
    assert instance._entry_data is None

    instance._address = ADDRESS
    with patch.object(instance, "async_step_user", AsyncMock(return_value={"type": "user"})):
        assert await instance.async_step_start_over() == {"type": "user"}

    with patch.object(
        instance, "async_step_setup_failed", AsyncMock(return_value={"type": "failed"})
    ):
        assert await instance.async_step_complete() == {"type": "failed"}

    instance._entry_data = {"ready": True}
    instance._name = "Hub"
    with patch.object(instance, "async_create_entry", return_value={"type": "created"}) as create:
        assert await instance.async_step_complete() == {"type": "created"}
        create.assert_called_once_with(title="Hub", data={"ready": True})

    cancellable = flow(hass)
    tasks = [
        hass.async_create_task(asyncio.sleep(3600))  # type: ignore[attr-defined]
        for _index in range(4)
    ]
    (
        cancellable._cloud_prepare_task,
        cancellable._pairing_task,
        cancellable._cloud_task,
        cancellable._cloud_progress_task,
    ) = tasks  # type: ignore[assignment]
    cancellable.async_remove()
    assert all(task.cancelling() for task in tasks)
    await asyncio.gather(*tasks, return_exceptions=True)

    options = OptionsFlow()
    options.hass = hass  # type: ignore[assignment]
    with patch.object(
        OptionsFlow,
        "config_entry",
        new_callable=PropertyMock,
        return_value=SimpleNamespace(
            options=WeberOptions().as_dict(), unique_id="hub", entry_id="entry", data={}
        ),
    ):
        form = await options.async_step_init()
    assert form["type"] is FlowResultType.FORM
    submitted = {
        CONF_CONNECTION: {
            CONF_CONNECTION_MODE: ConnectionMode.PHONE_AND_HOME_ASSISTANT,
        },
        CONF_PROBES: {},
    }
    with (
        patch.object(
            OptionsFlow,
            "config_entry",
            new_callable=PropertyMock,
            return_value=SimpleNamespace(
                options=WeberOptions().as_dict(), unique_id="hub", entry_id="entry", data={}
            ),
        ),
        patch.object(options, "async_create_entry", return_value={"type": "created"}) as create,
    ):
        assert await options.async_step_init(submitted) == {"type": "created"}
        create.assert_called_once_with(title="", data=WeberOptions().as_dict())


@pytest.mark.asyncio
async def test_unload_failure_keeps_transport_running(hass: object) -> None:
    """A platform refusing unload still needs its entry's transport."""
    from custom_components.weber_connect import async_unload_entry

    revoke = MagicMock()
    coordinator = SimpleNamespace(
        async_close=AsyncMock(),
        cloud_session=SimpleNamespace(controls=SimpleNamespace(revoke=revoke)),
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(coordinator=coordinator))
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        assert await async_unload_entry(hass, entry) is False
    coordinator.async_close.assert_not_awaited()
    revoke.assert_called_once_with()


@pytest.mark.asyncio
async def test_selected_hub_disappearing_discards_stale_evidence(hass: object) -> None:
    instance = flow(hass)
    instance.async_set_unique_id = AsyncMock()
    instance._address = "11:11:11:11:11:11"
    instance._transport_evidence = classify_discovery(
        SimpleNamespace(name="Weber Connect Hub", manufacturer_data={})
    )
    instance._identity = IDENTITY
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
        return_value=[],
    ):
        result = await instance.async_step_user({"address": ADDRESS})
    assert result["step_id"] == "no_devices"
    assert instance._address is None
    assert instance._transport_evidence is None
    assert instance._identity is None
    instance.async_set_unique_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_preparation_retry_preserves_companion_credentials(hass: object) -> None:
    instance = flow(hass)
    instance._identity = IDENTITY
    config = CloudConfig.generate(IDENTITY.companion_id)
    instance._cloud_config = config
    with patch.object(instance, "_async_prepare_cloud_companion", AsyncMock()) as prepare:
        instance._start_cloud_preparation()
        await instance._cloud_prepare_task
    prepare.assert_awaited_once()
    assert instance._identity is IDENTITY
    assert instance._cloud_config is config
    instance._cloud_prepare_task = None
    with patch.object(instance, "_start_cloud_preparation"):
        result = await instance.async_step_preparing()
    assert result["step_id"] == "setup_failed"


@pytest.mark.asyncio
async def test_cloud_progress_reuses_pending_tick_without_deadline(hass: object) -> None:
    instance = flow(hass)
    pending = hass.async_create_task(asyncio.sleep(3600))
    instance._cloud_task = pending
    tick = instance._cloud_progress_tick()
    assert instance._cloud_progress_tick() is tick
    assert instance._cloud_deadline is None
    pending.cancel()
    await asyncio.gather(pending, tick, return_exceptions=True)


@pytest.mark.asyncio
async def test_cloud_setup_requires_prepared_credentials(hass: object) -> None:
    instance = flow(hass)
    instance._address = ADDRESS
    instance._identity = IDENTITY
    instance._pairing_result = PAIRING
    with pytest.raises(WeberCloudError, match="not prepared"):
        await instance._async_cloud_setup()


@pytest.mark.asyncio
async def test_cloud_retry_discards_expired_progress_but_retains_pairing(hass: object) -> None:
    instance = flow(hass)
    instance._identity = IDENTITY
    instance._pairing_result = PAIRING
    completed = hass.async_create_task(asyncio.sleep(0))
    await completed
    instance._cloud_task = completed
    instance._cloud_progress_task = completed
    instance._cloud_deadline = 1.0
    with patch.object(instance, "async_step_cloud", AsyncMock(return_value={"type": "retry"})):
        assert await instance.async_step_retry_cloud() == {"type": "retry"}
    assert instance._cloud_task is None
    assert instance._cloud_progress_task is None
    assert instance._cloud_deadline is None
    assert instance._identity is IDENTITY
    assert instance._pairing_result is PAIRING


@pytest.mark.asyncio
async def test_reauth_keeps_stored_transport_evidence_while_bluetooth_starts(hass: object) -> None:
    """A transient Bluetooth startup error must not erase stored model evidence."""
    from custom_components.weber_connect.const import (
        CONF_TRANSPORT_FAMILY,
        CONF_VERIFY_GATT_FAMILY,
    )
    from custom_components.weber_connect.transport_family import TransportFamily

    instance = flow(hass)
    entry = SimpleNamespace(
        data={
            "address": ADDRESS,
            CONF_TRANSPORT_FAMILY: TransportFamily.SABER.value,
            CONF_VERIFY_GATT_FAMILY: False,
        },
        title="Stored Hub",
        unique_id=ADDRESS,
        entry_id="stored-entry",
    )
    with (
        patch.object(instance, "_get_repair_entry", return_value=entry),
        patch.object(instance, "_async_in_progress", return_value=False),
        patch.object(instance, "async_set_unique_id", AsyncMock()),
        patch.object(
            instance,
            "async_step_reauth_confirm",
            AsyncMock(return_value={"type": "form"}),
        ),
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            side_effect=RuntimeError("Bluetooth is still starting"),
        ),
    ):
        assert await instance._async_begin_repair() == {"type": "form"}

    assert instance._transport_evidence.family is TransportFamily.SABER
    assert instance._transport_evidence.verify_gatt_family is False
