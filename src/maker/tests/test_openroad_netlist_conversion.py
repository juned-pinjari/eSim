"""Checks that a converted netlist does the same as the circuit does in ngspice.

Each case comes from a chip in eSim's subcircuit library that was refused or converted wrongly."""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from netlist_converter import NetlistToRTL  # noqa: E402
from netlist_converter import spice_parser  # noqa: E402

GATES = """.model inv d_inverter
.model buffer d_buffer
.model and2 d_and
.model or2 d_or
.model tri d_tristate
.model up d_pullup
.model down d_pulldown
.model adc adc_bridge(in_low=1 in_high=2)
.model dac dac_bridge(out_low=0 out_high=5)
"""


def convert(folder, chip, pins="a b y", nets=None, extra=""):
    """Put one chip between input and output bridges and return the Verilog."""
    (folder / "chip.sub").write_text(f"* chip\n.subckt chip {pins}\n{chip}\n{GATES}.ends chip\n")
    net = folder / "top.cir.out"
    net.write_text(f"""* top
.include chip.sub
abin [a_in b_in] [a b] adc
x1 {nets or pins} chip
about [y] [y_out] dac
{extra}
{GATES}.end
""")
    return Path(NetlistToRTL(str(net)).convert()).read_text()


def test_unused_pin_does_not_shift_the_others(tmp_path):
    verilog = convert(tmp_path, "a1 [a b] y and2", pins="a ? b y", nets="a ? b y")
    assert "(y_out, a_in, b_in);" in verilog


def test_unconnected_gate_input_is_low_like_in_ngspice(tmp_path):
    verilog = convert(tmp_path, "a1 [a b c] y or2", pins="a b c y", nets="a b ? y")
    assert "(y_out, a_in, b_in, 1'b0);" in verilog


def test_pull_up_sets_the_level_of_a_disabled_tristate(tmp_path):
    verilog = convert(tmp_path, "a1 a b y tri\na2 y up")
    assert "assign y_out = b_in ? a_in : 1'b1;" in verilog
    assert "1'bz" not in verilog


def test_gate_and_input_pin_are_stronger_than_a_pull(tmp_path):
    verilog = convert(tmp_path, "a1 [a b] y and2\na2 y down\na3 a up")
    assert "(y_out, a_in, b_in);" in verilog


def test_quoted_include_from_another_computer(tmp_path):
    (tmp_path / "inner.sub").write_text(f".subckt inner p q\na1 p q inv\n{GATES}.ends inner\n")
    verilog = convert(tmp_path, '.include "/home/someone/eSim/library/inner/inner.sub"\nx1 a n inner\na2 [n b] y and2')
    assert "not " in verilog


def test_subcircuit_file_with_an_old_name_inside(tmp_path):
    (tmp_path / "latch2.sub").write_text(f".subckt latch p q\na1 p q inv\n{GATES}.ends latch\n")
    verilog = convert(tmp_path, ".include latch2.sub\nx1 a n latch2\na2 [n b] y and2")
    assert "not " in verilog


def test_bridges_inside_a_chip_are_connections(tmp_path):
    chip = "a1 [a b] [da db] adc\na2 [da db] dy and2\na3 [dy] [y] dac"
    (tmp_path / "chip.sub").write_text(f"* chip\n.subckt chip a b y\n{chip}\n{GATES}.ends chip\n")
    net = tmp_path / "top.cir.out"
    net.write_text("* top\n.include chip.sub\nx1 in1 in2 out chip\nv1 in1 0 pulse(0 5 0 1n 1n 1u 2u)\n.end\n")
    verilog = Path(NetlistToRTL(str(net)).convert()).read_text()
    assert "input in1" in verilog and "input in2" in verilog and "output out" in verilog
    assert "(x1_da, in1);" in verilog and "(x1_db, in2);" in verilog and "(out, x1_dy);" in verilog


