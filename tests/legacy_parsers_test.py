"""Parsers for the older dashboard.DashboardAPI calls, built from the schema."""

from __future__ import annotations

import struct

from custom_components.base_power.api import BasePowerApiClient, _encode_varint, _parse_first_location_id


def msg(field: int, body: bytes) -> bytes:
    return _encode_varint(field << 3 | 2) + _encode_varint(len(body)) + body


def num(field: int, value: int) -> bytes:
    return _encode_varint(field << 3) + _encode_varint(value)


def flt(field: int, value: float) -> bytes:
    return _encode_varint(field << 3 | 5) + struct.pack("<f", value)


def ts(field: int, seconds: int) -> bytes:
    return msg(field, num(1, seconds))


def test_wifi_metrics_reads_networks_and_when_they_were_seen():
    parsed = BasePowerApiClient._parse_wifi_metrics(
        msg(1, msg(1, b"HomeNet") + num(2, 68)) + msg(1, msg(1, b"Other")) + ts(2, 1_800_000_000)
    )
    assert parsed["scan"] == {"HomeNet": 68, "Other": None}
    assert parsed["last_updated"] == 1_800_000_000
    assert BasePowerApiClient._parse_wifi_metrics(b"")["scan"] == {}


def test_combined_grid_carries_wifi_and_750w_backup():
    context = {
        **BasePowerApiClient._empty_service_context(),
        "wifi_ssid": "HomeNet",
        "wifi_state": "connected",
        "available_backup_hours_750w": 29.96,
    }
    grid = BasePowerApiClient.combine_grid_telemetry(context, BasePowerApiClient._empty_grid_voltage())
    assert grid["wifi_ssid"] == "HomeNet"
    assert grid["wifi_state"] == "connected"
    assert grid["backup_hours_750w"] == 29.96


def test_first_location_id():
    reply = msg(1, msg(1, b"site-1") + msg(2, msg(2, b"1 Main St"))) + msg(1, msg(1, b"site-2"))
    assert _parse_first_location_id(reply) == "site-1"
    assert _parse_first_location_id(msg(1, msg(2, b"no id"))) is None
    assert _parse_first_location_id(b"") is None
