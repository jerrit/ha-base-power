"""Battery size from GetHome's nameplate and the battery types."""

from __future__ import annotations

import struct

from custom_components.base_power import api_v2
from custom_components.base_power.capacity import nearest_system
from custom_components.base_power.const import battery_variant_count


def test_a_size_between_known_sizes_is_not_matched():
    assert nearest_system(30, tolerance=0.12) is None  # 20% from 25, 23% from 39.2
    assert nearest_system(60, tolerance=0.12) is None
    assert nearest_system(43, units=1, tolerance=0.12) == (1, 39.2)
    assert nearest_system(43, units=2, tolerance=0.12) is None
    assert nearest_system(0, tolerance=0.12) is None


def test_count_from_battery_types():
    assert battery_variant_count([{"variant": "SINGLE"}]) == 1
    assert battery_variant_count([{"variant": "DUAL"}]) == 2
    assert battery_variant_count([{"variant": "SINGLE"}, {"variant": "WALL"}]) == 2
    assert battery_variant_count([{"variant": None}]) is None
    assert battery_variant_count([]) is None


# --- GetHome ------------------------------------------------------------------------


def _ld(field: int, body: bytes) -> bytes:
    return bytes([field << 3 | 2, len(body)]) + body


def _double(field: int, value: float) -> bytes:
    return bytes([field << 3 | 1]) + struct.pack("<d", value)


def test_get_home_reads_the_product_nameplate():
    system = _double(1, 39200.0) + _double(2, 11500.0)
    product = _ld(1, b"Base Core") + _ld(3, b"cfg-1") + _ld(9, system)
    battery = b"\x08\x04" + b"\x10\x01" + _ld(8, product)
    reply = _ld(1, b"America/Chicago") + _ld(3, battery) + b"\x20\x01"
    assert api_v2.parse_home(reply) == {
        "available": True,
        "product_name": "Base Core",
        "nameplate_capacity_kwh": 39.2,
        "nameplate_discharge_kw": 11.5,
    }


def test_get_home_without_a_product_has_no_nameplate():
    # What our own account returns: a battery block with no product.
    reply = _ld(1, b"America/Chicago") + _ld(3, b"\x08\x04\x10\x01")
    assert api_v2.parse_home(reply) == {**api_v2.empty_home(), "available": True}
    zero = _ld(3, _ld(8, _ld(9, _double(1, 0.0))))
    assert api_v2.parse_home(zero)["nameplate_capacity_kwh"] is None


def test_empty_get_home_keeps_the_last_good_reply():
    from custom_components.base_power.poll import _keep

    assert api_v2.parse_home(b"") == api_v2.empty_home()
    previous = {**api_v2.empty_home(), "available": True, "nameplate_capacity_kwh": 39.2}
    assert _keep(previous, api_v2.parse_home(b"")) is previous