@pytest.mark.parametrize("volts, level", [("5", "1'b1"), ("dc 5v", "1'b1"), ("3.3V", "1'b1"), ("0", "1'b0")])
def test_supply_inside_a_chip_is_a_constant(tmp_path, volts, level):
    verilog = convert(tmp_path, f"v1 vdd gnd {volts}\na1 [vdd] [en] adc\na2 [a b en] y and2")
    assert f"(y_out, a_in, b_in, {level});" in verilog


@pytest.mark.parametrize("part", ["m1 y b gnd gnd CMOSN W=1u", "q1 y b gnd npn1", "r1 b mid 1k\nc1 mid gnd 1n\na8 z w inv\na9 [mid] [z] adc"])
def test_analog_parts_inside_a_chip_are_refused(tmp_path, part):
    with pytest.raises(ValueError, match="analog"):
        convert(tmp_path, f"a1 a y inv\n{part}")


def test_leftover_test_source_inside_a_chip_is_ignored(tmp_path):
    chip = "v1 clk gnd pulse(0 5 0 1n 1n 1u 2u)\na1 [clk] [unused] adc\na2 [a b] y and2"
    assert "(y_out, a_in, b_in);" in convert(tmp_path, chip)
    with pytest.raises(ValueError, match="analog net 'clk'"):
        convert(tmp_path, chip.replace("[a b]", "[a b unused]"))


def test_outputs_that_fight_are_refused(tmp_path):
    with pytest.raises(ValueError, match="connected together"):
        convert(tmp_path, "a1 a y inv\na2 b y inv")


def test_gate_drawn_twice_is_kept_once_and_names_stay_unique(tmp_path):
    verilog = convert(tmp_path, "a1 a n inv\na2 a n inv\na3 b m inv\na4 [n m] y and2")
    names = [line.split()[1] for line in verilog.splitlines() if line.startswith("not ")]
    assert len(names) == 2 and len(set(names)) == 2


def test_two_pins_with_one_name_use_the_first_net_like_ngspice(tmp_path):
    verilog = convert(tmp_path, "a1 a y inv", pins="a a y", nets="a b y")
    assert "(y_out, a_in);" in verilog


BLOCK = """`timescale 1ns/1ps
// module fake(input x);
module My_FF(q, d, rst, clk);
  output reg q;
  input d, clk, rst;   // eSim numbers the pins in this order
  always @(posedge clk or posedge rst) if (rst) q <= 1'b0; else q <= d;
endmodule"""


def test_own_verilog_block_is_used(tmp_path):
    (tmp_path / "My_FF.v").write_text(BLOCK)
    chip = "a1 [a] [b] [r] [y] u1\na2 r down\n.model u1 my_ff(instance_id=1)"
    verilog = convert(tmp_path, chip)
    assert ".d(a_in), .clk(b_in), .rst(1'b0), .q(y_out)" in verilog
    # Renamed, because the flow may read the original file from the project folder too
    assert verilog.count("My_FF(") == 1 and "module top_My_FF(" in verilog
    assert "`timescale" not in verilog


def test_own_verilog_block_with_a_bus_has_its_highest_bit_first(tmp_path):
    (tmp_path / "gate2.v").write_text("module gate2(input [1:0] p, output q); assign q = p[1] & ~p[0]; endmodule\n")
    assert ".p({a_in, b_in}), .q(y_out)" in convert(tmp_path, "a1 [a b] [y] u1\n.model u1 gate2(instance_id=1)")


def test_missing_or_changed_verilog_block_is_explained(tmp_path):
    chip = "a1 [a] [b] [y] u1\n.model u1 my_ff(instance_id=1)"
    with pytest.raises(ValueError, match=r"put its \.v file next"):
        convert(tmp_path, chip)
    (tmp_path / "My_FF.v").write_text(BLOCK)
    with pytest.raises(ValueError, match="do not match module 'My_FF'"):
        convert(tmp_path, chip)


