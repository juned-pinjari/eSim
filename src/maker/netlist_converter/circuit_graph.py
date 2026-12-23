# =====================================================================
#          FILE: circuit_graph.py
#
#   DESCRIPTION: Builds a connectivity graph from a parsed XSPICE
#                netlist and extracts the digital core: module ports,
#                internal wires, gate instances, and clock info.
#
# Developed by: FOSSEE, IIT Bombay - eSim-OpenROAD Flow
# eSim-OpenROAD Flow Automation
#  ORGANIZATION: eSim Team at FOSSEE, IIT Bombay
#       CREATED: 2026-09-30
# =====================================================================

"""Digital circuit extraction from parsed XSPICE netlists.

The key idea: eSim digital netlists are *simulation testbenches* with
analog voltage sources, load resistors, and ADC/DAC bridges wrapping
the actual digital core.  This module identifies the digital boundary
by tracing ``adc_bridge`` and ``dac_bridge`` instances, then classifies
every net as an input port, output port, or internal wire.
"""

import itertools
import math
import re
from dataclasses import dataclass, field

try:
    from . import xspice_primitives as xp
    from .custom_verilog import find_block
    from .spice_parser import parse_time
except ImportError:
    import xspice_primitives as xp
    from custom_verilog import find_block
    from spice_parser import parse_time


# ── Data Structures ────────────────────────────────────────────────

@dataclass
class PortInfo:
    """A top-level module port."""
    name: str                # legalized Verilog name (or bus stem)
    direction: str           # "input" or "output"
    spice_analog_net: str    # original analog-side net (for traceability)
    spice_digital_net: str   # digital-side net inside the core
    width: int = 1           # 1 for scalar, >1 for vector bus
    is_bus: bool = False     # True if multi-bit vector bus
    bus_msb: int = 0         # MSB index (e.g. 31)
    bus_lsb: int = 0         # LSB index (e.g. 0)
    bit_map: dict = field(default_factory=dict)  # index -> legalized scalar net
    bit_nets: dict = field(default_factory=dict)  # index -> net in the netlist


@dataclass
class MacroInstance:
    """A subcircuit, hard macro, or memory block instance."""
    inst_name: str
    subckt_name: str
    port_map: dict = None    # formal_port -> legalized_net
    nets: list = None        # Positional nets if no formal port map


@dataclass
class GateInstance:
    """A digital gate ready for Verilog emission."""
    inst_name: str
    gate_type: str          # Verilog primitive: "and", "xor", "not", etc.
    model_type: str         # XSPICE model: "d_and", "d_xor", etc.
    inputs: list            # list of net names (legalized)
    outputs: list           # list of net names (legalized)
    pin_map: dict = None    # pin_name → legalized net (sequential only)
    block: object = None    # custom_verilog.VerilogBlock of a custom block
    connections: list = None  # custom block: (port name, [nets, highest bit first])


@dataclass
class GeneratedClockInfo:
    """Information about a derived/generated clock in sequential circuits."""
    name: str               # SDC clock identifier (e.g. "gen_clk_q0")
    target_net: str         # The net carrying the generated clock
    source_clock: str       # Name of source clock (master clock port or parent)
    master_port: str        # Top-level master clock port
    divide_by: int = 2      # Frequency division factor relative to master clock
    driver_gate: str = None # Driving gate instance name
    driver_pin: str = "q"   # "q" or "qbar"
    driver_register: str = None  # Verilog register behind the clock


@dataclass
class DigitalCircuit:
    """Fully extracted digital circuit, ready for Verilog emission."""
    module_name: str
    ports: list             # list of PortInfo
    wires: list             # list of legalized internal wire names
    gates: list             # list of GateInstance
    constant_nets: dict = field(default_factory=dict)  # net → "1'b0"/"1'b1"
    clock_net: str = None   # legalized clock port name (if detected)
    clock_period: float = None  # in seconds (from pulse source)
    needs_escape: bool = False  # whether the module name requires a Verilog escape sequence
    generated_clocks: list = field(default_factory=list)  # list of GeneratedClockInfo
    macro_instances: list = field(default_factory=list)   # list of MacroInstance
    other_clocks: list = field(default_factory=list)  # further input ports that clock flip-flops
    clock_periods: dict = field(default_factory=dict)  # input clock port -> seconds


# ── Identifier Legalization ────────────────────────────────────────

_LEGALIZED_CACHE = {}


def legalize_name(spice_name):
    """Convert a SPICE net name to a valid Verilog identifier.

    Rules:
    - Replace hyphens with underscores
    - Prefix with ``n_`` if the name starts with a digit
    - Replace any remaining non-alphanumeric/underscore characters
    """
    if spice_name in _LEGALIZED_CACHE:
        return _LEGALIZED_CACHE[spice_name]

    name = spice_name.replace("-", "_")
    name = re.sub(r'[^a-zA-Z0-9_]', '_', name)
    if name and name[0].isdigit():
        name = "n_" + name
    if not name:
        name = "unnamed"

    _LEGALIZED_CACHE[spice_name] = name
    return name


def _unique_name(base, used):
    name, number = base, 1
    while name in used:
        number += 1
        name = f"{base}_{number}"
    used.add(name)
    return name


# ── Subcircuit Flattening ──────────────────────────────────────────

def _remap_net(net, port_map, prefix, used):
    """Substitute a net name using a port map, or prefix it if internal.

    If *net* is a formal port of a subcircuit, replace it with the
    actual net from the parent.  Otherwise, prefix it to avoid aliasing.
    """
    key = net.lower()
    if key in ("gnd", "0"):
        return net  # ground everywhere, even as a pin name
    if key not in port_map and key == "vcc":
        return net
    if key not in port_map:
        port_map[key] = _unique_name(f"{prefix}_{net}", used)
    return port_map[key]


def _remap_port_groups(groups, port_map, prefix, used):
    """Apply port mapping or prefixing to every net in port groups."""
    return [
        [_remap_net(n, port_map, prefix, used) for n in group]
        for group in groups
    ]


class IncompleteNetlistError(ValueError):
    """Part of the netlist cannot be converted, so the Verilog would silently lack logic."""

    incomplete_netlist = True


