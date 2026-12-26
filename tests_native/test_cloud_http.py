"""Minimal Weber companion HTTPS client contracts."""

from __future__ import annotations

import gzip
import io
import json
import time
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from custom_components.weber_connect import weber_cloud as cloud
from custom_components.weber_connect.support import error_category
from custom_components.weber_connect.weber_cloud import (
    CloudConfig,
    WeberCloudAuthError,
    WeberCloudClient,
    WeberCloudError,
    WeberCloudTokenError,
    resolve_associated_appliance_id,
)

DEVICE_ID = "11" * 16
APPLIANCE_ID = "22" * 16


def test_cloud_config_generates_and_validates_only_runtime_credentials() -> None:
    generated = CloudConfig.generate(DEVICE_ID)
    assert generated.device_id == DEVICE_ID
    assert len(generated.device_password) == 32
    assert generated.appliance_id is None

    parsed = CloudConfig.from_mapping(
        {
            "device_id": DEVICE_ID.upper(),
            "device_password": "password",
            "appliance_id": APPLIANCE_ID.upper(),
            "temperature_unit": "unused legacy option",
        }
    )
    assert parsed == CloudConfig(DEVICE_ID, "password", APPLIANCE_ID)

    assert len(CloudConfig.generate("invalid").device_id) == 32
    with pytest.raises(ValueError, match="device ID"):
        CloudConfig.from_mapping({"device_id": "bad", "device_password": "x"})
    with pytest.raises(ValueError, match="password"):
        CloudConfig.from_mapping({"device_id": DEVICE_ID, "device_password": ""})
    with pytest.raises(ValueError, match="appliance ID"):
        CloudConfig.from_mapping(
            {"device_id": DEVICE_ID, "device_password": "x", "appliance_id": "bad"}
        )


def test_association_resolution_never_guesses_between_multiple_hubs() -> None:
    assert resolve_associated_appliance_id([{"oven_id": APPLIANCE_ID}]) == APPLIANCE_ID
    assert (
        resolve_associated_appliance_id(
            [{"oven_id": APPLIANCE_ID}, {"appliance_id": "33" * 16}],
            APPLIANCE_ID,
        )
        == APPLIANCE_ID
    )
    assert (
        resolve_associated_appliance_id([{"oven_id": APPLIANCE_ID}, {"appliance_id": "33" * 16}])
        is None
    )
    assert resolve_associated_appliance_id([{"oven_id": "invalid"}, {"id": 4}]) is None


def test_known_oven_id_survives_conflicting_generic_id_field() -> None:
    assert (
        resolve_associated_appliance_id([{"oven_id": APPLIANCE_ID, "id": "33" * 16}], APPLIANCE_ID)
        == APPLIANCE_ID
    )


def test_authenticate_builds_companion_registration_and_caches_token() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    payload = {"token": {"access_token": "token", "expires_in": 3600}}
    with patch.object(client, "_open", return_value=json.dumps(payload).encode()) as open_request:
        assert client.authenticate() == "token"
    request = open_request.call_args.args[0]
    assert request.full_url.endswith("/2/devices/register")
    assert request.method == "POST"
    body = json.loads(bytes(request.data).decode())
    assert body["device_id"] == DEVICE_ID
    assert body["password"] == "password"
    assert body["device_type"] == "companion"
    assert client.token() == "token"

    client.close()
    assert client._token is None


def test_token_refresh_and_invalid_authentication_payload() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    client._token = "expired"
    client._token_expiry = time.time() - 1
    with patch.object(client, "authenticate", return_value="fresh") as authenticate:
        assert client.token() == "fresh"
    authenticate.assert_called_once_with()

    with patch.object(client, "_open", return_value=b"{}"):
        with pytest.raises(WeberCloudAuthError, match="access token"):
            client.authenticate()