@pytest.mark.parametrize("text, volts", [("5", 5), ("5v", 5), ("-3.3V", -3.3), ("1800m", 1.8), (".5", 0.5), ("sin(0", None)])
def test_voltages_with_units(text, volts):
    assert spice_parser._parse_level(text) == (pytest.approx(volts) if volts is not None else None)


@pytest.mark.parametrize("chip, advice", [
    ("a1 [a] [b] [y] u1\n.model u1 my_ff(instance_id=1)", "copy their .v files"),
    ("a1 a y inv\nm1 y b gnd gnd CMOSN W=1u", "only of digital gates"),
    ("a1 a y inv\na2 b y inv", "only one output"),
    ("a1 a y inv\nx1 a b nowhere", ".sub file"),
])
def test_the_window_explains_a_refused_netlist(tmp_path, chip, advice):
    from openroad_bridge import diagnose_stage_failure
    with pytest.raises(ValueError) as error:
        convert(tmp_path, chip)
    report = diagnose_stage_failure(f"[INFO] Preparing design\n[ERROR] Pipeline exception: {error.value}\n", "all")
    assert report["error_tag"] == "NETLIST-CONVERSION"
    assert advice in report["action"]
    assert report["root_cause"] == str(error.value)


def write_netlist(folder, body):
    netlist = folder / "design_core.cir.out"
    netlist.write_text(f"* design_core\n{body}\n{GATES}.end\n")
    return netlist


SIMPLE_GATE = "a1 d q buffer"


@pytest.mark.parametrize("suffix, attribute", [
    (".v", None), (".sdc", "sdc_file"), ("_tb.v", "tb_file"),
])
def test_output_protects_owned_and_edited_files(tmp_path, caplog, suffix, attribute):
    import hashlib

    netlist = write_netlist(tmp_path, SIMPLE_GATE)
    converter = NetlistToRTL(netlist)
    original = tmp_path / ("design_core" + suffix)
    original.write_bytes(b"handwritten\r\n")
    first_alternate = tmp_path / ("design_core_netlist" + suffix)
    first_alternate.write_bytes(b"\xff")

    def run():
        rtl = converter.convert()
        return Path(getattr(converter, attribute) if attribute else rtl)

    with caplog.at_level("WARNING"):
        generated = run()
    assert generated == tmp_path / ("design_core_netlist2" + suffix)
    assert str(original) in caplog.text and str(generated) in caplog.text
    header, content = generated.read_bytes().split(b"\n", 1)
    assert header.endswith(hashlib.sha256(content).hexdigest().encode())
    write_netlist(tmp_path, "a1 changed result inv")
    assert run() == generated
    assert generated.read_bytes().split(b"\n", 1)[1] != content
    edited = generated.read_bytes() + b"edited\n"
    generated.write_bytes(edited)
    assert run() == tmp_path / ("design_core_netlist3" + suffix)
    assert original.read_bytes() == b"handwritten\r\n"
    assert first_alternate.read_bytes() == b"\xff"
    assert generated.read_bytes() == edited


def test_the_clock_field_sets_every_period(tmp_path):
    netlist = write_netlist(tmp_path, """
vclk en 0 pulse(0 5 0 1n 1n 2n 100n)
a1 d en ? ? q ? latch
a2 d en2 ? ? q2 ? latch
.model latch d_dlatch
""")
    converter = NetlistToRTL(netlist, period_ns=4)
    converter.convert()
    sdc = Path(converter.sdc_file).read_text()
    assert re.findall(r"-period (\S+)", sdc) == ["4.00", "4.00"]
    assert "set_input_delay 0.80" in sdc