def _is_flattenable_subcircuit(subckt, all_subcircuits, top_models, visited=None):
    """Determine whether a subcircuit contains digital gate primitives or nested
    subcircuits with digital primitives, and can therefore be flattened into gate-level RTL.
    Returns False for empty, external, blackbox, macro, or analog-only subcircuits.
    """
    if subckt is None:
        return False
    if visited is None:
        visited = set()
    sub_name = getattr(subckt, "name", None)
    if sub_name:
        if sub_name in visited:
            return False
        visited.add(sub_name)

    all_known_models = dict(top_models)
    if hasattr(subckt, "models") and isinstance(subckt.models, dict):
        all_known_models.update(subckt.models)
    elif hasattr(subckt, "models") and isinstance(subckt.models, (list, tuple)):
        all_known_models.update({m.name: m for m in subckt.models})

    for inst in getattr(subckt, "instances", []):
        m = all_known_models.get(inst.model_name)
        if m and (xp.is_digital_gate(m.model_type) or xp.is_bridge(m.model_type)):
            return True
        if m and "instance_id" in m.params:  # the user's own Verilog block, made with NgVeri
            return True
        if xp.is_digital_gate(inst.model_name):
            return True

    for nested_si in getattr(subckt, "subckt_instances", []):
        nested_sub = all_subcircuits.get(nested_si.subckt_name)
        if nested_sub and _is_flattenable_subcircuit(nested_sub, all_subcircuits, all_known_models, visited):
            return True

    return False


def _check_pins(instance, subckt):
    # ".subckt inv a y params: v=1" has two pins
    def pins(names):
        return sum(1 for _ in itertools.takewhile(lambda n: "=" not in n and n.lower() != "params:", names))

    nets, ports = pins(instance.nets), pins(subckt.ports)
    if nets != ports:
        raise IncompleteNetlistError(
            f"'{instance.name}' connects {nets} nets to subcircuit '{subckt.name}', which has {ports} pins."
        )


def _inner_constants(subckt, port_map, prefix, used):
    """Return {analog net: constant} for the voltage sources inside a subcircuit.

    Raises IncompleteNetlistError when analog parts take part in the logic, because the Verilog
    would be without them."""
    active = [name for name in subckt.analog_parts if name[0].lower() not in "rc"]
    if active:
        raise IncompleteNetlistError(
            f"Subcircuit '{subckt.name}' has analog parts between its gates: {', '.join(active[:5])}"
            f"{' ...' if len(active) > 5 else ''}. They have no digital logic equivalent."
        )

    if not subckt.instances and not subckt.subckt_instances:
        raise IncompleteNetlistError(f"Subcircuit '{subckt.name}' has no digital logic inside.")

    constants, driven = {}, set(subckt.ports)
    for source in subckt.voltage_sources:
        if not source.is_pulse and source.dc_value is not None and source.net_minus.lower() in ("0", "gnd"):
            constants[source.net_plus] = "1'b1" if source.dc_value > 0 else "1'b0"
    bridges = [
        (subckt.models[inst.model_name].model_type, inst.port_groups) for inst in subckt.instances
        if inst.model_name in subckt.models and xp.is_bridge(subckt.models[inst.model_name].model_type)
    ]
    for kind, groups in bridges:
        if kind == "dac_bridge":
            driven.update(net for group in groups[1:2] for net in group)
    for nested in subckt.subckt_instances:
        driven.update(nested.nets)
    connections = [net for inst in subckt.instances for group in inst.port_groups for net in group]
    connections += [*subckt.ports, *(net for nested in subckt.subckt_instances for net in nested.nets)]
    analog = {net.lower() for nets in subckt.analog_parts.values() for net in nets}
    analog.update(source.net_plus.lower() for source in subckt.voltage_sources)
    for kind, groups in bridges:
        for net, digital in zip(*groups[:2]) if kind == "adc_bridge" else ():
            if net in constants or net in driven or connections.count(digital) < 2:
                continue
            if net.lower() in analog:
                raise IncompleteNetlistError(
                    f"Subcircuit '{subckt.name}' takes a logic level from the analog net '{net}'. "
                    "It has no digital logic equivalent."
                )
            constants[net] = "1'b0"  # nothing connected
    return {_remap_net(net, port_map, prefix, used): value for net, value in constants.items()}


def _flatten_subckt(subckt, port_map, prefix, out_instances, out_models,
                    all_subcircuits, out_constants, used):
    """Inline a subcircuit's instances into the parent netlist.

    Parameters
    ----------
    subckt : spice_parser.SubCircuit
    port_map : dict
        Maps subcircuit formal port names to actual parent nets.
    prefix : str
        Instance prefix for unique naming (e.g. "x1").
    out_instances : list
        Accumulator for flattened Instance objects.
    out_models : dict
        Accumulator for model definitions.
    all_subcircuits : dict
        All known subcircuit definitions (for recursive flattening).
    out_constants : dict
        Accumulator for analog nets with a fixed level.
    """
    out_constants.update(_inner_constants(subckt, port_map, prefix, used))
    try:
        from .spice_parser import Instance, ModelDef
    except ImportError:
        from spice_parser import Instance, ModelDef

    # Merge models from subcircuit with prefixed names to avoid
    # namespace collisions (e.g. subcircuit's "u2" vs top-level "u2")
    model_name_map = {}  # old_name → prefixed_name
    for old_name, model_def in subckt.models.items():
        new_name = f"{prefix}_{old_name}"
        model_name_map[old_name] = new_name
        out_models[new_name] = ModelDef(
            name=new_name,
            model_type=model_def.model_type,
            params=model_def.params,
            source_dir=model_def.source_dir,
        )

    # Inline a-instances with net substitution and model name remapping
    for inst in subckt.instances:
        remapped_groups = _remap_port_groups(inst.port_groups, port_map, prefix, used)
        remapped_model = model_name_map.get(inst.model_name, inst.model_name)
        new_inst = Instance(
            name=f"{prefix}_{inst.name}",
            port_groups=remapped_groups,
            model_name=remapped_model,
        )
        out_instances.append(new_inst)

    # Recursively flatten nested x-instances inside this subcircuit
    for nested_si in subckt.subckt_instances:
        nested_subckt = all_subcircuits.get(nested_si.subckt_name)
        if nested_subckt is None:
            raise IncompleteNetlistError(
                f"Subcircuit '{nested_si.subckt_name}' (used by '{subckt.name}') was not found. "
                "Add its .sub file to the project or the eSim subcircuit library."
            )
        _check_pins(nested_si, nested_subckt)

        # Build nested port map: nested formal → parent actual
        nested_port_map = {}
        for formal, net in zip(nested_subckt.ports, nested_si.nets):
            # The net from the nested x-line may itself be a formal
            # port of the current subcircuit — resolve through port_map
            nested_port_map.setdefault(formal.lower(), _remap_net(net, port_map, prefix, used))

        _flatten_subckt(
            nested_subckt, nested_port_map,
            f"{prefix}_{nested_si.name}",
            out_instances, out_models, all_subcircuits, out_constants, used,
        )