def test_associated_appliances_filters_rows_and_authorizes_request() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    client._token = "token"
    client._token_expiry = time.time() + 3600
    payload = {"devices": [{"oven_id": APPLIANCE_ID}, "invalid"]}
    with patch.object(client, "_open", return_value=json.dumps(payload).encode()) as open_request:
        assert client.associated_appliances() == [{"oven_id": APPLIANCE_ID}]
    request = open_request.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer token"

    with patch.object(client, "_open", return_value=b"[]"):
        with pytest.raises(WeberCloudError, match="unexpected"):
            client.associated_appliances()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"success":true,"connection_state":"online"}', "online"),
        (b'{"success":true,"connection_state":"offline"}', "offline"),
        (b'{"success":false,"connection_state":"online"}', None),
        (b'{"success":1,"connection_state":"online"}', None),
        (b'{"success":true,"connection_state":"unexpected private value"}', None),
        (b'{"success":true,"connection_state":[]}', None),
        (b"[]", None),
        (b"", None),
    ],
)
def test_wake_messaging_uses_https_and_bearer_token(body: bytes, expected: str | None) -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    client._token = "token"
    client._token_expiry = time.time() + 3600
    with patch.object(client, "_open", return_value=body) as open_request:
        assert client.wake_messaging(APPLIANCE_ID) == expected
    request = open_request.call_args.args[0]
    assert request.full_url.startswith("https://messaging.walker-cloud.com/")
    assert request.get_header("Authorization") == "Bearer token"
    with pytest.raises(ValueError, match="appliance ID"):
        client.wake_messaging("bad")


class FakeResponse:
    def __init__(self, body: bytes, *, encoding: str | None = None) -> None:
        self.body = body
        self.headers = {"Content-Encoding": encoding} if encoding else {}

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        return self.body if size < 0 else self.body[:size]


def test_client_defers_opener_initialization_until_request() -> None:
    opener = type(
        "FakeOpener",
        (),
        {"open": lambda _self, _request, **_kwargs: FakeResponse(b"{}")},
    )()
    with patch.object(cloud.urllib.request, "build_opener", return_value=opener) as build_opener:
        client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
        build_opener.assert_not_called()

        assert client._open(urllib.request.Request("https://api.walker-cloud.com/test")) == b"{}"

    build_opener.assert_called_once()
    handler = build_opener.call_args.args[0]
    assert isinstance(handler, cloud._SameOriginRedirectHandler)
    request = urllib.request.Request("https://api.walker-cloud.com/start")
    with pytest.raises(WeberCloudError, match="cross-origin"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://messaging.walker-cloud.com/next"
        )


def test_open_enforces_trusted_https_origins_and_decodes_gzip() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    with pytest.raises(WeberCloudError, match="untrusted"):
        client._open(urllib.request.Request("http://example.com"))
    with pytest.raises(WeberCloudError, match="untrusted"):
        client._open(urllib.request.Request("https://example.com"))

    compressed = gzip.compress(b'{"ok": true}')
    with patch.object(
        client._opener,
        "open",
        return_value=FakeResponse(compressed, encoding="gzip"),
    ) as open_request:
        assert (
            client._open(urllib.request.Request("https://api.walker-cloud.com/test"))
            == b'{"ok": true}'
        )
    assert open_request.call_args.kwargs["timeout"] == client.timeout


def test_redirects_must_remain_on_the_exact_https_origin() -> None:
    handler = cloud._SameOriginRedirectHandler()
    request = urllib.request.Request("https://api.walker-cloud.com/start")
    request.add_header("Authorization", "Bearer secret")

    redirected = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://api.walker-cloud.com/next",
    )
    assert redirected.get_header("Authorization") == "Bearer secret"

    for target in (
        "http://api.walker-cloud.com/next",
        "https://messaging.walker-cloud.com/next",
        "https://api.walker-cloud.com:444/next",
        "https://attacker@example.com/next",
    ):
        with pytest.raises(WeberCloudError, match=r"redirect|untrusted"):
            handler.redirect_request(request, None, 302, "Found", {}, target)


def test_open_bounds_raw_and_expanded_gzip_responses() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    request = urllib.request.Request("https://api.walker-cloud.com/test")

    for response in (
        FakeResponse(b"x" * (cloud.MAX_RESPONSE_BYTES + 1)),
        FakeResponse(
            gzip.compress(b"x" * (cloud.MAX_RESPONSE_BYTES + 1)),
            encoding="gzip",
        ),
    ):
        with patch.object(client._opener, "open", return_value=response):
            with pytest.raises(WeberCloudError, match="oversized"):
                client._open(request)

    with patch.object(
        client._opener,
        "open",
        return_value=FakeResponse(b"not-gzip", encoding="GZip"),
    ):
        with pytest.raises(WeberCloudError, match="invalid gzip"):
            client._open(request)


