"""Checks for problems found while running many designs through the OpenROAD window."""
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openroad_bridge  # noqa: E402
from openroad_bridge import OpenROADBridge  # noqa: E402


@pytest.fixture
def commands(monkeypatch):
    """Record every command instead of running it."""
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(openroad_bridge.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def bridge(tmp_path):
    return OpenROADBridge(workspace_root=tmp_path / "ws")


def make_project(folder):
    folder.mkdir(parents=True)
    (folder / "top.v").write_text(
        "module top(input clk, input a, output b); sub u(.clk(clk), .a(a), .b(b)); endmodule\n")
    (folder / "sub.v").write_text(
        "module sub(input clk, input a, output reg b); always @(posedge clk) b <= a; endmodule\n")
    return folder


@pytest.mark.parametrize("parent", ["work", "test", "build", "sim"])
def test_sources_are_found_whatever_the_parent_folder_is_called(bridge, commands, tmp_path, parent):
    proj = make_project(tmp_path / parent / "demo")
    (proj / "tb").mkdir()
    (proj / "tb" / "bench.v").write_text("module bench; endmodule\n")
    target, _, _ = bridge.prepare_design("demo", str(proj / "top.v"), project_dir=str(proj))
    files = re.search(r"VERILOG_FILES\s*=\s*(.*)", (target / "config.mk").read_text())[1].split()
    assert sorted(os.path.basename(f) for f in files) == ["sub.v", "top.v"]


def test_default_clock_uncertainty_does_not_tighten_hold(bridge, commands, tmp_path):
    proj = make_project(tmp_path / "demo")
    target, _, _ = bridge.prepare_design("demo", str(proj / "top.v"), project_dir=str(proj))
    lines = [ln for ln in (target / "constraint.sdc").read_text().splitlines() if "uncertainty" in ln]
    assert lines == ["set_clock_uncertainty -setup 0.250 [get_clocks clk]"]


def test_failed_copy_into_the_container_is_reported(bridge, monkeypatch, tmp_path):
    monkeypatch.setattr(
        openroad_bridge.subprocess, "run",
        lambda cmd, **_k: SimpleNamespace(returncode=int("cp" in cmd), stdout="", stderr="no such container"))
    log = []
    proj = make_project(tmp_path / "demo")
    bridge.prepare_design("demo", str(proj / "top.v"), project_dir=str(proj), log_callback=log.append)
    assert any("no such container" in line for line in log)
    monkeypatch.setattr(bridge, "ensure_container_running", lambda **_k: True)
    monkeypatch.setattr(openroad_bridge.subprocess, "Popen", lambda *_a, **_k: pytest.fail("started"))
    assert bridge.execute_flow("demo", log_to_file=False)[0] == 126


def test_clean_expands_wildcards_and_keeps_other_projects(commands, tmp_path):
    flow = tmp_path / "flow"
    for name in ("my demo", "my_demo", "sub"):
        (flow / "results" / "sky130hd" / name).mkdir(parents=True)
    bridge = OpenROADBridge(workspace_root=tmp_path / "ws")
    proj = make_project(tmp_path / "my demo")
    bridge.clean_project("my demo", str(proj))
    script = next(c[-1] for c in commands if c[:2] == ["docker", "exec"] and "rm -rf" in c[-1])
    script = script.replace("/OpenROAD-flow-scripts/flow", str(flow)).replace("/workspace", str(tmp_path / "none"))
    os.system(script)
    assert [p.name for p in (flow / "results" / "sky130hd").iterdir()] == ["sub"]


def metrics_for(bridge, tmp_path, **files):
    out = tmp_path / "demo" / "openroad_out" / "sky130hd"
    out.mkdir(parents=True)
    (out / "demo.gds").write_text("gds")
    for name, text in files.items():
        (out / {"drc": "5_route_drc.rpt", "finish": "6_finish.rpt", "report": "6_report.json"}[name]).write_text(text)
    return bridge.get_signoff_metrics("demo", project_dir=str(tmp_path / "demo"), platform="sky130hd")


def test_missing_reports_are_not_shown_as_clean(bridge, commands, tmp_path):
    m = metrics_for(bridge, tmp_path, finish="worst slack max 5.00\n")
    assert m["drc_violations"] == "N/A"
    assert m["clock_fmax_mhz"] == "N/A"
    assert "not checked" in bridge.signoff_problems(m)[0]


def test_drc_and_hold_problems_are_reported(bridge, commands, tmp_path):
    report = {"finish__timing__setup__ws": 4.08, "finish__timing__hold__ws": -0.004}
    m = metrics_for(bridge, tmp_path, drc="violation type: Metal Spacing\n", report=json.dumps(report))
    assert (m["drc_violations"], m["worst_hold_slack_ns"]) == (1, "-0.00")
    problems = bridge.signoff_problems(m)
    assert len(problems) == 2 and "DRC" in problems[0] and "-0.004" in problems[1]


def test_slowest_clock_limits_the_frequency(bridge, commands, tmp_path):
    m = metrics_for(bridge, tmp_path, finish="bus_clk period_min = 2 fmax = 500.0\ncore_clk period_min = 5 fmax = 200.0\n")
    assert m["clock_fmax_mhz"] == "200.0"


def test_clean_layout_has_no_problems(bridge, commands, tmp_path):
    report = {"finish__timing__setup__ws": 4.08, "finish__timing__hold__ws": 0.2}
    m = metrics_for(bridge, tmp_path, drc="", report=json.dumps(report))
    assert m["drc_violations"] == 0
    assert bridge.signoff_problems(m) == []


def test_stop_ends_only_the_processes_of_this_run(bridge, monkeypatch):
    mine = subprocess.Popen(["sleep", "30"], env={**os.environ, "ESIM_RUN_ID": "mine"})
    other = subprocess.Popen(["sleep", "30"], env={**os.environ, "ESIM_RUN_ID": "other"})
    real_run = subprocess.run
    monkeypatch.setattr(
        openroad_bridge.subprocess, "run",
        lambda cmd, **k: real_run(cmd[cmd.index("bash"):], **k))
    if not Path(f"/proc/{mine.pid}/environ").exists():
        mine.kill(), other.kill()
        pytest.skip("needs /proc, which the container always has")
    bridge.run_id, bridge.flow_process = "mine", mine
    try:
        assert bridge.stop_flow()
        assert mine.wait(5) != 0 and other.poll() is None
    finally:
        other.kill()


def test_late_stop_does_not_affect_the_next_run(bridge, commands):
    old = SimpleNamespace(poll=lambda: 0)
    bridge.stop_requested, bridge.flow_process = False, None
    assert bridge.stop_flow(old, "old")
    assert not bridge.stop_requested


def test_a_stopped_run_does_not_start(bridge, commands, monkeypatch):
    monkeypatch.setattr(bridge, "ensure_container_running", lambda **_k: True)
    monkeypatch.setattr(openroad_bridge.subprocess, "Popen", lambda *_a, **_k: pytest.fail("started"))
    bridge.stop_requested = True
    assert bridge.execute_flow("demo", log_to_file=False)[0] == 130


def test_stop_ends_a_download(bridge):
    timer = threading.Timer(0.3, lambda: setattr(bridge, "stop_requested", True))
    timer.start()
    start = time.monotonic()
    assert not bridge._run_long(["sleep", "20"])
    assert time.monotonic() - start < 5


def test_second_startup_waits_and_can_be_stopped(bridge, monkeypatch):
    monkeypatch.setattr(bridge, "_start_container", lambda *_a: True)
    assert bridge.ensure_container_running()
    with bridge._startup_lock:
        bridge.stop_requested = True
        assert not bridge.ensure_container_running()


NETLIST = """* demo
.include and2.sub
x1 a b y and2
a1 [in1 in2] [a b] adc1
a2 [y] [out] dac1
.model adc1 adc_bridge(in_low=1.0 in_high=2.0)
.model dac1 dac_bridge(out_low=0.0 out_high=5.0)
{extra}
.end
"""
AND2 = ".subckt and2 p q r\n{body}.model g1 d_and(rise_delay=1e-9)\n.ends and2\n"


@pytest.mark.parametrize("extra, body, message", [
    ("", "a1 [p q] r g1\n", None),
    ("", "a1 [p q] r g1\nx9 p q r lost_gate\n", "lost_gate"),
    ("a9 a y nomodel", "a1 [p q] r g1\n", "nomodel"),
    ("a9 a y u9\n.model u9 my_verilog_block(x=1)", "a1 [p q] r g1\n", "my_verilog_block"),
    ("x2 a b and2", "a1 [p q] r g1\n", "3 pins"),
])
def test_netlist_with_unconvertible_parts_is_refused(bridge, commands, tmp_path, extra, body, message):
    proj = tmp_path / "demo"
    proj.mkdir()
    (proj / "and2.sub").write_text(AND2.format(body=body))
    net = proj / "demo.cir.out"
    net.write_text(NETLIST.format(extra=extra))
    if message is None:
        target, _, _ = bridge.prepare_design("demo", str(net), project_dir=str(proj))
        assert "and " in next(target.glob("demo.v")).read_text()
    else:
        with pytest.raises(ValueError, match=message):
            bridge.prepare_design("demo", str(net), project_dir=str(proj))


def test_spaces_and_scripts_in_names(bridge, commands, tmp_path):
    names = []
    for project in ("my demo", "परियोजना", "प्रकल्प"):
        proj = tmp_path / project
        (proj / "rtl src").mkdir(parents=True)
        (proj / "my top.v").write_text("module top(input clk, input a, output b); s u(clk, a, b); endmodule\n")
        (proj / "rtl src" / "s.v").write_text(
            "module s(input clk, input a, output reg b); always @(posedge clk) b <= a; endmodule\n")
        target, _, _ = bridge.prepare_design(project, str(proj / "my top.v"), project_dir=str(proj))
        config = (target / "config.mk").read_text()
        files = re.search(r"VERILOG_FILES\s*=\s*(.*)", config)[1].split()
        assert len(files) == 2 and all((target / f.split("/", 5)[5]).is_file() for f in files)
        names.append(re.search(r"DESIGN_NICKNAME = (\S+)", config)[1])
    assert len(set(names)) == 3


def test_bad_sources_are_refused(bridge, commands, tmp_path):
    proj = make_project(tmp_path / "demo")
    with pytest.raises(ValueError, match="'nothere' was not found"):
        bridge.prepare_design("demo", str(proj / "top.v"), project_dir=str(proj), top_module_override="nothere")
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "top.v").write_text("// nothing\n")
    with pytest.raises(ValueError, match="No Verilog module"):
        bridge.prepare_design("empty", str(empty / "top.v"), project_dir=str(empty))