def _group_ports_into_buses(ports_list, used=None):
    """Consolidates scalar indexed ports (e.g. data[0]..data[31], data<0>..data<31>, or data_0_..data_31_)
    into multi-bit vector bus PortInfo instances ([31:0] data).
    Preserves scalar ports for non-indexed signals and bare alphanumerics (e.g. a0..a3).
    """
    vec_re = re.compile(r'^(.+?)(?:\[(\d+)\]|<(\d+)>|_(\d+)_)$')

    if used is None:
        used = {p.name for p in ports_list}
    indexed_groups = {}  # (raw stem, direction) -> {index: PortInfo}
    first_seen_pos = {}  # (stem, direction) -> int (first index in ports_list)
    standalone = {}      # int -> PortInfo

    for i, p in enumerate(ports_list):
        m = vec_re.match(p.spice_analog_net or p.name)
        if not m:
            standalone[i] = p
            continue
        stem = m.group(1)
        idx = int(m.group(2) or m.group(3) or m.group(4))
        key = (stem.lower(), p.direction)
        items = indexed_groups.setdefault(key, {})
        if idx in items:
            standalone[i] = p  # e.g. d[0] and d<0> are distinct nets
        else:
            first_seen_pos.setdefault(key, (i, stem))
            items[idx] = p

    slots = {}
    for pos, p in standalone.items():
        slots[pos] = p

    for key, items in indexed_groups.items():
        _, direction = key
        pos, stem = first_seen_pos[key]
        if len(items) > 1:
            stem = _unique_name(legalize_name(stem), used)
            min_i, max_i = min(items), max(items)
            bit_map = {idx: p.name for idx, p in items.items()}
            slots[pos] = PortInfo(
                name=stem,
                direction=direction,
                spice_analog_net=f"{stem}[{max_i}:{min_i}]",
                spice_digital_net=f"{stem}[{max_i}:{min_i}]",
                width=(max_i - min_i + 1),
                is_bus=True,
                bus_msb=max_i,
                bus_lsb=min_i,
                bit_map=bit_map,
                bit_nets={idx: p.spice_analog_net for idx, p in items.items()}
            )
        else:
            slots[pos] = next(iter(items.values()))

    return [slots[k] for k in sorted(slots.keys())]


def _gate_nets(digital_gates):
    """Return (nets read by the gates, nets driven by them)."""
    used, driven = [], []
    for inst, model in digital_gates:
        prim = xp.get_primitive(model.model_type)
        resolve = _resolve_combinational_ports if xp.is_combinational(model.model_type) \
            else _resolve_sequential_ports
        gate_in, gate_out = resolve(inst, prim)
        used.extend(gate_in)
        driven.extend(gate_out)
    return used, driven


def _bridge_links(top_instances, adc_bridges, dac_bridges, constants):
    """Return buffers for the bridges that are not at the edge of the design."""
    try:
        from .spice_parser import Instance, ModelDef
    except ImportError:
        from spice_parser import Instance, ModelDef

    top = {id(inst) for inst in top_instances}
    dac_nets = {net for bridge in dac_bridges for group in bridge.port_groups[1:2] for net in group}
    links = []
    for bridge in adc_bridges + dac_bridges:
        if len(bridge.port_groups) < 2:
            continue
        is_adc = any(bridge is adc for adc in adc_bridges)
        for bit, (source, target) in enumerate(zip(*bridge.port_groups[:2])):
            if id(bridge) in top and not (is_adc and source in dac_nets):
                continue
            if source in constants or source.lower() in ("0", "gnd") or target.lower() in ("0", "gnd"):
                continue
            name = f"{bridge.name}_{bit}"
            links.append((Instance(name, [[source], [target]], name), ModelDef(name, "d_buffer")))
    return links


def _drop_repeated_gates(gates):
    """Remove gates that are drawn twice in parallel, and refuse nets where drivers can fight."""
    seen, names, kept, drivers = set(), set(), [], {}
    for gate in gates:
        key = (gate.model_type, tuple(gate.inputs), tuple(gate.outputs))
        if gate.block is None and key in seen:
            continue
        seen.add(key)
        # Gates can share one .model line, which gives them the same name
        name, number = gate.inst_name, 1
        while gate.inst_name in names:
            number += 1
            gate.inst_name = f"{name}_{number}"
        names.add(gate.inst_name)
        kept.append(gate)
        if gate.block is None:
            for net in gate.outputs:
                if not net.startswith("1'b"):
                    drivers.setdefault(net, []).append(gate)
    for net, on_net in drivers.items():
        if len(on_net) > 1 and any(gate.model_type != "d_tristate" for gate in on_net):
            blocks = ", ".join(f"'{gate.inst_name}'" for gate in on_net[:5])
            raise IncompleteNetlistError(f"The outputs of {blocks} are connected together (net '{net}').")
    return kept


def _open_inputs(digital_gates, custom_blocks, custom_outputs, adc_bridges, macros, known):
    """Return {net: "1'b0"} for gate inputs that nothing drives. ngspice reads an unconnected
    digital node as 0, while synthesis would be free to pick any value."""
    used, gate_outputs = _gate_nets(digital_gates)
    driven = set(known) | custom_outputs | set(gate_outputs)
    for inst, _ in custom_blocks:
        used.extend(net for group in inst.port_groups for net in group)
    for bridge in adc_bridges:
        driven.update(net for group in bridge.port_groups[1:2] for net in group)
    outside = {net for macro in macros for net in macro.nets}
    return {net: "1'b0" for net in used if net not in driven and net not in outside}


# ── Core Extraction ───────────────────────────────────────────────

