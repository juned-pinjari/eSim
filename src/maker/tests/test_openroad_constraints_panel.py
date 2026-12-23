"""Tests for the optional settings of the OpenROAD constraints panel."""
import sys
from pathlib import Path

import pytest

MAKER_DIR = Path(__file__).resolve().parent.parent
for _p in (str(MAKER_DIR.parent), str(MAKER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from openroad_bridge import (  # noqa: E402
    OpenROADBridge, ROUTING_LAYER_SPECS, get_routing_layers, list_input_ports,
    parse_clock_ports, parse_extra_config, resolve_routing_layers
)


@pytest.fixture
def prepare(tmp_path):
    """Returns a function that prepares a small clocked design and reads a generated file."""
    project = tmp_path / "demo"
    project.mkdir()
    source = project / "demo.v"
    source.write_text(
        "module demo (input clk, strobe, input [1:0] bus, input d, output reg q);\n"
        "  always @(posedge clk) q <= d ^ strobe ^ bus[0];\n"
        "endmodule\n"
    )
    bridge = OpenROADBridge(workspace_root=tmp_path / "workspace")

    def run(platform, name="config.mk", **kwargs):
        target, _, _ = bridge.prepare_design(
            "demo", str(source), platform=platform, project_dir=str(project), **kwargs
        )
        return (target / name).read_text(encoding="utf-8")

    run.project = project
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


def test_input_ports_include_the_module_line_and_skip_buses(tmp_path):
    source = tmp_path / "top.v"
    source.write_text(
        "module other (input x); endmodule\n"
        "module top (input clk, reset, // input fake\n"
        "`ifdef USE_POWER_PINS\n  input VPWR,\n`endif\n"
        "  input [7:0] data, output q);\nendmodule\n"
    )
    assert list_input_ports([tmp_path / "missing.v", source], "top") == ["clk", "reset", "VPWR"]
    assert list_input_ports([source], "absent") is None


def test_input_ports_cope_with_unusual_headers(tmp_path):
    source = tmp_path / "top.v"
    source.write_text(
        "module top$aux (input other); endmodule\n"
        "module top #(parameter W = 2, parameter T = \"//\") "
        "(input/* no space */clk, input en = 1'b 0, input st = INIT, input [W-1:0] d); endmodule\n"
        "module empty (output q); endmodule\n"
    )
    assert list_input_ports([source], "top") == ["clk", "en", "st"]
    assert list_input_ports([source], "empty") == []


def test_clock_port_names_are_checked():
    assert parse_clock_ports("wr_clk, rd_clk wr_clk") == ["wr_clk", "rd_clk"]
    assert parse_clock_ports(None) == []
    for bad in ("clk[0]", "clk]; exec ls", "1clk", "$x", "clk$ext"):
        with pytest.raises(ValueError, match="not a valid clock port"):
            parse_clock_ports(bad)


def test_chosen_clock_replaces_the_project_sdc(prepare):
    (prepare.project / "constraint.sdc").write_text("create_clock -name old -period 3.0 [get_ports clk]\n")
    assert "-name old" in prepare("sky130hd", "constraint.sdc")

    sdc = prepare("sky130hd", "constraint.sdc", clock_port="strobe", clk_period=7)
    assert "create_clock -name strobe -period 7.0000 [get_ports strobe]" in sdc
    assert "-name old" not in sdc and "get_ports clk]" not in sdc
    assert "set_input_delay 1.4000 -clock strobe" in sdc and "set_clock_groups" not in sdc
    assert "set_clock_uncertainty -setup 0.250 [get_clocks strobe]" in sdc


def test_several_clocks_get_one_definition_each(prepare):
    sdc = prepare("sky130hd", "constraint.sdc", clock_port="clk, strobe")
    assert sdc.count("create_clock") == 2
    assert "set_clock_groups -asynchronous -group [get_clocks clk] -group [get_clocks strobe]" in sdc
    for direction, pins in (("input", "$non_clock_inputs"), ("output", "$all_outs")):
        assert f"set_{direction}_delay 2.0000 -clock clk {pins}" in sdc
        assert f"set_{direction}_delay 2.0000 -clock strobe -add_delay {pins}" in sdc


def test_losing_divided_clocks_is_reported(prepare):
    log = []
    (prepare.project / "constraint.sdc").write_text(
        "create_clock -name clk -period 8 [get_ports clk]\n"
        "create_generated_clock -name half -source [get_ports clk] -divide_by 2 [get_pins r/Q]\n"
    )
    assert "create_generated_clock" in prepare("sky130hd", "constraint.sdc", log_callback=log.append)
    assert not any("divided clocks" in line for line in log)
    assert "create_generated_clock" not in prepare("sky130hd", "constraint.sdc", clock_port="clk", log_callback=log.append)
    assert any("divided clocks" in line for line in log)


def test_extra_settings_cannot_undo_the_routing_range(prepare):
    assert "override IO_PLACER_H = met3" in prepare("sky130hd", extra_config="IO_PLACER_H = met3")
    for top in ("met2", "met3"):
        with pytest.raises(ValueError, match="IO_PLACER_H cannot be combined"):
            prepare("sky130hd", max_routing_layer=top, extra_config="IO_PLACER_H = met5")


def test_automatic_clock_keeps_the_default_margins(prepare):
    sdc = prepare("sky130hd", "constraint.sdc")
    assert "set_input_delay 0.2000 -clock clk" in sdc
    assert "set_clock_uncertainty -setup 0.250 [get_clocks clk]" in sdc


def test_clock_port_conflicts_are_rejected(prepare):
    with pytest.raises(ValueError, match="not an input of module 'demo'"):
        prepare("sky130hd", clock_port="q")
    custom = prepare.project / "mine.sdc"
    custom.write_text("create_clock -name c -period 5 [get_ports clk]\n")
    with pytest.raises(ValueError, match="not both"):
        prepare("sky130hd", clock_port="clk", sdc_file=str(custom))


def test_extra_settings_are_parsed_and_written(prepare):
    text = "# note\n\nCTS_CLUSTER_SIZE = 20  # sinks\nexport GPL_TARGET ?= $(PLACE_DENSITY)\n"
    assert parse_extra_config(text) == {"CTS_CLUSTER_SIZE": "20", "GPL_TARGET": "$(PLACE_DENSITY)"}
    config = prepare("sky130hd", extra_config=text)
    assert "export override CTS_CLUSTER_SIZE = 20\n" in config
    assert "Extra settings" not in prepare("sky130hd")


@pytest.mark.parametrize("line, message", [
    ("hello", "NAME = value"),
    ("lower = 1", "NAME = value"),
    ("include other.mk", "NAME = value"),
    ("CTS_CLUSTER_SIZE += 2", "NAME = value"),
    ("CTS_CLUSTER_SIZE =", "no value"),
    ("A_B = 1\nA_B = 2", "Line 2: A_B is set more than once"),
    ("DESIGN_NAME = x", "Use the 'Top Module' field"),
    ("FLOW_VARIANT = x", "managed by eSim"),
    ("RESULTS_DIR = /tmp", "managed by eSim"),
    ("A_B = $(shell ls)", "not allowed"),
    ("A_B = $$HOME", "not allowed"),
    ("A_B = 1; ls", "not allowed"),
    ("A_B = 1 \\", "not allowed"),
])
def test_unsafe_or_wrong_extra_settings_are_rejected(line, message):
    with pytest.raises(ValueError, match=message):
        parse_extra_config(line)


def test_panel_validation_of_clock_and_extra_settings():
    pytest.importorskip("PyQt6.QtWidgets")
    from OpenROADViewerDialog import validate_constraints
    base = dict(sizing_mode="auto", clk_period="10", core_utilization="45", platform="sky130hd")

    ok, _, _, values = validate_constraints(**base, clock_port="a,b", extra_config="A_B = 1")
    assert ok and values["clock_port"] == "a, b" and values["extra_config"] == "A_B = 1"
    assert validate_constraints(**base, clock_port="a[0]")[2] == "clock_port"
    assert validate_constraints(**base, clock_port="a", sdc_file=__file__)[2] == "clock_port"
    assert validate_constraints(**base, extra_config="bad")[2] == "extra_config"


def test_worker_shows_the_preparation_messages(tmp_path):
    pytest.importorskip("PyQt6.QtWidgets")
    from OpenROADViewerDialog import OpenROADWorker

    class Bridge:
        stop_requested = False

        def ensure_container_running(self, **_kwargs):
            return True

        def prepare_design(self, *_args, log_callback=None, **_kwargs):
            log_callback("[WARN] from the bridge")
            raise ValueError("stop here")

    lines = []
    worker = OpenROADWorker(Bridge(), "demo", "demo.v")
    worker.log_line.connect(lines.append)
    worker.run()
    assert "[WARN] from the bridge" in lines


def test_layout_image_opens_fitted_and_keeps_a_manual_zoom(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    from PyQt6.QtGui import QPixmap
    from OpenROADViewerDialog import MicrographViewer

    app = widgets.QApplication.instance() or widgets.QApplication([])
    picture = QPixmap(3000, 3000)
    picture.fill()
    picture.save(str(tmp_path / "chip.png"))

    viewer = MicrographViewer()
    viewer.load_image(str(tmp_path / "chip.png"))  # loaded before the tab is shown
    for size in ((900, 600), (500, 400)):
        viewer.resize(*size)
        viewer.show()
        app.processEvents()
        view, shown = viewer.viewport().size(), viewer.image_label.pixmap().size()
        assert shown.height() <= view.height() and shown.width() <= view.width()
        assert shown.height() >= view.height() - 2

    fitted = viewer.zoom_factor
    viewer.zoom(-0.2)
    assert viewer.zoom_factor <= fitted + 1e-9
    viewer.zoom(0.2)
    zoomed = viewer.zoom_factor
    viewer.resize(800, 700)
    app.processEvents()
    assert viewer.zoom_factor == zoomed
    viewer.close()


@pytest.mark.parametrize("macros", [False, True])
def test_inputs_are_locked_during_a_run(tmp_path, monkeypatch, macros):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")  # no Docker
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    import OpenROADViewerDialog as dialog

    app = widgets.QApplication.instance() or widgets.QApplication([])
    project = tmp_path / "demo"
    project.mkdir()
    (project / "demo.v").write_text("module demo(input clk, output reg q); always @(posedge clk) q <= ~q; endmodule\n")
    window = dialog.OpenROADViewerWidget("demo", str(project))
    if macros:  # what a design with hard macros does
        window.radio_mode_fixed.setChecked(True)
        window.radio_mode_auto.setEnabled(False)
        window.pdk_combo.setEnabled(False)
    fields = [
        window.pdk_combo, window.input_combo, window.top_mod_combo, window.clk_edit, window.density_edit,
        window.radio_mode_auto, window.radio_mode_fixed, window.aspect_edit, window.margin_edit, window.die_edit,
        window.core_edit, window.halo_edit, window.sdc_edit, window.btn_browse_sdc, window.btn_clear_sdc,
        window.macro_tcl_edit, window.btn_browse_macro_tcl, window.btn_clear_macro_tcl, window.io_tcl_edit,
        window.btn_browse_io_tcl, window.btn_clear_io_tcl, window.min_layer_combo, window.max_layer_combo,
        window.clock_port_combo, window.extra_config_edit,
    ]
    before = [field.isEnabled() for field in fields]
    window.set_controls_enabled(False)
    assert not any(field.isEnabled() for field in fields)
    assert window.btn_stop.isEnabled() and window.btn_constraints_accordion.isEnabled()
    window.set_controls_enabled(True)
    assert [field.isEnabled() for field in fields] == before
    assert window.pdk_combo.isEnabled() != macros
    window.close()
    app.processEvents()
