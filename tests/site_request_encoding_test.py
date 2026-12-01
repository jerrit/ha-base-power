"""Request bytes and parsers checked against a live Base Power account.

Fixtures are synthetic. They follow the observed field layout and do not
contain a real address, account id, or captured payload.
"""

from __future__ import annotations

import asyncio
import struct
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_ROOT = Path(__file__).resolve().parents[1]
_PKG = "custom_components.base_power"


from custom_components.base_power import api as _api  # noqa: E402
from custom_components.base_power import auth as _auth  # noqa: E402

BasePowerApiClient = _api.BasePowerApiClient
local_day_interval = _api.local_day_interval
summarize_recent_usage = _api.summarize_recent_usage

ADDRESS = "loc-1"
ADDRESS_BYTES = bytes.fromhex("0a056c6f632d31")
NUMERIC_BYTES = bytes.fromhex("089601")  # field 1 varint 150, nothing else
ZONE = "America/Chicago"
# 2026-10-28 12:00 in Chicago is after local midnight (05:00 UTC).
NOW = datetime(2026, 10, 28, 12, 0, tzinfo=ZoneInfo(ZONE))
HOUR_BEFORE = int(datetime(2026, 10, 28, 4, 0, tzinfo=UTC).timestamp())
HOUR_MIDNIGHT = int(datetime(2026, 10, 28, 5, 0, tzinfo=UTC).timestamp())
HOUR_LATER = int(datetime(2026, 10, 28, 6, 0, tzinfo=UTC).timestamp())


class RecordingClient(BasePowerApiClient):
    """Capture protobuf bodies without opening a socket."""

    def __init__(self, responses: list) -> None:
        super().__init__(session=None)
        self._responses = list(responses)
        self.calls: list[tuple[str, bytes, bool]] = []

    async def _invoke(
        self, method: str, payload: bytes = b"", *, optional: bool = False, service: str = ""
    ):
        self.calls.append((method, bytes(payload), optional))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            return item
        return item, True


def _run(coro):
    return asyncio.run(coro)


def _len_field(field_number: int, payload: bytes) -> bytes:
    tag = (field_number << 3) | 2
    return _api._encode_varint(tag) + _api._encode_varint(len(payload)) + payload


def _timestamp(field_number: int, seconds: int) -> bytes:
    return _len_field(field_number, b"\x08" + _api._encode_varint(seconds))


def _packed(field_number: int, values: list[float]) -> bytes:
    return _len_field(field_number, b"".join(struct.pack("<f", value) for value in values))


def _recent_point(timestamp: int, kw: float) -> bytes:
    encoded = _api._encode_varint(timestamp)
    assert len(encoded) == 5
    body = b"\x0a\x06\x08" + encoded + b"\x15" + struct.pack("<f", kw)
    assert len(body) == 13
    return b"\x0a\x0d" + body


def _energy_body(grid: list[float], solar: list[float], stamps: list[int]) -> bytes:
    parts = [b"\x18\x01"]  # field 3 varint, ignored
    parts.append(_len_field(1, b"2026-01-01 00:00:00"))
    parts.append(_packed(2, grid))
    parts.append(_packed(4, solar))
    parts.extend(_timestamp(5, stamp) for stamp in stamps)
    return b"".join(parts)


def test_daily_average_interval_is_today_total_over_count():
    share = 15.422 / 44
    points = [
        {"timestamp": HOUR_LATER + index, "kwh": share, "watts": 1}
        for index in range(44)
    ]
    summary = summarize_recent_usage(points, ZONE, NOW)
    assert summary["intervals_today"] == 44
    assert summary["daily_total_kwh"] == 15.422
    assert summary["daily_avg_kwh"] == round(15.422 / 44, 3)
    assert abs(summary["daily_avg_kwh"] - 0.351) < 0.001

    empty = summarize_recent_usage([], ZONE, NOW)
    assert empty["intervals_today"] == 0
    assert empty["daily_avg_kwh"] is None

    yesterday = summarize_recent_usage(
        [{"timestamp": HOUR_BEFORE, "kwh": 4.0, "watts": 1000}], ZONE, NOW
    )
    assert yesterday["intervals_today"] == 0
    assert yesterday["daily_avg_kwh"] is None