def extract_circuit(parsed_netlist, module_name, needs_escape=False):
    """Extract the digital core from a *flat* (non-hierarchical) netlist.

    Parameters
    ----------
    parsed_netlist : spice_parser.ParsedNetlist
        Output of ``spice_parser.parse_file()``.
    module_name : str
        Desired Verilog module name.

    Returns
    -------
    DigitalCircuit
        Ready for the Verilog emitter.

    Raises
    ------
    RuntimeError
        If the netlist has no digital gates (analog-only circuit).
    """
    models = dict(parsed_netlist.models)

    # ── Step 0: Flatten subcircuit instances ───────────────────────
    # If the top level has x-instances, inline their gates with
    # net-name substitution based on port binding.
    all_instances = list(parsed_netlist.instances)
    macro_instances = []
    inner_constants = {}
    raw_nets = {net for inst in all_instances for group in inst.port_groups for net in group}
    raw_nets.update(net for inst in parsed_netlist.subckt_instances for net in inst.nets)
    raw_nets.update(net for source in parsed_netlist.voltage_sources for net in (source.net_plus, source.net_minus))
    supplies = {net for net in raw_nets if net.lower() == "vcc"}

    for si in parsed_netlist.subckt_instances:
        subckt = parsed_netlist.subcircuits.get(si.subckt_name)
        if _is_flattenable_subcircuit(subckt, parsed_netlist.subcircuits, models):
            _check_pins(si, subckt)
            # Build port mapping: subckt_port → actual_net
            port_map = {}
            for formal, actual in zip(subckt.ports, si.nets):
                port_map.setdefault(formal.lower(), actual)  # ngspice uses the first matching pin

            # Recursively flatten nested subcircuits inside this subckt
            _flatten_subckt(
                subckt, port_map, si.name, all_instances, models,
                parsed_netlist.subcircuits, inner_constants, raw_nets
            )
        else:
            # Macro, memory block, or external blackbox module
            inst_legal = legalize_name(si.name)
            subckt_legal = legalize_name(si.subckt_name)
            if subckt is not None and subckt.ports:
                pmap, pin_names, used_pins = {}, {}, set()
                for formal, actual in zip(subckt.ports, si.nets):
                    pin = formal.lower()
                    if pin not in pin_names:
                        pin_names[pin] = _unique_name(legalize_name(formal), used_pins)
                    pmap[pin_names[pin]] = actual
                macro_instances.append(MacroInstance(
                    inst_name=inst_legal,
                    subckt_name=subckt_legal,
                    port_map=pmap,
                    nets=si.nets
                ))
            else:
                macro_instances.append(MacroInstance(
                    inst_name=inst_legal,
                    subckt_name=subckt_legal,
                    port_map=None,
                    nets=si.nets
                ))

    # VCC becomes an input port in a schematic with bridges. Without them it is a fixed level.
    has_bridges = any(
        models.get(inst.model_name) and xp.is_bridge(models[inst.model_name].model_type)
        for inst in parsed_netlist.instances
    )
    for net in supplies:
        inner_constants.pop(net, None)
        if not has_bridges:
            low = any(source.net_plus == net and source.dc_value is not None and source.dc_value <= 0
                      for source in parsed_netlist.voltage_sources)
            inner_constants[net] = "1'b0" if low else "1'b1"

    # Classify instances by role
    adc_bridges = []   # input boundary
    dac_bridges = []   # output boundary
    digital_gates = [] # actual gates
    not_converted = []
    ties = []          # (instance, constant) of d_pullup / d_pulldown
    custom_blocks = [] # (instance, VerilogBlock)

    for inst in all_instances:
        model = models.get(inst.model_name)
        if model is None:
            not_converted.append(f"'{inst.name}' (model '{inst.model_name}' is not defined)")
            continue

        mtype = model.model_type

        if xp.is_bridge(mtype):
            if mtype == "adc_bridge":
                adc_bridges.append(inst)
            else:
                dac_bridges.append(inst)
        elif xp.is_digital_gate(mtype):
            digital_gates.append((inst, model))
        elif mtype in xp.TIE_CELLS:
            ties.append((inst, xp.TIE_CELLS[mtype]))
        else:
            block = find_block(mtype, [model.source_dir, parsed_netlist.source_dir])
            if block is None:
                not_converted.append(f"'{inst.name}' (type '{mtype}')")
            elif [len(g) for g in inst.port_groups] != [width for _, _, width in block.ports]:
                not_converted.append(f"'{inst.name}' (its pins do not match module '{block.module}')")
            else:
                custom_blocks.append((inst, block))

    # A bridge inside a chip, or between two chips, only joins two names of one signal
    links = _bridge_links(parsed_netlist.instances, adc_bridges, dac_bridges, set(inner_constants))
    digital_gates.extend(links)

    if not digital_gates and not macro_instances and not custom_blocks and not not_converted:
        raise RuntimeError(
            "No digital gates or subcircuit macros found in netlist. "
            "This appears to be an analog-only or mixed-signal circuit."
        )

    custom_outputs = {
        net for inst, block in custom_blocks
        for group, (mode, _, _) in zip(inst.port_groups, block.ports) if mode == "output"
        for net in group
    }

    # A pull-up or pull-down is a weak driver. Alone on its net it gives a constant, and on a
    # tri-state net the value while no buffer is enabled. A gate or an input pin overrides it.
    pulled_nets = {}
    pulled_tristates = {}  # net → its d_tristate drivers as (data, enable)
    if ties:
        strong = set()
        for inst, model in digital_gates:
            prim = xp.get_primitive(model.model_type)
            resolve = _resolve_combinational_ports if xp.is_combinational(model.model_type) \
                else _resolve_sequential_ports
            gate_in, gate_out = resolve(inst, prim)
            if model.model_type == "d_tristate" and len(gate_in) == 2 and gate_out:
                pulled_tristates.setdefault(gate_out[0], []).append(tuple(gate_in))
            else:
                strong.update(gate_out)
        for bridge in adc_bridges:
            strong.update(net for group in bridge.port_groups[1:2] for net in group)
        unknown = set(custom_outputs)  # may be high impedance
        # Without a testbench the pins of the subcircuit become module ports. The pins of a
        # block that stays a black box may be outputs.
        pins = set()
        for si in parsed_netlist.subckt_instances:
            subckt = parsed_netlist.subcircuits.get(si.subckt_name)
            if not _is_flattenable_subcircuit(subckt, parsed_netlist.subcircuits, models):
                unknown.update(si.nets)
            elif not has_bridges:
                pins.update(si.nets)
        pulls = {}
        for inst, constant in ties:
            net = inst.port_groups[0][0]
            if net in strong:
                continue
            if net in unknown or pulls.setdefault(net, constant) != constant:
                not_converted.append(f"'{inst.name}' (pull-up/pull-down on net '{net}' with an unknown driver)")
        pulled_tristates = {net: drivers for net, drivers in pulled_tristates.items() if net in pulls}
        pulled_nets = {net: value for net, value in pulls.items() if net not in pulled_tristates and net not in pins}
    else:
        pulls = {}
    if not_converted:
        more = f" and {len(not_converted) - 5} more" if len(not_converted) > 5 else ""
        raise IncompleteNetlistError(
            f"These blocks have no digital logic equivalent: {', '.join(not_converted[:5])}{more}. "
            "Use eSim's digital gates and flip-flops. For your own Verilog block, put its .v file next "
            "to the netlist."
        )

    # ── Step 1: Detect constant tie-off nets ─────────────────────────
    # Voltage sources with DC 0V or 5V feeding through adc_bridges
    # are tie-offs (SET/RESET tied low/high), not real input ports.
    #
    # IMPORTANT: Only auto-generated eSim internal nets (matching the
    # pattern ``net-_u*-pad*_``) are considered tie-offs.  Human-readable
    # net names like ``j``, ``k``, ``in1`` are real user-defined inputs
    # even if they happen to be driven by DC sources in the testbench.
    #
    # Build: analog_net → constant value ("1'b0" or "1'b1")
    _INTERNAL_NET_RE = re.compile(r'^net-_u\d+-pad\d+_$', re.IGNORECASE)

    constant_analog_nets = {"0": "1'b0", "gnd": "1'b0", "GND": "1'b0", **inner_constants}
    for vs in parsed_netlist.voltage_sources:
        if vs.is_pulse:
            continue  # pulse sources are clocks, not tie-offs
        if vs.dc_value is not None and _INTERNAL_NET_RE.match(vs.net_plus):
            if vs.dc_value == 0.0:
                constant_analog_nets[vs.net_plus] = "1'b0"
            else:
                constant_analog_nets[vs.net_plus] = "1'b1"

    # Trace constant analog nets through adc_bridges to find the
    # corresponding digital-side constant nets.
    constant_digital_nets = dict(pulled_nets)  # digital_net → "1'b0" / "1'b1"
    constant_digital_nets.update({net: inner_constants[net] for net in supplies if net in inner_constants})
    for bridge in adc_bridges:
        groups = bridge.port_groups
        if len(groups) >= 2:
            analog_nets = groups[0]
            digital_nets = groups[1]
            for analog, digital in zip(analog_nets, digital_nets):
                if analog.lower() == "gnd":
                    constant_digital_nets[digital] = "1'b0"
                elif analog in constant_analog_nets:
                    constant_digital_nets[digital] = \
                        constant_analog_nets[analog]

    # ── Step 2: Identify module ports ───────────────────────────────
    # For full simulation netlists with an analog testbench, identify module
    # I/O ports via the top-level ADC and DAC bridges found directly in
    # parsed_netlist.instances.
    top_level_bridges = [
        inst for inst in parsed_netlist.instances
        if models.get(inst.model_name) and xp.is_bridge(models[inst.model_name].model_type)
    ]

    input_ports = []   # PortInfo list
    output_ports = []  # PortInfo list
    input_digital_nets = set()
    output_digital_nets = set()
    used_names = set()
    input_aliases = {}

    if top_level_bridges:
        seen_inputs = {}
        seen_outputs = set()
        link_inputs = [inst.port_groups[0][0] for inst, _ in links]
        link_outputs = {inst.port_groups[1][0] for inst, _ in links}

        # DAC bridges first to identify true output ports
        for bridge in top_level_bridges:
            if models[bridge.model_name].model_type == "dac_bridge":
                groups = bridge.port_groups
                if len(groups) >= 2:
                    digital_nets = groups[0]
                    analog_nets = groups[1]
                    for digital, analog in zip(digital_nets, analog_nets):
                        if analog.lower() == "gnd":
                            continue
                        if analog in seen_outputs:
                            continue
                        seen_outputs.add(analog)
                        legal = _unique_name(legalize_name(analog), used_names)
                        output_ports.append(PortInfo(
                            name=legal,
                            direction="output",
                            spice_analog_net=analog,
                            spice_digital_net=digital,
                        ))
                        output_digital_nets.add(digital)

        # ADC bridges for input ports
        for bridge in top_level_bridges:
            if models[bridge.model_name].model_type == "adc_bridge":
                groups = bridge.port_groups
                if len(groups) >= 2:
                    analog_nets = groups[0]
                    digital_nets = groups[1]
                    for analog, digital in zip(analog_nets, digital_nets):
                        if analog.lower() == "gnd":
                            continue
                        if analog in constant_analog_nets or digital in link_outputs:
                            continue
                        if analog in seen_outputs:
                            continue
                        input_digital_nets.add(digital)
                        if analog in seen_inputs:
                            input_aliases[digital] = seen_inputs[analog]
                            continue
                        legal = _unique_name(legalize_name(analog), used_names)
                        seen_inputs[analog] = legal
                        input_ports.append(PortInfo(
                            name=legal,
                            direction="input",
                            spice_analog_net=analog,
                            spice_digital_net=digital,
                        ))

        # Chips with their own bridges connect to the analog nets of the schematic directly
        used, driven = _gate_nets(digital_gates)
        outer = [net for si in parsed_netlist.subckt_instances for net in si.nets if not net.startswith("__nc_")]
        for net in dict.fromkeys(outer):
            if net in constant_analog_nets or net in seen_inputs or net in seen_outputs:
                continue
            if net in link_inputs and net not in driven:
                legal = _unique_name(legalize_name(net), used_names)
                seen_inputs[net] = legal
                input_ports.append(PortInfo(legal, "input", net, net))
                input_digital_nets.add(net)
            elif net in link_outputs and net not in used:
                legal = _unique_name(legalize_name(net), used_names)
                seen_outputs.add(net)
                output_ports.append(PortInfo(legal, "output", net, net))
                output_digital_nets.add(net)

    else:
        # ── Step 2b: Port identification for standalone subcircuits ──
        # When no top-level analog testbench simulation bridges exist, extract ports
        # directly from the subcircuit's formal port interface.
        all_gate_inputs = set()
        all_gate_outputs = set()
        for inst, model in digital_gates:
            mtype = model.model_type
            prim = xp.get_primitive(mtype)
            if prim is None:
                continue
            if xp.is_combinational(mtype):
                gin, gout = _resolve_combinational_ports(inst, prim)
            else:
                gin, gout = _resolve_sequential_ports(inst, prim)
            all_gate_inputs.update(gin)
            all_gate_outputs.update(gout)

        # Also collect outputs driven by any inlined DAC bridges inside the subcircuit
        dac_bridge_outputs = set()
        for bridge in dac_bridges:
            if len(bridge.port_groups) >= 2:
                dac_bridge_outputs.update(bridge.port_groups[1])

        macro_out_nets = set()
        for mi in macro_instances:
            if mi.port_map:
                for formal, actual in mi.port_map.items():
                    if actual == legalize_name(actual) and any(
                        term in formal.lower() for term in ("out", "dout", "q", "data_out", "rdata", "valid")
                    ):
                        macro_out_nets.add(actual)
            elif mi.nets:
                for n in mi.nets:
                    if n == legalize_name(n) and any(term in n.lower() for term in ("out", "dout", "data_out", "rdata")):
                        macro_out_nets.add(n)

        for inst, _ in custom_blocks:
            all_gate_inputs.update(net for group in inst.port_groups for net in group)
        all_gate_inputs -= custom_outputs
        all_gate_outputs |= custom_outputs

        all_outputs = all_gate_outputs | dac_bridge_outputs | macro_out_nets

        # Candidate external nets: from top-level subckt instances, or all gate nets
        candidate_nets = []
        seen_cand = set()
        for si in parsed_netlist.subckt_instances:
            for net in si.nets:
                if net not in seen_cand and net.lower() not in ("gnd", "0", "vcc") and not net.startswith("__nc_"):
                    candidate_nets.append(net)
                    seen_cand.add(net)

        if not candidate_nets:
            for net in sorted(all_gate_inputs):
                if net not in all_outputs and net.lower() not in ("gnd", "0", "vcc") and not net.startswith("__nc_"):
                    if net not in seen_cand:
                        candidate_nets.append(net)
                        seen_cand.add(net)
            for net in sorted(all_outputs):
                if net not in all_gate_inputs and net.lower() not in ("gnd", "0", "vcc") and not net.startswith("__nc_"):
                    if net not in seen_cand:
                        candidate_nets.append(net)
                        seen_cand.add(net)

        for net in candidate_nets:
            legal_name = _unique_name(legalize_name(net), used_names)
            if net in all_outputs:
                output_ports.append(PortInfo(
                    name=legal_name,
                    direction="output",
                    spice_analog_net=net,
                    spice_digital_net=net,
                ))
                output_digital_nets.add(net)
            else:
                input_ports.append(PortInfo(
                    name=legal_name,
                    direction="input",
                    spice_analog_net=net,
                    spice_digital_net=net,
                ))
                input_digital_nets.add(net)

    # Build net-name mapping: digital_net → port_name
    # For nets that cross a bridge, use the analog-side name (human-readable)
    net_to_port = dict(input_aliases)
    for p in input_ports + output_ports:
        net_to_port[p.spice_digital_net] = p.name
    analog_ports = {p.spice_analog_net: p.name for p in input_ports + output_ports}
    for net, name in analog_ports.items():
        net_to_port.setdefault(net, name)

    # Consolidate scalar vector bits into multi-bit vector buses ([31:0], [63:0], etc.)
    input_bits = input_ports
    input_ports = _group_ports_into_buses(input_ports, used_names)
    output_ports = _group_ports_into_buses(output_ports, used_names)

    # ── Step 3: Build gate instances ──────────────────────────────

    all_nets = set()
    pulled_done = set()
    gate_instances = []
    has_sequential = False

    constant_digital_nets.update(_open_inputs(
        digital_gates, custom_blocks, custom_outputs, adc_bridges, macro_instances,
        input_digital_nets | set(analog_ports) | set(constant_digital_nets),
    ))

    # Map net names: if a net crosses a bridge, use the port name;
    # if it's a constant tie-off, use the constant literal.
    net_names = dict(net_to_port)

    def _name_net(net):
        if net not in net_names:
            net_names[net] = _unique_name(legalize_name(net), used_names)
        return net_names[net]

    def _map_net(net):
        if net in constant_digital_nets:
            return constant_digital_nets[net]
        return _name_net(net)

    for mi in macro_instances:
        all_nets.update(mi.nets)
        mi.nets = [_name_net(net) for net in mi.nets]
        if mi.port_map:
            mi.port_map = {formal: _name_net(net) for formal, net in mi.port_map.items()}

    for net, drivers in pulled_tristates.items():
        all_nets.update([net, *(n for driver in drivers for n in driver)])

    for inst, model in digital_gates:
        mtype = model.model_type
        prim = xp.get_primitive(mtype)
        if prim is None:
            continue

        gate_type = prim["verilog"]
        pin_map = None

        # Resolve inputs and outputs from port_groups
        if xp.is_combinational(mtype):
            gate_inputs, gate_outputs = _resolve_combinational_ports(
                inst, prim
            )
        else:
            has_sequential = True
            gate_inputs, gate_outputs = _resolve_sequential_ports(
                inst, prim
            )
            # Build pin_map for the emitter (pin_name → net)
            pin_map = _build_sequential_pin_map(inst, prim)

        if mtype == "d_tristate" and gate_outputs and gate_outputs[0] in pulled_tristates:
            net = gate_outputs[0]
            drivers = pulled_tristates[net]
            if drivers[0] == tuple(gate_inputs) and net not in pulled_done:
                pulled_done.add(net)
                gate_instances.append(GateInstance(
                    inst_name=inst.model_name, gate_type="pulled", model_type=mtype,
                    inputs=[_map_net(n) for driver in drivers for n in driver] + [pulls[net]],
                    outputs=[_map_net(net)],
                ))
            continue

        mapped_inputs = []
        for net in gate_inputs:
            mapped_inputs.append(_map_net(net))
            all_nets.add(net)

        mapped_outputs = []
        for net in gate_outputs:
            mapped_outputs.append(_map_net(net))
            all_nets.add(net)

        # Remap pin_map values too
        if pin_map:
            pin_map = {k: _map_net(v) for k, v in pin_map.items()}
            set_, reset = pin_map.get("set", "1'b0"), pin_map.get("reset", "1'b0")
            if "1'b1" in (set_, reset):
                # Held in set or reset all the time, so the output never follows the clock
                held = "1'b1" if set_ == "1'b1" else set_
                for pin, gate in (("q", "buf"), ("qbar", "not")):
                    if pin_map.get(pin) and pin_map[pin] not in ("1'b0", "1'b1"):
                        gate_instances.append(GateInstance(
                            inst_name=f"{inst.model_name}_{pin}_held", gate_type=gate,
                            model_type="d_buffer" if gate == "buf" else "d_inverter",
                            inputs=[held], outputs=[pin_map[pin]],
                        ))
                continue

        gate_instances.append(GateInstance(
            inst_name=inst.model_name,
            gate_type=gate_type,
            model_type=mtype,
            inputs=mapped_inputs,
            outputs=mapped_outputs,
            pin_map=pin_map,
        ))

    for inst, block in custom_blocks:
        connections = []
        for group, (_, port, _) in zip(inst.port_groups, block.ports):
            all_nets.update(group)
            connections.append((port, [_map_net(net) for net in group]))
        clock = dict(connections).get(block.clock)
        has_sequential = has_sequential or bool(clock)
        gate_instances.append(GateInstance(
            inst_name=inst.model_name, gate_type="custom", model_type=block.module.lower(),
            inputs=[n for (_, nets), (mode, _, _) in zip(connections, block.ports) if mode == "input" for n in nets],
            outputs=[n for (_, nets), (mode, _, _) in zip(connections, block.ports) if mode == "output" for n in nets],
            pin_map={"clk": clock[0]} if clock else None, block=block, connections=connections,
        ))

    gate_instances = _drop_repeated_gates(gate_instances)

    # An output that shows a constant still needs a driver
    for net, constant in constant_digital_nets.items():
        if net in output_digital_nets:
            gate_instances.append(GateInstance(
                inst_name=f"tie_{net_to_port[net]}", gate_type="buf", model_type="d_buffer",
                inputs=[constant], outputs=[net_to_port[net]],
            ))

    # ── Step 4: Classify internal wires ───────────────────────────

    port_names = set()
    for p in input_ports + output_ports:
        port_names.add(p.name)

    # Constant literals are not wires
    constant_literals = set(constant_digital_nets.values())

    internal_wires = set()
    macro_nets = {net for mi in macro_instances for net in mi.nets}
    internal_wires.update(macro_nets - port_names)
    for net in sorted(all_nets):
        legalized = _map_net(net)
        if legalized not in port_names and legalized not in constant_literals:
            internal_wires.add(legalized)

    # Ensure constituent scalar nets of vector buses are declared as internal wires
    for p in input_ports + output_ports:
        if getattr(p, "is_bus", False):
            for s_net in p.bit_map.values():
                if s_net not in port_names and s_net not in constant_literals:
                    internal_wires.add(s_net)

    # ── Step 5: Trace the sequential clock pins back to input ports ──
    clock_ports = {p.name: p.name for p in input_bits}
    for port in input_ports:
        for idx, bit in port.bit_map.items():
            clock_ports[bit] = f"{port.name}[{idx}]"

    port_by_analog = {p.spice_analog_net: clock_ports[p.name] for p in input_bits}
    pulse_sources = [
        (port_by_analog[source.net_plus], source) for source in parsed_netlist.voltage_sources
        if source.is_pulse and source.net_plus in port_by_analog
    ]
    pulsed_ports = {port for port, _ in pulse_sources}
    comb_inputs = {
        g.outputs[0]: list(dict.fromkeys(g.inputs)) for g in gate_instances
        if g.model_type in xp.COMBINATIONAL_GATES and len(g.outputs) == 1
    }

    def _clk_score(name):
        name = name.lower()
        if "clk" in name or "clock" in name:
            return 0
        if name in ("in", "cp", "pin_1", "pin1"):
            return 1
        return 2

    def _resolve_to_root(net):
        visited = set()
        while net not in clock_ports and net not in visited and len(comb_inputs.get(net, [])) == 1:
            visited.add(net)
            net = comb_inputs[net][0]
        return net

    def _clock_roots(net):
        pending, visited, roots = [net], set(), []
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if current in clock_ports:
                roots.append(clock_ports[current])
            else:
                pending.extend(reversed(comb_inputs.get(current, [])))
        if len(roots) <= 1:
            return roots
        # A multi-input gate can have select or enable inputs alongside the clock.
        return [port for port in roots if port in pulsed_ports or _clk_score(port) == 0]

    roots_by_pin, direct_clocks = {}, []
    for gate in gate_instances:
        pins = gate.pin_map or {}
        net = pins.get("clk") or pins.get("enable")
        if net and net not in roots_by_pin:
            roots_by_pin[net] = _clock_roots(net)
        if pins.get("clk"):
            direct = clock_ports.get(_resolve_to_root(net))
            if direct:
                direct_clocks.append(direct)
    candidates = list(dict.fromkeys(port for roots in roots_by_pin.values() for port in roots))

    clock_net, clock_periods = None, {}
    for port, source in pulse_sources:
        if port in candidates:
            clock_net = port
            if len(source.pulse_params) >= 7:
                period = parse_time(source.pulse_params[6])
                if period is not None and period > 0 and math.isfinite(period * 1e9):
                    clock_periods[port] = period

    if not clock_net and candidates:
        clock_net = min(direct_clocks or candidates, key=_clk_score)

    # ── Step 6: Multi-clock & Ripple Counter (Generated Clock) Detection ──
    generated_clocks = []
    if has_sequential:
        seq_gates = [g for g in gate_instances if g.model_type in xp.SEQUENTIAL_ELEMENTS and g.pin_map]

        # Map each sequential output net to (gate, pin_name)
        gate_output_map = {}
        for g in seq_gates:
            for pin in ("q", "qbar"):
                out_net = g.pin_map.get(pin)
                if out_net and out_net not in ("1'b0", "1'b1") and not out_net.startswith("__nc_"):
                    gate_output_map[out_net] = (g, pin)

        # Propagate sequential output mapping through single-input comb gates
        changed = True
        while changed:
            changed = False
            for g in gate_instances:
                if g.model_type in xp.COMBINATIONAL_GATES and len(g.inputs) == 1 and len(g.outputs) == 1:
                    inp, outp = g.inputs[0], g.outputs[0]
                    if inp in gate_output_map and outp not in gate_output_map:
                        gate_output_map[outp] = gate_output_map[inp]
                        changed = True

        # Track clock division factors and master ports per clock domain
        clock_divides = {}  # net -> int (divide factor relative to master)
        clock_master = {}   # net -> master_port_name

        # Seed root clock(s)
        effective_master = clock_net or (input_ports[0].name if input_ports else "clk")
        if clock_net:
            clock_divides[clock_net] = 1
            clock_master[clock_net] = clock_net

        for g in seq_gates:
            raw_clk = g.pin_map.get("clk")
            if raw_clk:
                root_p = _resolve_to_root(raw_clk)
                roots = roots_by_pin.get(raw_clk, [])
                if roots:
                    master = clock_net if clock_net in roots else roots[0]
                    clock_divides[root_p] = 1
                    clock_master[root_p] = master
                    clock_divides[raw_clk] = 1
                    clock_master[raw_clk] = master
                elif raw_clk not in gate_output_map and root_p not in gate_output_map:
                    # Clock is not driven by any sequential element: it is a primary root clock
                    clock_divides[raw_clk] = 1
                    clock_master[raw_clk] = effective_master
                    clock_divides[root_p] = 1
                    clock_master[root_p] = effective_master

        # Iteratively propagate divide factors through sequential stages
        changed = True
        while changed:
            changed = False
            for g in seq_gates:
                clk_net_val = g.pin_map.get("clk")
                if not clk_net_val:
                    continue
                resolved_clk = _resolve_to_root(clk_net_val)
                div = clock_divides.get(clk_net_val) or clock_divides.get(resolved_clk)
                mport = clock_master.get(clk_net_val) or clock_master.get(resolved_clk) or effective_master
                if div is not None:
                    new_div = div * 2
                    for pin in ("q", "qbar"):
                        out_net = g.pin_map.get(pin)
                        if out_net and out_net not in ("1'b0", "1'b1") and not out_net.startswith("__nc_"):
                            # Set each net once: a flip-flop loop would double the factor forever.
                            if out_net not in clock_divides:
                                clock_divides[out_net] = new_div
                                clock_master[out_net] = mport
                                changed = True
                                # Also propagate to outputs of buffers/inverters driving from out_net
                                for g_c in gate_instances:
                                    if g_c.model_type in xp.COMBINATIONAL_GATES and len(g_c.inputs) == 1 and len(g_c.outputs) == 1:
                                        if g_c.inputs[0] == out_net:
                                            clock_divides[g_c.outputs[0]] = new_div
                                            clock_master[g_c.outputs[0]] = mport

        # Extract GeneratedClockInfo for all unique generated clock nets
        seen_clock_nets = set()
        for g in seq_gates:
            clk_net_val = g.pin_map.get("clk")
            if not clk_net_val or clk_net_val in seen_clock_nets:
                continue
            resolved_clk = _resolve_to_root(clk_net_val)
            driver_info = gate_output_map.get(clk_net_val) or gate_output_map.get(resolved_clk)
            if driver_info:
                drv_gate, drv_pin = driver_info
                div = clock_divides.get(clk_net_val) or clock_divides.get(resolved_clk, 2)
                mport = clock_master.get(clk_net_val) or clock_master.get(resolved_clk) or effective_master
                gen_name = f"gen_clk_{legalize_name(clk_net_val)}"
                seen_clock_nets.add(clk_net_val)
                generated_clocks.append(GeneratedClockInfo(
                    name=gen_name,
                    target_net=clk_net_val,
                    source_clock=mport,
                    master_port=mport,
                    divide_by=div,
                    driver_gate=drv_gate.inst_name,
                    driver_pin=drv_pin,
                    driver_register=drv_gate.pin_map.get("q"),
                ))

    legalized_mod_name = legalize_name(module_name)
    return DigitalCircuit(
        module_name=legalized_mod_name,
        ports=input_ports + output_ports,
        wires=sorted(internal_wires),
        gates=gate_instances,
        constant_nets=constant_digital_nets,
        clock_net=clock_net,
        clock_period=clock_periods.get(clock_net),
        needs_escape=needs_escape,
        generated_clocks=generated_clocks,
        other_clocks=[port for port in candidates if port != clock_net],
        clock_periods=clock_periods,
        macro_instances=macro_instances,
    )