def test_untimed_designs_are_not_shown_as_clean(bridge, commands, tmp_path):
    proj = make_project(tmp_path / "src" / "demo")
    (proj / "constraint.sdc").write_text("create_clock -name x -period 3 [get_ports nothere]\n")
    log = []
    bridge.prepare_design("demo", str(proj / "top.v"), project_dir=str(proj), log_callback=log.append)
    assert any("not an input" in line for line in log)
    report = {"finish__timing__setup__ws": 1e39, "finish__timing__hold__ws": 1e39, "finish__timing__fmax": 9e9}
    m = metrics_for(bridge, tmp_path, drc="", report=json.dumps(report), finish="worst slack max INF\nx fmax = 9000\n")
    assert (m["worst_slack_ns"], m["clock_fmax_mhz"]) == ("N/A", "N/A")
    assert "Timing was not checked" in bridge.signoff_problems(m)[0]


def test_clock_made_inside_the_design_gets_no_port_constraint(bridge, commands, tmp_path):
    proj = tmp_path / "div"
    proj.mkdir()
    (proj / "div.v").write_text(
        "module div(input clk, output reg q); reg half;\n"
        "always @(posedge clk) half <= ~half;\nalways @(posedge half) q <= ~q;\nendmodule\n")
    log = []
    target, _, _ = bridge.prepare_design("div", str(proj / "div.v"), project_dir=str(proj), log_callback=log.append)
    sdc = (target / "constraint.sdc").read_text()
    assert "[get_ports clk]" in sdc and "half" not in sdc
    assert any("half" in line and "not timed" in line for line in log)


