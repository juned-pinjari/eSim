"""Verilog behind the user's own digital blocks (made with NgVeri).

In a netlist such a block is an a-line whose model type is the name of the Verilog module. When
the .v file lies next to the netlist or the subcircuit, the module is copied into the result.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    from maker.hdl import ports as hdl_ports
except ImportError:
    try:
        from ..hdl import ports as hdl_ports
    except ImportError:
        try:
            from hdl import ports as hdl_ports
        except ImportError:
            hdl_ports = None


CONVERTED_HEADER = "// eSim Netlist-to-RTL SHA256: "


@dataclass
class VerilogBlock:
    """The Verilog of a custom block, with the modules it uses from other files."""
    module: str
    code: str
    modules: list   # every module in the code
    ports: list     # (direction, name, width), inputs first, as eSim numbers the pins
    clock: str = None


def _width(text):
    if not text:
        return 1
    bounds = re.fullmatch(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", text.strip())
    return abs(int(bounds.group(1)) - int(bounds.group(2))) + 1 if bounds else None


def _find_clock(code, inputs):
    """The input in an edge list that the block does not read as a value (that is a reset)."""
    for match in re.finditer(r"always(?:_ff)?\s*@\s*\(([^)]*)\)", code):
        edges = [n for n in re.findall(r"(?:pos|neg)edge\s+(\w+)", match.group(1)) if n in inputs]
        rest = re.split(r"\balways", code[match.end():])[0]
        clocks = [n for n in edges if not re.search(rf"\b{re.escape(n)}\b", rest)]
        if clocks or edges:
            return (clocks or edges)[0]
    return None


def _add_used_modules(code, modules, files):
    """Append the files that define the modules used in the code, and the ones used there."""
    modules = list(modules)
    others = []
    for path, text in files:
        clean = hdl_ports.strip_comments(text)
        others.append((path.stem.lower(), clean, hdl_ports.find_modules(clean)))
    while True:
        candidates = {name for _, _, names in others for name in names} - set(modules)
        used = hdl_ports._instantiated_names(hdl_ports._strip_param_overrides(code), candidates)
        if not used:
            return code, modules
        name = min(used)
        found = [entry for entry in others if name in entry[2]]
        # A file that repeats a module that is already here would define it twice
        found.sort(key=lambda entry: (bool(set(entry[2]) & set(modules)), entry[0] != name.lower()))
        code += "\n" + found[0][1]
        modules += [m for m in found[0][2] if m not in modules]


def find_block(model_type, folders):
    """Return the VerilogBlock for an XSPICE model type, or None."""
    if hdl_ports is None:
        return None
    for folder in dict.fromkeys(f for f in folders if f and os.path.isdir(f)):
        files = [p for p in sorted(Path(folder).iterdir()) if p.suffix.lower() in (".v", ".sv") and p.is_file()]
        files.sort(key=lambda p: p.stem.lower() != model_type.lower())
        sources = [(path, path.read_text(encoding="utf-8", errors="replace")) for path in files]
        # An earlier result of the converter can have the name of the block
        sources = [(path, code) for path, code in sources if not code.startswith(CONVERTED_HEADER)]
        for path, code in sources:
            clean = hdl_ports.strip_comments(code)
            modules = hdl_ports.find_modules(clean)
            # ngspice model names are lower case
            name = next((m for m in modules if m.lower() == model_type.lower()), None)
            if name is None:
                continue
            plain = re.sub(r"\(\*(?!\s*\)).*?\*\)", " ", clean, flags=re.DOTALL)  # without (* attributes *)
            ports = [(mode, port, _width(width)) for mode, port, width in hdl_ports._ports_regex(plain, name)]
            if not ports or any(mode == "inout" or width is None for mode, _, width in ports):
                return None
            ports.sort(key=lambda port: port[0] != "input")
            region = " ".join(hdl_ports._module_region(clean, name))
            clock = _find_clock(region, {port for mode, port, _ in ports if mode == "input"})
            code, modules = _add_used_modules(clean, modules, sources)
            return VerilogBlock(name, code.strip(), modules, ports, clock)
    return None


def renamed_code(block, prefix):
    """The Verilog with every module renamed, so that it cannot clash with the original file,
    which the flow may also read from the project folder."""
    code = re.sub(r"^\s*`timescale.*$", "", block.code, flags=re.MULTILINE)
    for name in block.modules:
        # Only definitions and instances: a signal can have the same name
        word = rf"{re.escape(name)}(?![\w$])"
        code = re.sub(rf"(\bmodule\s+|\bendmodule\s*:\s*){word}", rf"\g<1>{prefix}{name}", code)
        code = re.sub(rf"(?<![\w.$]){word}(?=\s*#\s*\(|\s+\w+\s*(?:\[[^\]]*\]\s*)?\()", prefix + name, code)
    return code.replace("endmodule", "endmodule\n").strip()