# ── Port Resolution Helpers ───────────────────────────────────────

def _resolve_combinational_ports(inst, prim):
    """Resolve inputs/outputs for a combinational gate.

    Combinational gates in eSim netlists use bracket notation:
        a1 [in1 in2] out model    → 2 groups: [[in1,in2], [out]]
        a5 in out model           → 2 groups: [[in], [out]]  (inverter)
    """
    groups = inst.port_groups
    pins = prim["pins"]

    if "in..." in pins:
        # Variable-input gate: first group(s) = inputs, last = output
        if len(groups) >= 2:
            # Groups may be: [[in1,in2], [out]] or [[in1,in2], [out1]]
            inputs = []
            for g in groups[:-1]:
                inputs.extend(g)
            outputs = groups[-1]
        elif len(groups) == 1:
            # All in one group — last element is output
            inputs = groups[0][:-1]
            outputs = [groups[0][-1]]
        else:
            inputs = []
            outputs = []
    elif "enable" in pins:
        # Fixed 3-pin gate: in, enable, out (e.g. d_tristate)
        flat = []
        for g in groups:
            flat.extend(g)
        if len(flat) >= 3:
            inputs = [flat[0], flat[1]]
            outputs = [flat[2]]
        else:
            inputs = flat[:-1]
            outputs = [flat[-1]] if flat else []
    else:
        # Fixed pins: "in", "out" (inverter/buffer)
        flat = []
        for g in groups:
            flat.extend(g)
        if len(flat) >= 2:
            inputs = [flat[0]]
            outputs = [flat[1]]
        else:
            inputs = flat
            outputs = []

    return inputs, outputs