@pytest.mark.parametrize("tie, constant", [("n2", True), ("y", False)])
def test_pullup_is_a_constant_unless_the_net_is_driven(bridge, commands, tmp_path, tie, constant):
    proj = tmp_path / "demo"
    proj.mkdir()
    (proj / "and2.sub").write_text(AND2.format(body=f"a1 [p q {tie}] r g1\na2 {tie} g2\n.model g2 d_pullup(load=1e-12)\n")
                                   .replace(" y ", " r ").replace("a2 y", "a2 r"))
    net = proj / "demo.cir.out"
    net.write_text(NETLIST.format(extra=""))
    target, _, _ = bridge.prepare_design("demo", str(net), project_dir=str(proj))
    assert ("1'b1" in next(target.glob("demo.v")).read_text()) == constant


def test_flip_flop_held_in_reset_is_a_constant(tmp_path):
    from netlist_converter import NetlistToRTL
    net = tmp_path / "ff.cir.out"
    net.write_text("""* ff
a1 [d c in] [dd cc ii] adc1
a2 dd cc low high q qn ff1
a3 high up
a4 low down
a5 [ii q] z g1
a6 [z qn high] [zo qo ho] dac1
.model adc1 adc_bridge(in_low=1.0)
.model dac1 dac_bridge(out_low=0.0)
.model ff1 d_dff(clk_delay=1e-9)
.model g1 d_or(rise_delay=1e-9)
.model up d_pullup(load=1e-12)
.model down d_pulldown(load=1e-12)
.end
""")
    verilog = Path(NetlistToRTL(str(net)).convert()).read_text()
    assert "always" not in verilog
    assert "(q, 1'b0)" in verilog and "(qo, 1'b0)" in verilog and "(ho, 1'b1)" in verilog