def test_testbench_drives_each_bus_bit(tmp_path):
    netlist = write_netlist(tmp_path, """
v0 d[0] 0 5
v1 d[1] 0 pulse(0 5 0 1n 1n 30n 60n)
ain [d[0] d[1]] [x0 x1] adc
a1 [x0 x1] y and2
aout [y] [q] dac
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    testbench = Path(converter.tb_file).read_text()
    assert "d[0] = 1'b1;" in testbench
    assert "Periodic Pulse Stimulus: d[1] (period=60ns, pulse_width=30ns)" in testbench


def test_an_edited_older_constraint_file_is_kept(tmp_path):
    netlist = write_netlist(tmp_path, SIMPLE_GATE)
    converter = NetlistToRTL(netlist)
    converter.convert()
    sdc = Path(converter.sdc_file)
    edited = sdc.read_bytes().split(b"\n", 1)[1] + b"set_load 0.1 [all_outputs]\n"  # no checksum
    sdc.write_bytes(edited)
    converter.convert()
    assert Path(converter.sdc_file).name == "design_core_netlist.sdc"
    assert sdc.read_bytes() == edited


def test_similar_bus_labels_keep_their_own_stimulus(tmp_path):
    netlist = write_netlist(tmp_path, """
v0 d[0] 0 pulse(0 5 0 1n 1n 15n 30n)
v1 d[1] 0 5
v2 d<0> 0 pulse(0 5 0 1n 1n 40n 80n)
ain [d[0] d[1] d<0>] [x0 x1 x2] adc
a1 [x0 x1 x2] y and2
aout [y] [q] dac
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    testbench = Path(converter.tb_file).read_text()
    assert sorted(re.findall(r"Pulse Stimulus: \S+ \(period=(\d+)ns", testbench)) == ["30", "80"]


def test_a_second_clock_called_core_clk_keeps_both_clocks(tmp_path):
    netlist = write_netlist(tmp_path, """
v1 fast 0 pulse(0 5 0 1n 1n 5n 10n)
a1 d fast ? ? q ? latch
a2 d core_clk ? ? q2 ? latch
.model latch d_dlatch
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    names = re.findall(r"create_clock .*-name (\S+)", Path(converter.sdc_file).read_text())
    assert len(names) == len(set(names)) == 2


def test_output_replaces_older_generated_files(tmp_path):
    netlist = write_netlist(tmp_path, SIMPLE_GATE)
    converter = NetlistToRTL(netlist)
    rtl = Path(converter.convert())
    paths = [rtl, Path(converter.sdc_file), Path(converter.tb_file)]
    for path in paths:
        _, body = path.read_bytes().split(b"\n", 1)
        path.write_bytes(body)
    # Older versions wrote these files without a checksum
    assert paths == [Path(converter.convert()), Path(converter.sdc_file), Path(converter.tb_file)]
    assert all(b"SHA256:" in path.read_bytes().splitlines()[0] for path in paths)


def test_output_does_not_follow_symlinks(tmp_path):
    netlist = write_netlist(tmp_path, SIMPLE_GATE)
    link = tmp_path / "design_core.v"
    target = tmp_path / "missing.v"
    link.symlink_to(target)
    assert Path(NetlistToRTL(netlist).convert()).name == "design_core_netlist.v"
    assert link.is_symlink()
    assert not target.exists()


def test_bridge_uses_the_returned_rtl_and_sdc(tmp_path, monkeypatch):
    import openroad_bridge

    def no_container(*args, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(openroad_bridge.subprocess, "run", no_container)
    project = tmp_path / "project"
    project.mkdir()
    netlist = write_netlist(project, SIMPLE_GATE)
    (project / "design_core.v").write_text("module handwritten; endmodule\n")
    (project / "design_core_tb.v").write_text("module handwritten_tb; endmodule\n")
    handwritten_sdc = project / "design_core.sdc"
    handwritten_sdc.write_text("create_clock -name user_clock -period 25\n")
    bridge = openroad_bridge.OpenROADBridge(workspace_root=tmp_path)
    bridge.prepare_design("design_core", netlist, project_dir=project)
    design_core = tmp_path / "esim_projects/designs/sky130hd/design_core"
    config = (design_core / "config.mk").read_text()
    assert "design_core_netlist.v" in config
    assert "design_core_netlist_tb.v" not in config
    assert (design_core / "design_core_netlist_tb.v").is_file()
    assert (design_core / "constraint.sdc").read_bytes() == handwritten_sdc.read_bytes()
    other_sdc = handwritten_sdc.rename(project / "other.sdc")
    bridge.prepare_design("design_core", netlist, project_dir=project)
    assert (design_core / "constraint.sdc").read_bytes() == (project / "design_core.sdc").read_bytes()
    bridge.prepare_design("design_core", netlist, project_dir=project, sdc_file=other_sdc)
    assert (design_core / "constraint.sdc").read_bytes() == other_sdc.read_bytes()


DFF = ".model flop d_dff"


def test_only_clock_pin_inputs_get_clocks_with_their_own_periods(tmp_path):
    netlist = write_netlist(tmp_path, f"""
ain [CLK data fast spare gate_en] [c d f spare_d gate_en_d] adc
vclk clk 0 pulse(0, 5, 0, 1n, 1n, 50n, 100n)
vfast fast 0 pulse(0 5 0 1n 1n 0.5n 1.5NS)
vdata DATA 0 pulse(0 5 0 1n 1n 90n 200n)
aclk c c_inv inv
xgate c_inv gate_en_d gated clock_gate
.subckt clock_gate CLOCK_IN gate_en clock_out
a1 [clock_in gate_en] CLOCK_OUT and2
.ends
a1 d gated ? ? q1 ? flop
a2 d f ? ? q2 ? flop
a3 d spare_d ? ? q3 ? flop
aout [q1 q2 q3] [out1 out2 out3] dac
{DFF}
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    sdc = Path(converter.sdc_file).read_text()
    assert "create_clock [get_ports CLK] -name CLK -period 100.00" in sdc
    assert "create_clock [get_ports fast] -name core_clk -period 1.50" in sdc
    assert "create_clock [get_ports spare] -name spare -period 1.50" in sdc
    assert "[get_ports {data gate_en}]" in sdc
    assert "create_clock [get_ports data]" not in sdc
    assert "posedge gated" in Path(converter.convert()).read_text()


@pytest.mark.parametrize("period, expected", [
    ("10f", 1e-5), ("2p", .002), ("1001p", 1.001), ("100n", 100), ("0.5u", 500),
    ("2m", 10), ("1k", 10), ("2s", 10),  # only suits a simulation
    ("1e-7", 100), ("bad", 10), ("0", 10), ("-1n", 10), ("1e999", 10), ("", 10),
])
def test_latch_enable_period_and_fallback(tmp_path, period, expected):
    netlist = write_netlist(tmp_path, f"""
vclk en 0 pulse(0 5 0 1n 1n 2n {period})
a1 d en ? ? q ? latch
.model latch d_dlatch
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    sdc = Path(converter.sdc_file).read_text()
    clock = next(line for line in sdc.splitlines() if line.startswith("create_clock "))
    assert clock.startswith("create_clock [get_ports en] ")
    assert float(clock.split()[-1]) == pytest.approx(expected)


def test_pulsed_combinational_input_keeps_virtual_clock(tmp_path):
    netlist = write_netlist(tmp_path, """
ain [clk] [d] adc
vclk clk 0 pulse(0 5 0 1n 1n 50n 100n)
a1 d q buffer
aout [q] [out] dac
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    assert "create_clock -name virtual_clk -period 10.00" in Path(converter.sdc_file).read_text()


@pytest.mark.parametrize("line, groups", [
    ("a1 [d[0] d[1]] [x0 x1] adc", [["d[0]", "d[1]"], ["x0", "x1"]]),
    ("a1 [ ~d[0] d<1> ] [x0 x1 ] adc", [["~d[0]", "d<1>"], ["x0", "x1"]]),
    ("a1 [a [0]] [x0 x1] adc", [["a", "[0]"], ["x0", "x1"]]),
    ("a1 [a [0] [x0 x1] adc", [["a", "[0]"], ["x0", "x1"]]),
    ("a1 [a] [0] adc", [["a"], ["0"]]),
    ("a1 d[0] y buffer", [["d[0]"], ["y"]]),
])
def test_spice_vector_tokens(line, groups):
    assert spice_parser.parse_string(line).instances[0].port_groups == groups


@pytest.mark.parametrize("bit0, bit1", [("d[0]", "d[1]"), ("d<0>", "d<1>")])
def test_adc_bus_bits_both_reach_the_gate(tmp_path, bit0, bit1):
    netlist = write_netlist(tmp_path, f"""
a1 [{bit0} {bit1}] [x0 x1] adc
a2 [x0 x1] y and2
a3 [y] [out] dac
""")
    rtl = Path(NetlistToRTL(netlist).convert()).read_text()
    assert "input [1:0] d" in rtl
    assert "and and2 (out, d_0_, d_1_);" in rtl


def test_colliding_nets_have_separate_ports_and_wires(tmp_path):
    netlist = write_netlist(tmp_path, """
ain [a-b a_b a_b_2 d[0] d<0> d[1] d] [i0 i1 i2 i3 i4 i5 i6] adc
a1 [i0 i3] n-a and2
a2 [i1 i4] n_a or2
a3 [n-a n_a i2 i5 i6] z and2
aout [z] [n+a] dac
""")
    rtl = Path(NetlistToRTL(netlist).convert()).read_text()
    assert "input a_b," in rtl and "input a_b_2," in rtl and "input a_b_2_2," in rtl
    assert "output n_a" in rtl
    assert "input [1:0] d_2" in rtl and "input d_0__2" in rtl and "input d," in rtl
    assert "wire n_a_2;" in rtl and "wire n_a_3;" in rtl
    assert "and and2_2 (n_a, n_a_2, n_a_3, a_b_2_2, d_1_, d);" in rtl


def test_case_insensitive_nets_bind_once_across_subcircuit(tmp_path):
    netlist = write_netlist(tmp_path, """
ain [CLK clk] [c1 c2] adc
vclk clk 0 pulse(0 5 0 1n 1n 50n 100n)
x1 c1 Q chip
a1 [c2 q] y and2
aout [y] [OUT] dac
.subckt chip Clock out
a1 clock OUT buffer
.ends
""")
    converter = NetlistToRTL(netlist)
    rtl = Path(converter.convert()).read_text()
    assert rtl.count("input CLK") == 1
    assert "(Q, CLK);" in rtl and "(OUT, CLK, Q);" in rtl


def test_flattening_keeps_outer_and_inner_nets_separate(tmp_path):
    netlist = write_netlist(tmp_path, """
x1 d q chip
a1 x1_mid y inv
.subckt chip d q
a1 d mid buffer
a2 mid q inv
.ends
""")
    rtl = Path(NetlistToRTL(netlist).convert()).read_text()
    assert "wire x1_mid_2;" in rtl
    assert "(x1_mid_2, d);" in rtl and "(q, x1_mid_2);" in rtl


def test_colliding_output_labels_keep_separate_drivers(tmp_path):
    netlist = write_netlist(tmp_path, """
ain [data] [d] adc
a1 d q0 buffer
a2 d q1 inv
aout [q0 q1] [out-a out_a] dac
""")
    rtl = Path(NetlistToRTL(netlist).convert()).read_text()
    assert "output out_a," in rtl and "output out_a_2" in rtl
    assert "buf buffer (out_a, data);" in rtl
    assert "not inv (out_a_2, data);" in rtl


def test_bus_bit_used_as_clock_has_its_own_constraint(tmp_path):
    netlist = write_netlist(tmp_path, f"""
ain [d[0] d[1]] [data clk] adc
vclk d[1] 0 pulse(0 5 0 1n 1n 50n 100n)
a1 data clk ? ? q ? flop
aout [q] [out] dac
{DFF}
""")
    converter = NetlistToRTL(netlist)
    converter.convert()
    sdc = Path(converter.sdc_file).read_text()
    assert "create_clock [get_ports {d[1]}] -name core_clk -period 100.00" in sdc
    assert "[get_ports {d[0]}]" in sdc


BRIDGED_AND = """abin [a b] [da db] adc
a1 [da db] dy and2
about [dy] [y] dac"""


@pytest.mark.parametrize("supply, level", [("v2 vcc gnd 5", "1'b1"), ("", "1'b1"), ("v2 VCC gnd 0", "1'b0")])
@pytest.mark.parametrize("chip", [BRIDGED_AND, "a1 [a b] y and2"])
def test_a_pin_tied_to_vcc_is_high(tmp_path, supply, level, chip):
    net = tmp_path / "top.cir.out"
    net.write_text(f"* top\n{supply}\nx1 a vcc y chip\n.subckt chip a b y\n{chip}\n{GATES}.ends chip\n.end\n")
    verilog = Path(NetlistToRTL(str(net)).convert()).read_text()
    gate = re.search(r"^and .*;", verilog, re.MULTILINE).group(0)
    assert gate.endswith(f", {level});")
    assert "input vcc" not in verilog


def own_block(folder, block, name="top"):
    net = folder / f"{name}.cir.out"
    net.write_text(f"* top\na1 [a] [b] [y] u1\n.model u1 {block}(instance_id=1)\n.end\n")
    return Path(NetlistToRTL(str(net)).convert()).read_text()


def test_a_signal_can_have_the_name_of_its_block(tmp_path):
    (tmp_path / "count.v").write_text("""module count(input a, input b, output y);
reg [1:0] count;
always @(posedge a) count <= count + b;
half #(.W(1)) h1 (count[1], y);
endmodule : count
module half #(parameter W=1) (input half_in, output half);
assign half = half_in;
endmodule
""")
    verilog = own_block(tmp_path, "count")
    assert "module top_count(" in verilog and "top_count u1 (" in verilog
    assert "reg [1:0] count;" in verilog and "count <= count + b;" in verilog
    assert "top_half #(.W(1)) h1 (" in verilog and "module top_half #(" in verilog
    assert "output half);" in verilog and "assign half = half_in;" in verilog
    assert "top_count" in verilog.split("endmodule")[2].splitlines()[1]  # the end label


def test_modules_of_a_block_in_other_files_are_included(tmp_path):
    (tmp_path / "blk.v").write_text("module blk((* keep *) input a, input b, output y); mid m(a, b, y); endmodule\n")
    (tmp_path / "mid.v").write_text("module mid(input a, input b, output y); leaf #(1) l(a, b, y); endmodule\n")
    (tmp_path / "cells.v").write_text("module leaf #(parameter P=0) (input a, input b, output y); assign y = a & b; endmodule\n")
    (tmp_path / "unused.v").write_text("module unused(input a); endmodule\n")
    verilog = own_block(tmp_path, "blk")
    for name in ("blk", "mid", "leaf"):
        assert len(re.findall(rf"\bmodule top_{name}\b", verilog)) == 1
    assert "top_mid m(" in verilog and "top_leaf #(1) l(" in verilog
    assert "unused" not in verilog


def test_an_earlier_result_is_not_used_as_the_block(tmp_path):
    (tmp_path / "cnt.v").write_text("module counter(input z, input a, output y); assign y = z & ~a; endmodule\n")
    first = own_block(tmp_path, "counter", name="counter")
    assert own_block(tmp_path, "counter", name="counter") == first
    assert first.count("endmodule") == 2