def test_grid_current_amps_from_power_and_voltage():
    assert _api.grid_current_amps(1.3, 245) == round(1.3 * 1000 / 245, 3)
    assert _api.grid_current_amps(0, 245) == 0.0
    # Negative grid power is export. The sign is kept.
    assert _api.grid_current_amps(-1.3, 245) == round(-1.3 * 1000 / 245, 3)
    assert _api.grid_current_amps(None, 245) is None
    assert _api.grid_current_amps(1.3, None) is None
    assert _api.grid_current_amps(1.3, 0) is None
    assert _api.grid_current_amps(1.3, -10) is None
    assert _api.grid_current_amps(float("nan"), 245) is None

    combined = BasePowerApiClient.combine_grid_telemetry(
        {"available": True, "power_from_grid_kw": 1.3},
        {"available": True, "voltage_volts": 245.0},
    )
    assert combined["current_power_amps"] == round(1.3 * 1000 / 245, 3)
    missing = BasePowerApiClient.combine_grid_telemetry(
        {"available": True},
        {"available": True, "voltage_volts": 245.0},
    )
    assert missing["current_power_amps"] is None


def test_daily_grid_total_uses_today_grid_kwh():
    assert _api.daily_grid_total_kwh(None) is None
    assert _api.daily_grid_total_kwh({}) is None
    assert _api.daily_grid_total_kwh({"energy": {}}) is None
    assert _api.daily_grid_total_kwh({"energy": {"grid_to_home_kwh": None}}) is None
    assert _api.daily_grid_total_kwh({"energy": {"grid_to_home_kwh": 0.0}}) == 0.0
    assert _api.daily_grid_total_kwh({"energy": {"grid_to_home_kwh": 12.5}}) == 12.5
    assert _api.daily_grid_total_kwh({"grid": {"daily_total_kwh_grid": 99}}) is None


def _grpc_frame(flag: int, payload: bytes) -> bytes:
    return bytes([flag]) + struct.pack(">I", len(payload)) + payload


def test_invoke_reads_header_status_trailer_status_and_success():
    message = b"\x08\x01"
    trailer_error = b"grpc-status: 5\r\ngrpc-message: address%20not%20found\r\n"
    trailer_ok = b"grpc-status: 0\r\n"

    class _Response:
        status = 200

        def __init__(self, body: bytes, headers: dict[str, str]) -> None:
            self.headers = headers
            self._body = body

        async def read(self) -> bytes:
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

    class _Session:
        def __init__(self, response: _Response) -> None:
            self._response = response

        def post(self, *_args, **_kwargs) -> _Response:
            return self._response

    async def call(body: bytes, headers: dict[str, str]):
        client = BasePowerApiClient(_Session(_Response(body, headers)))
        return await client._invoke("MobileGetUsageEnergy", b"", optional=True)

    data, ok = _run(
        call(
            _grpc_frame(0, message),
            {"grpc-status": "5", "grpc-message": "from-header"},
        )
    )
    assert ok is False
    assert data == b""

    data, ok = _run(
        call(_grpc_frame(0, message) + _grpc_frame(0x80, trailer_error), {})
    )
    assert ok is False
    assert data == b""

    data, ok = _run(
        call(
            _grpc_frame(0, message) + _grpc_frame(0x80, trailer_ok),
            {},
        )
    )
    assert ok is True
    assert data == message


def test_auth_logs_mask_the_session_id():
    assert _auth._mask_secret(None) == "none"
    assert _auth._mask_secret("sess_example_value") == "...alue"
    source = (_ROOT / "custom_components" / "base_power" / "auth.py").read_text()
    assert "_LOGGER.warning" not in source
    assert "client_token[:20]" not in source
    assert "_mask_secret(session_id)" in source
    assert "code=%s" not in source
    assert "jwt=%s" not in source