def test_subcircuit_parameters_are_not_pins():
    from netlist_converter import circuit_graph
    subckt = SimpleNamespace(name="inv", ports=["a", "y", "params:", "v=1"])
    circuit_graph._check_pins(SimpleNamespace(name="x1", nets=["n1", "n2"]), subckt)


def test_staged_names_stay_unique(bridge, commands, tmp_path):
    proj = tmp_path / "demo"
    (proj / "my inc").mkdir(parents=True)
    (proj / "my top.v").write_text('`include "my inc/defs.vh"\nmodule top(input clk, output q); s u(clk, q); endmodule\n')
    (proj / "my_top.v").write_text("module s(input clk, output reg q); always @(posedge clk) q <= ~q; endmodule\n")
    (proj / "my inc" / "defs.vh").write_text("`define A 1\n")
    target, _, _ = bridge.prepare_design("demo", str(proj / "my top.v"), project_dir=str(proj))
    assert (target / "my_top.v").read_text() != (target / "my_top_2.v").read_text()
    assert (target / "my inc" / "defs.vh").is_file()


def test_congestion_message_names_the_routing_layers():
    log = ("[WARNING GRT-0273] Disabled NDR (to reduce congestion) for net: clk\n"
           "[ERROR GRT-0116] Global routing finished with congestion.\n")
    diagnosis = openroad_bridge.diagnose_stage_failure(log, "route")
    assert "Routing Layer" in diagnosis["action"]
    assert "GRT-0116" in diagnosis["root_cause"] + diagnosis["snippet"]


def test_ripple_counter_clocks_are_usable_in_openroad(tmp_path):
    from netlist_converter import NetlistToRTL
    net = tmp_path / "ripple.cir.out"
    net.write_text("""* two clock inputs, one divided clock
a1 [ca cb d] [ka kb dd] adc1
a2 one one ka low low qa na ff
a3 one one qa low low qb nb ff
a4 dd kb low low qc nc ffd
a5 one up
a6 low down
a7 [qa qb qc] [oa ob oc] dac1
.model adc1 adc_bridge(in_low=1.0)
.model dac1 dac_bridge(out_low=0.0)
.model ff d_jkff(clk_delay=1e-9)
.model ffd d_dff(clk_delay=1e-9)
.model up d_pullup(load=1e-12)
.model down d_pulldown(load=1e-12)
.end
""")
    converter = NetlistToRTL(str(net))
    converter.convert()
    sdc = Path(converter.sdc_file).read_text()
    assert "create_clock [get_ports ca]" in sdc and "create_clock [get_ports cb]" in sdc
    assert "get_cells -quiet {oa$*}" in sdc and "get_nets" not in sdc
    assert "[get_ports {d}]" in sdc  # clock inputs get no input delay


def test_raised_minimum_routing_layer_is_warned(tmp_path):
    proj = tmp_path / "warn_minlay"
    proj.mkdir()
    (proj / "top.v").write_text("module top(input clk, input d, output reg q);\nalways @(posedge clk) q <= d;\nendmodule\n")
    bridge = openroad_bridge.OpenROADBridge(workspace_root=tmp_path / "ws")
    bridge.ensure_container = lambda *a, **k: True
    for minimum, warned in (("met2", True), ("met1", False)):
        logs = []
        try:
            bridge.prepare_design("warn_minlay", str(proj / "top.v"), platform="sky130hd", project_dir=str(proj),
                                  min_routing_layer=minimum, max_routing_layer="met5", log_callback=logs.append)
        except Exception:
            pass
        assert any("minimum routing layer is above" in str(l) for l in logs) == warned, logs


def finished_run(project, name="demo", platform="ihp-sg13g2"):
    """The files a finished run leaves in the project folder."""
    out = project / "openroad_out" / platform
    (out / "checkpoints").mkdir(parents=True)
    for file in (f"{name}.gds", "6_final.gds", "6_report.json", "final_all.webp", "cts_clk.webp", "checkpoints/5_route.odb"):
        (out / file).write_text("old")
    (out / "5_route_drc.rpt").write_text("")
    (out / "openroad_execution.log").write_text("log")
    openroad_bridge.shutil.copy2(out / f"{name}.gds", project / "openroad_out" / f"{name}.gds")
    return out


