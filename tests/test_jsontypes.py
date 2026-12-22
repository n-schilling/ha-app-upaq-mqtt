"""How the bridge reads Protect's JSON, and what it does with another shape."""

import pytest

from upaq_bridge import discovery as d
from upaq_bridge.jsontypes import number, section


def test_a_missing_or_null_section_is_empty():
    assert section({}, "airQuality") == {}
    assert section({"airQuality": None}, "airQuality") == {}


def test_a_section_is_the_object_itself_not_a_copy():
    device = {"airQuality": {"co2": {"value": 655}}}
    assert section(device, "airQuality") is device["airQuality"]


def test_a_section_of_another_shape_is_refused():
    with pytest.raises(TypeError, match="airQuality is no object"):
        section({"airQuality": [1]}, "airQuality")


def test_a_number_keeps_its_kind():
    assert number({"lowThreshold": 400}, "lowThreshold") == 400
    assert isinstance(number({"lowThreshold": 400}, "lowThreshold"), int)
    assert number({"lowThreshold": 0.5}, "lowThreshold") == 0.5
    assert number({}, "lowThreshold") is None


def test_a_threshold_that_is_no_number_is_refused():
    device = {"airQualitySettings": {"co2Settings": {"lowThreshold": "400"}}}
    with pytest.raises(TypeError, match="lowThreshold is no number"):
        d.safe_zone(device, "co2")


def test_a_sensor_without_mac_and_id_has_no_key():
    with pytest.raises(ValueError, match="without MAC and ID"):
        d.device_key({"name": "Office"})
