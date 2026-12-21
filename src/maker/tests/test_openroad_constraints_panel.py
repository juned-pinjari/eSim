"""Tests for the optional settings of the OpenROAD constraints panel."""
import sys
from pathlib import Path

import pytest

MAKER_DIR = Path(__file__).resolve().parent.parent
for _p in (str(MAKER_DIR.parent), str(MAKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from openroad_bridge import (  # noqa: E402
    OpenROADBridge, ROUTING_LAYER_SPECS, get_routing_layers, resolve_routing_layers
)


@pytest.fixture
def prepare(tmp_path):
    """Returns a function that prepares a small clocked design and reads its config.mk."""
    project = tmp_path / "demo"
    project.mkdir()
    source = project / "demo.v"
    source.write_text(
        "module demo (input clk, input d, output reg q);\n"
        "  always @(posedge clk) q <= d;\n"
        "endmodule\n"
    )
    bridge = OpenROADBridge(workspace_root=tmp_path / "workspace")

    def run(platform, **kwargs):
        target, _, _ = bridge.prepare_design(
            "demo", str(source), platform=platform, project_dir=str(project), **kwargs
        )
        return (target / "config.mk").read_text(encoding="utf-8")

    return run


def test_no_choice_keeps_platform_defaults(prepare):
    assert resolve_routing_layers("sky130hd") == {}
    assert resolve_routing_layers("sky130hd", "", None) == {}
    assert "ROUTING_LAYER" not in prepare("sky130hd")


@pytest.mark.parametrize("platform, low, high, expected", [
    ("sky130hd", "", "met4", {"MIN_ROUTING_LAYER": "met1", "MAX_ROUTING_LAYER": "met4"}),
    ("sky130hd", "", "met2", {
        "MIN_ROUTING_LAYER": "met1", "MAX_ROUTING_LAYER": "met2",
        "MIN_CLK_ROUTING_LAYER": "met1", "IO_PLACER_H": "met1"}),
    ("sky130hd", "met3", "", {
        "MIN_ROUTING_LAYER": "met3", "MAX_ROUTING_LAYER": "met5", "IO_PLACER_V": "met4"}),
    ("nangate45", "", "metal5", {
        "MIN_ROUTING_LAYER": "metal2", "MAX_ROUTING_LAYER": "metal5", "IO_PLACER_V": "metal4"}),
    ("gf180", "", "Metal3", {
        "MIN_ROUTING_LAYER": "Metal2", "MAX_ROUTING_LAYER": "Metal3", "IO_PLACER_V": "Metal2"}),
    ("ihp-sg13g2", "Metal3", "", {
        "MIN_ROUTING_LAYER": "Metal3", "MAX_ROUTING_LAYER": "Metal5", "IO_PLACER_V": "Metal4"}),
])
def test_resolved_variables(platform, low, high, expected):
    assert resolve_routing_layers(platform, low, high) == expected


@pytest.mark.parametrize("platform", sorted(ROUTING_LAYER_SPECS))
def test_every_valid_range_keeps_clock_and_pins_inside(platform):
    layers = get_routing_layers(platform)
    spec = ROUTING_LAYER_SPECS[platform]
    for low in range(len(layers)):
        for high in range(low + 1, len(layers)):
            result = resolve_routing_layers(platform, layers[low], layers[high])
            pin_h = layers.index(result.get("IO_PLACER_H", spec["io_h"]))
            pin_v = layers.index(result.get("IO_PLACER_V", spec["io_v"]))
            assert low <= pin_h <= high and low <= pin_v <= high
            assert (pin_h - layers.index(spec["io_h"])) % 2 == 0
            assert (pin_v - layers.index(spec["io_v"])) % 2 == 0
            if spec["clk_min"]:
                clock = layers.index(result.get("MIN_CLK_ROUTING_LAYER", spec["clk_min"]))
                assert low <= clock < high


@pytest.mark.parametrize("platform, low, high, message", [
    ("sky130hd", "met4", "met2", "too small"),
    ("sky130hd", "met3", "met3", "too small"),
    ("sky130hd", "met5", "", "too small"),
    ("sky130hd", "", "metal4", "not available on sky130hd"),
    ("asap7", "", "M5", "not supported"),
])
def test_invalid_ranges_are_rejected(platform, low, high, message):
    with pytest.raises(ValueError, match=message):
        resolve_routing_layers(platform, low, high)


@pytest.mark.parametrize("platform, top", [
    ("sky130hd", "met4"), ("nangate45", "metal6"), ("gf180", "Metal4"), ("ihp-sg13g2", "Metal4"),
])
def test_config_overrides_the_platform_value(prepare, platform, top):
    config = prepare(platform, max_routing_layer=top)
    assert f"export override MAX_ROUTING_LAYER = {top}\n" in config


def test_panel_validation_reports_the_field():
    pytest.importorskip("PyQt6.QtWidgets")
    from OpenROADViewerDialog import validate_constraints
    base = dict(sizing_mode="auto", clk_period="10", core_utilization="45", platform="sky130hd")

    ok, _, _, values = validate_constraints(**base, max_routing_layer="met4")
    assert ok and values["max_routing_layer"] == "met4" and values["min_routing_layer"] is None

    ok, message, field, _ = validate_constraints(
        **base, min_routing_layer="met4", max_routing_layer="met2")
    assert not ok and field == "max_routing_layer" and "too small" in message