@pytest.mark.parametrize("stage", ["all", "synth", "finish"])
def test_a_failed_run_does_not_show_the_previous_layout(bridge, commands, monkeypatch, tmp_path, stage):
    project = make_project(tmp_path / "demo")
    out = finished_run(project)
    (out / "final_all.png").write_text("old")
    (out / "my-notes.json").write_text("mine")
    previous = project / "openroad_out" / "ihp-sg13g2_previous"
    previous.mkdir()
    (previous / "6_older.rpt").write_text("two runs ago")
    (previous / "my-notes.txt").write_text("mine")
    (out / "micrographs").mkdir()
    (out / "micrographs" / "mine.png").write_text("exported")
    monkeypatch.setattr(bridge, "ensure_container_running", lambda **_k: True)
    monkeypatch.setattr(openroad_bridge.OpenROADBridge, "_attempt_track2_floorplan_recovery", lambda *_a, **_k: (None, ""))
    lines_type = type("Out", (list,), {"close": lambda self: None})
    monkeypatch.setattr(openroad_bridge.subprocess, "Popen", lambda *_a, **_k: SimpleNamespace(
        stdout=lines_type(["[ERROR] failed\n"]), wait=lambda: 2, returncode=2, pid=1))
    assert bridge.execute_flow("demo", stage, platform="ihp-sg13g2", project_dir=str(project), log_to_file=False)[0] == 2
    monkeypatch.setattr(openroad_bridge.subprocess, "run",
                        lambda cmd, **_k: SimpleNamespace(returncode=1, stdout="", stderr=""))  # nothing to copy
    assert not bridge.harvest_results("demo", "ihp-sg13g2", project_dir=str(project), target_stage=stage)
    metrics = bridge.get_signoff_metrics("demo", str(project), platform="ihp-sg13g2")
    assert not metrics["is_generated"] and not metrics["micrographs"] and metrics["drc_violations"] == "N/A"
    assert not any(bridge.get_stage_checkpoints("demo", "ihp-sg13g2", str(project)).values())
    assert (previous / "demo.gds").read_text() == "old"
    assert not (previous / "6_older.rpt").exists()
    assert (out / "my-notes.json").exists() and (previous / "my-notes.txt").exists()
    assert (out / "openroad_execution.log").read_text() == "log"
    assert (out / "micrographs" / "mine.png").exists()


def test_the_layout_of_another_platform_is_kept(bridge, tmp_path):
    project = make_project(tmp_path / "demo")
    finished_run(project)
    other = project / "openroad_out" / "gf180"
    other.mkdir()
    (other / "demo.gds").write_text("a different layout")
    bridge.set_aside_results("demo", "gf180", str(project))
    assert (project / "openroad_out" / "demo.gds").exists()
    assert (project / "openroad_out" / "ihp-sg13g2" / "demo.gds").exists()


def test_projects_with_the_same_name_do_not_share_results(bridge, commands, tmp_path):
    first, second = (make_project(tmp_path / lab / "demo") for lab in ("lab1", "lab2"))
    shared = tmp_path / "ws" / "results" / "reports" / "ihp-sg13g2" / "demo"
    finished_run(first)
    openroad_bridge.shutil.copytree(first / "openroad_out" / "ihp-sg13g2", shared)
    assert bridge.get_signoff_metrics("demo", str(first), platform="ihp-sg13g2")["is_generated"]
    assert not bridge.get_signoff_metrics("demo", str(second), platform="ihp-sg13g2")["is_generated"]
    assert not any(bridge.get_stage_checkpoints("demo", "ihp-sg13g2", str(second)).values())
    assert not commands  # the container is not asked either, it goes by name too


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")  # no Docker
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    import OpenROADViewerDialog as dialog

    app = widgets.QApplication.instance() or widgets.QApplication([])
    dock = widgets.QDockWidget()
    viewer = dialog.OpenROADViewerWidget("demo", str(make_project(tmp_path / "demo")), parent=dock)
    dock.setWidget(viewer)
    dock.show()
    yield SimpleNamespace(app=app, dock=dock, viewer=viewer, dialog=dialog, buttons=widgets.QMessageBox.StandardButton)
    dialog.OpenROADWorker.active.clear()