def _resolve_sequential_ports(inst, prim):
    """Resolve inputs/outputs for a sequential element.

    Sequential elements use positional (non-bracketed) ports:
        a3 j k clk set reset q qbar model

    Pin mapping is determined by the primitive's pin list.
    """
    pins = prim["pins"]
    flat = []
    for g in inst.port_groups:
        flat.extend(g)

    # Map by position
    pin_map = {}
    for i, pin_name in enumerate(pins):
        if i < len(flat):
            pin_map[pin_name] = flat[i]

    # Split into inputs and outputs based on pin semantics
    output_pins = {"q", "qbar"}
    inputs = []
    outputs = []

    for pin_name in pins:
        net = pin_map.get(pin_name)
        if net is None:
            continue
        if pin_name in output_pins:
            outputs.append(net)
        else:
            inputs.append(net)

    return inputs, outputs


def _build_sequential_pin_map(inst, prim):
    """Build a pin_name → raw_net mapping for a sequential element.

    This is used by the emitter to know which net corresponds to
    ``clk``, ``set``, ``reset``, ``j``, ``k``, ``q``, ``qbar``, etc.
    Net names returned here are the raw SPICE names (before legalization);
    the caller is responsible for mapping/legalizing them.
    """
    pins = prim["pins"]
    flat = []
    for g in inst.port_groups:
        flat.extend(g)

    pin_map = {}
    for i, pin_name in enumerate(pins):
        if i < len(flat):
            pin_map[pin_name] = flat[i]

    return pin_map