def test_open_normalizes_http_auth_server_and_network_errors() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    client._token = "token"
    for code, error_type in (
        (401, WeberCloudAuthError),
        (403, WeberCloudAuthError),
        (500, WeberCloudError),
    ):
        error = urllib.error.HTTPError(
            "https://api.walker-cloud.com/test",
            code,
            "error",
            {},
            io.BytesIO(b"detail"),
        )
        with patch.object(client._opener, "open", side_effect=error):
            with pytest.raises(error_type, match=str(code)) as raised:
                client._open(urllib.request.Request("https://api.walker-cloud.com/test"))
            assert "detail" not in str(raised.value)
            assert not isinstance(raised.value, WeberCloudTokenError)
    assert client._token is None

    # Only a refused bearer token, not refused credentials, is worth replacing.
    request = urllib.request.Request("https://api.walker-cloud.com/test")
    request.add_header("Authorization", "Bearer revoked")
    error = urllib.error.HTTPError(request.full_url, 401, "error", {}, io.BytesIO(b"detail"))
    with patch.object(client._opener, "open", side_effect=error):
        with pytest.raises(WeberCloudTokenError, match="401"):
            client._open(request)

    # The system's own text can name a private proxy or address.
    for failure, category in (
        (OSError("proxy.private.example"), "cloud_unreachable"),
        (urllib.error.URLError(ConnectionRefusedError("10.0.0.5")), "cloud_unreachable"),
        (urllib.error.URLError("proxy.private.example"), "cloud_unreachable"),
        (urllib.error.URLError(TimeoutError("10.0.0.5")), "timeout"),
        (TimeoutError("10.0.0.5"), "timeout"),
    ):
        with patch.object(client._opener, "open", side_effect=failure):
            with pytest.raises(WeberCloudError) as raised:
                client._open(urllib.request.Request("https://api.walker-cloud.com/test"))
        text = str(raised.value)
        assert error_category(text) == category
        assert "private" not in text and "10.0.0.5" not in text
        assert "Check Home Assistant's internet connection" in text


def test_request_payload_rejects_invalid_json_and_scalar_payloads() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    with patch.object(client, "_open", return_value=b"not-json"):
        with pytest.raises(WeberCloudError, match="invalid JSON"):
            client._request_payload("GET", "/test", authenticated=False)
    with patch.object(client, "_open", return_value=b"42"):
        with pytest.raises(WeberCloudError, match="unexpected"):
            client._request_payload("GET", "/test", authenticated=False)


@pytest.mark.parametrize("url", ["https://api.walker-cloud.com:bad", "https://[broken"])
def test_malformed_origin_is_reported_as_cloud_error(url: str) -> None:
    with pytest.raises(WeberCloudError, match="malformed"):
        cloud._https_origin(url)


def test_redirect_handler_rejects_unsupported_parent_result() -> None:
    handler = cloud._SameOriginRedirectHandler()
    request = urllib.request.Request("https://api.walker-cloud.com/start")
    with patch.object(urllib.request.HTTPRedirectHandler, "redirect_request", return_value=None):
        with pytest.raises(WeberCloudError, match="unsupported"):
            handler.redirect_request(request, None, 302, "Found", {}, request.full_url)


@pytest.mark.parametrize("key", ["oven_id", "appliance_id", "device_id", "id"])
def test_unmatched_expected_appliance_rejects_unique_unrelated_association(key: str) -> None:
    assert resolve_associated_appliance_id([{key: APPLIANCE_ID}], "33" * 16) is None


def test_plain_response_and_transport_properties() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    assert client.messaging_host == cloud.MESSAGING_HOST
    assert client.user_agent == cloud.USER_AGENT
    with patch.object(client._opener, "open", return_value=FakeResponse(b"{}")):
        assert client._open(urllib.request.Request("https://api.walker-cloud.com/test")) == b"{}"


def test_refresh_threshold_and_close_invalidate_cached_credentials() -> None:
    client = WeberCloudClient(CloudConfig(DEVICE_ID, "password"))
    with patch.object(cloud.time, "time", return_value=1000):
        assert client.token_needs_refresh()
        client._token = "cached"
        client._token_expiry = 1061
        assert not client.token_needs_refresh()
        client._token_expiry = 1060
        assert client.token_needs_refresh()
        client.close()
        assert client.token_needs_refresh()
        assert client._token_expiry == 0