def test_closing_the_tab_stops_the_flow(window, monkeypatch):
    released = threading.Event()
    stopped = []
    monkeypatch.setattr(window.dialog.OpenROADWorker, "run", lambda self: (released.wait(10), None)[1])
    monkeypatch.setattr(window.viewer.bridge, "stop_flow", lambda *_a: (stopped.append(1), released.set()))
    window.viewer.run_flow("all", True)
    worker = window.viewer.worker
    assert worker.isRunning() and list(window.dialog.OpenROADWorker.active.values()) == [worker]

    questions = []
    monkeypatch.setattr(window.dialog, "_dlg_call", lambda *a, **_k: (questions.append(a[2]), window.buttons.No)[1])
    window.viewer.run_flow("all", True)  # a second start is refused
    assert questions == ["Flow Already Running"] and window.viewer.worker is worker
    assert not window.dock.close() and worker.isRunning() and not stopped

    monkeypatch.setattr(window.dialog, "_dlg_call", lambda *_a, **_k: window.buttons.Yes)
    window.viewer.clk_edit.setText("37")
    assert window.dock.close()
    assert worker.wait(5000) and stopped and window.viewer.bridge.stop_requested
    window.app.processEvents()
    assert not window.dialog.OpenROADWorker.active
    assert json.loads(window.viewer.get_project_settings_path().read_text())["clk_period"] == "37"


def test_closing_without_a_flow_asks_nothing(window, monkeypatch):
    monkeypatch.setattr(window.dialog, "_dlg_call", lambda *_a, **_k: pytest.fail("asked"))
    assert window.dock.close()


@pytest.mark.parametrize("rc, copied, expected", [
    (0, True, "completed successfully"), (0, False, "could not be copied"), (2, False, "exited with code 2")])
def test_the_worker_reports_what_really_happened(window, rc, copied, expected):
    harvested, results = [], []
    bridge = SimpleNamespace(
        stop_requested=False, ensure_container_running=lambda **_k: True,
        prepare_design=lambda *_a, **_k: ("", True, "top"), execute_flow=lambda *_a, **_k: (rc, ""),
        harvest_results=lambda *_a, **_k: (harvested.append(1), copied)[1])
    worker = window.dialog.OpenROADWorker(bridge, "demo", "demo.v")
    worker.pipeline_finished.connect(lambda ok, text: results.append((ok, text)))
    worker.run()
    assert harvested == [1] and len(results) == 1
    assert results[0][0] == (rc == 0 and copied) and expected in results[0][1]


def test_closing_does_not_wait_for_docker(window, monkeypatch):
    released = threading.Event()
    monkeypatch.setattr(window.dialog.OpenROADWorker, "run", lambda self: (released.wait(10), None)[1])
    monkeypatch.setattr(window.viewer.bridge, "stop_flow", lambda *_a: released.wait(10))
    monkeypatch.setattr(window.dialog, "_dlg_call", lambda *_a, **_k: window.buttons.Yes)
    window.viewer.run_flow("all", True)
    worker = window.viewer.worker
    start = time.time()
    assert window.dock.close() and time.time() - start < 2 and worker.isRunning()
    released.set()
    assert worker.wait(5000)
    window.app.processEvents()


def test_escape_asks_once_in_the_separate_window(window, monkeypatch, tmp_path):
    released, asked = threading.Event(), []
    monkeypatch.setattr(window.dialog.OpenROADWorker, "run", lambda self: (released.wait(10), None)[1])
    box = window.dialog.OpenROADViewerDialog("other", str(make_project(tmp_path / "other")))
    monkeypatch.setattr(box.viewer.bridge, "stop_flow", lambda *_a: released.set())
    box.show()
    box.viewer.run_flow("all", True)
    worker = box.viewer.worker
    answer = window.buttons.No
    monkeypatch.setattr(window.dialog, "_dlg_call", lambda *a, **_k: (asked.append(a[2]), answer)[1])
    box.reject()
    assert box.isVisible() and worker.isRunning()
    answer = window.buttons.Yes
    box.close()
    assert not box.isVisible() and len(asked) == 2 and worker.wait(5000)
    window.app.processEvents()


def test_a_run_stopped_before_it_starts_keeps_the_results(bridge, commands, monkeypatch, tmp_path):
    project = make_project(tmp_path / "demo")
    finished_run(project)
    monkeypatch.setattr(bridge, "ensure_container_running", lambda **_k: True)
    bridge.stop_requested = True
    assert bridge.execute_flow("demo", platform="ihp-sg13g2", project_dir=str(project), log_to_file=False)[0] == 130
    assert bridge.get_signoff_metrics("demo", str(project), platform="ihp-sg13g2")["is_generated"]


@pytest.mark.parametrize("stage", ["synth", "route", "finish"])
def test_a_stage_without_copied_files_is_not_a_success(bridge, monkeypatch, tmp_path, stage):
    project = make_project(tmp_path / "demo")
    monkeypatch.setattr(
        openroad_bridge.subprocess, "run",
        lambda cmd, **_k: SimpleNamespace(returncode=int("cp" in cmd), stdout="", stderr=""))
    assert not bridge.harvest_results("demo", "nangate45", project_dir=str(project), target_stage=stage)


def test_an_early_stage_removes_all_later_reports(bridge, commands, monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "ensure_container_running", lambda **_k: True)
    monkeypatch.setattr(openroad_bridge.subprocess, "Popen", lambda *_a, **_k: SimpleNamespace(
        stdout=io.StringIO("[ERROR] failed\n"), wait=lambda: 2, returncode=2, pid=1))
    project = make_project(tmp_path / "demo")
    bridge.execute_flow("demo", "synth", platform="nangate45", project_dir=str(project), log_to_file=False)
    removed = " ".join(str(part) for call in commands for part in call if "rm -rf" in str(part))
    assert all(f"reports/nangate45/demo/base'/{number}_*" in removed for number in range(2, 7))
    assert bridge.owner_file("demo", "nangate45").read_text() == str(project.resolve())


@pytest.mark.parametrize("selected, used", [
    ("demo.cir.out", ["demo_netlist.v"]),
    ("demo.v", ["demo.v", "helper.v"]),
    ("demo_netlist.v", ["demo_netlist.v", "helper.v"]),
])
def test_a_module_is_not_given_to_synthesis_twice(bridge, commands, tmp_path, selected, used):
    project = tmp_path / "demo"
    project.mkdir()
    netlist = project / "demo.cir.out"
    netlist.write_text("* t\na1 d q buffer\n.model buffer d_buffer\n.end\n")
    (project / "demo.v").write_text("module demo(input d, output q); assign q = ~d; endmodule\n")
    (project / "helper.v").write_text("module helper(input a, output b); assign b = a; endmodule\n")
    bridge.prepare_design("demo", str(netlist), project_dir=str(project))
    target, _, _ = bridge.prepare_design("demo", str(project / selected), project_dir=str(project))
    files = re.search(r"VERILOG_FILES\s*=\s*(.*)", (target / "config.mk").read_text())[1].split()
    assert sorted(os.path.basename(f) for f in files) == used


def test_the_clock_field_works_on_the_second_run_of_a_netlist(bridge, commands, tmp_path):
    project = tmp_path / "demo"
    project.mkdir()
    netlist = project / "demo.cir.out"
    netlist.write_text("* t\na1 d clk ? ? q ? flop\n.model flop d_dff\n.end\n")

    def run(source, period):
        log = []
        target, _, _ = bridge.prepare_design(
            "demo", str(source), project_dir=str(project), clk_period=period, log_callback=log.append)
        return (target / "constraint.sdc").read_text(), "".join(log)

    run(netlist, 10)
    # The converted file is not the default, or a changed schematic would be missed
    assert bridge.detect_project_inputs(project)[0] == netlist
    sdc, log = run(project / "demo.v", 20)
    assert re.search(r"create_clock .*-period 20$", sdc, re.M) and "set_output_delay 4 " in sdc
    assert "Clock field" not in log

    own = project / "demo.sdc"
    own.write_text(own.read_text() + "# edited\n")
    sdc, log = run(project / "demo.v", 20)
    assert re.search(r"-period 10.00$", sdc, re.M) and "Clock field (20 ns) is not used" in log
    (project / "demo.v").write_text("module demo(input d, output q); assign q = d; endmodule\n")
    assert bridge.detect_project_inputs(project)[0] == project / "demo.v"


CLOCKED = "* t\na1 d clk ? ? q ? flop\n.model flop d_dff\n.end\n"


def staged_sdc(bridge, project, log, period=20):
    target, _, _ = bridge.prepare_design(
        "demo", str(project / "demo.cir.out"), clk_period=period, project_dir=str(project), log_callback=log.append)
    return (target / "constraint.sdc").read_text()


def test_an_edited_constraint_file_is_used_for_the_netlist(bridge, commands, tmp_path):
    project = tmp_path / "demo"
    project.mkdir()
    (project / "demo.cir.out").write_text(CLOCKED)
    log = []
    staged_sdc(bridge, project, log)
    sdc = project / "demo.sdc"
    sdc.write_text(sdc.read_text() + "set_false_path -from [get_ports d]\n")
    for _ in range(2):
        assert "set_false_path" in staged_sdc(bridge, project, log)
    assert any("your own demo.sdc" in line for line in log)


def test_a_constraint_file_from_an_older_version_does_not_beat_the_clock_field(bridge, commands, tmp_path):
    project = tmp_path / "demo"
    project.mkdir()
    (project / "demo.cir.out").write_text(CLOCKED)
    old = ("# SDC constraints for demo\n# Auto-generated by eSim Netlist-to-RTL converter\n\n"
           "create_clock [get_ports clk] -name core_clk -period 10.00\n"
           "create_generated_clock -name gen_clk_q -source [get_ports clk] -divide_by 2 [get_nets q]\n"
           "set_input_delay 2.00 -clock core_clk [get_ports {d}]\n")
    (project / "demo.sdc").write_text(old)
    log = []
    assert "-period 20.00" in staged_sdc(bridge, project, log)
    assert any("demo.sdc is from an older conversion and is not used" in line for line in log)
    target, _, _ = bridge.prepare_design(  # the same with the converted Verilog as input
        "demo", str(project / "demo.v"), clk_period=30, project_dir=str(project), log_callback=log.append)
    assert "-period 30\n" in (target / "constraint.sdc").read_text()
    assert any("set to the Clock field (30 ns)" in line for line in log)
    assert (project / "demo.sdc").read_text() == old
    (project / "demo.sdc").write_text(old + "set_false_path -from [get_ports d]\n")
    assert "set_false_path" in staged_sdc(bridge, project, log)


def test_constraints_of_a_ripple_counter_without_a_checksum_are_not_taken_as_edited(tmp_path):
    (tmp_path / "demo.cir.out").write_text(
        "* t\na1 nq clk ? ? q nq flop\na2 nr q ? ? r nr flop\n.model flop d_dff\n.end\n")
    from netlist_converter import NetlistToRTL
    converter = NetlistToRTL(str(tmp_path / "demo.cir.out"))
    converter.convert()
    sdc = Path(converter.sdc_file)
    body = sdc.read_text().partition("\n")[2]
    assert "create_generated_clock" in body
    sdc.write_text(body)
    assert openroad_bridge.is_old_conversion(sdc)
    sdc.write_text(body + "set_max_fanout 8 [current_design]\n")
    assert not openroad_bridge.is_old_conversion(sdc)


def test_unfinished_runs_do_not_delete_the_last_layout(bridge, tmp_path):
    project = make_project(tmp_path / "demo")
    out = finished_run(project)
    previous = out.with_name(out.name + "_previous")

    def next_run():
        bridge.set_aside_results("demo", "ihp-sg13g2", str(project))
        assert not list(out.glob("*.gds"))

    next_run()
    for _ in range(2):  # two runs that did not get to a layout
        (out / "checkpoints").mkdir()
        (out / "synth_stat.txt").write_text("partial")
        (out / "mine.webp").write_text("exported")
        next_run()
        assert (previous / "demo.gds").read_text() == "old"
        assert (previous / "checkpoints" / "5_route.odb").is_file()
        assert (previous / "mine.webp").is_file()
        assert not (previous / "synth_stat.txt").exists() and not (out / "synth_stat.txt").exists()
    (out / "demo.gds").write_text("new")
    next_run()
    assert (previous / "demo.gds").read_text() == "new"
    assert not (previous / "checkpoints").exists()


@pytest.mark.parametrize("ports", [
    "(* keep *) input clk, input d", '(* keep = "a, b" *) input wire clk, input d',
    "input [0:0] clk, input d", "input [1:0] clk, input d"])
def test_every_kind_of_clock_input_gets_its_clock(bridge, commands, tmp_path, ports):
    project = tmp_path / "demo"
    project.mkdir()
    (project / "demo.v").write_text(
        f"module demo({ports}, output reg q);\nalways @(posedge clk) q <= d;\nalways @(*) begin end\nendmodule\n")
    log = []
    target, _, _ = bridge.prepare_design("demo", str(project / "demo.v"), project_dir=str(project), log_callback=log.append)
    assert "[get_ports clk]" in (target / "constraint.sdc").read_text()
    assert not any("made inside the design" in line for line in log)


@pytest.mark.parametrize("close_tab", [False, True])
def test_quitting_does_not_wait_for_a_hanging_docker(window, monkeypatch, close_tab):
    dialog, viewer = window.dialog, window.viewer
    waits, release = [], threading.Event()
    monkeypatch.setattr(dialog, "STOP_AT_EXIT_SECONDS", 0.2)
    monkeypatch.setattr(dialog, "_dlg_call", lambda *_a, **_k: window.buttons.Yes)
    started = []

    def hang(*_a):
        started.append(threading.current_thread())
        release.wait(20)

    monkeypatch.setattr(viewer.bridge, "stop_flow", hang)
    signal = lambda: SimpleNamespace(disconnect=lambda: None)
    viewer.worker = SimpleNamespace(isRunning=lambda: True, wait=waits.append, log_line=signal(), status_update=signal(),
                                    pipeline_finished=signal(), harvesting=signal())
    begin = time.monotonic()
    if close_tab:
        assert viewer.prepare_to_close()
    else:
        viewer.stop_before_exit()
        assert waits == [5000]
    assert time.monotonic() - begin < 5
    assert len(started) == 1 and started[0].daemon
    release.set()
    viewer.worker = None
