# =====================================================================
#          FILE: netlist2rtl.py
#
#   DESCRIPTION: This file is used to convert netlist to verilog
#
# Developed by: FOSSEE, IIT Bombay - eSim-OpenROAD Flow
# eSim-OpenROAD Flow Automation
#  ORGANIZATION: eSim Team at FOSSEE, IIT Bombay
#       CREATED: Monday 2 March 2026
#      REVISION: 2026-09-30 — Rewritten to use parser-based conversion
# FOSSEE EDA Team
# =====================================================================

import os
import sys
import logging
import hashlib
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def _can_replace(path, checksum_prefix, body):
    """True if we wrote this file and nobody has changed it since."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        first, _, rest = path.read_bytes().partition(b"\n")
    except OSError:
        return False
    if first + b"\n" + rest == body:
        return True  # written before there were checksums
    return first == checksum_prefix + hashlib.sha256(rest).hexdigest().encode()


class NetlistToRTL:

    def __init__(self, cir_file, log_callback=None, period_ns=None):
        self.cir_file = cir_file
        self.notes = []  # what the user should know
        self.period_ns = period_ns  # clock period to use instead of the one in the netlist
        self.log_callback = log_callback

        # Handle both .cir and .cir.out inputs.
        # The frontend passes .cir but the actual netlist file is .cir.out.
        self.cir_out_file = self._resolve_cir_out(cir_file)

        basename = os.path.basename(cir_file)
        # Strip .cir.out first, then .cir (for frontend compatibility)
        if basename.endswith(".cir.out"):
            project_name = basename[:-len(".cir.out")]
        elif basename.endswith(".cir"):
            project_name = basename[:-len(".cir")]
        else:
            project_name = basename

        # project_name is used for the output filename (must match eSim GUI)
        self.project_name = project_name

        # module_name is the Verilog identifier (legalized).
        # OpenROAD's formal verification backend (KeplerFormal/naja)
        # fails to parse Verilog escaped identifiers that start with a digit.
        # To maintain compatibility, we prefix numeric module names with 'n_'.
        self.module_name = project_name
        if self.module_name and self.module_name[0].isdigit():
            self.module_name = "n_" + self.module_name
        self.needs_escape = False
        self.circuit = None

    def _log(self, message: str, level: str = "INFO"):
        lvl = getattr(logging, level.upper(), logging.INFO)
        logger.log(lvl, message)
        if self.log_callback:
            try:
                self.log_callback(message)
            except Exception:
                pass

    @staticmethod
    def _resolve_cir_out(cir_file):
        """Find the actual netlist file.

        The frontend may pass ``foo.cir`` but the simulation output
        is ``foo.cir.out``.  Try both paths.
        """
        cir_file = str(cir_file)
        if os.path.exists(cir_file):
            # If it ends with .cir, check if .cir.out exists
            if cir_file.endswith(".cir"):
                cir_out = cir_file + ".out"
                if os.path.exists(cir_out):
                    return cir_out
            return cir_file

        # File doesn't exist — try adding .out
        if cir_file.endswith(".cir"):
            cir_out = cir_file + ".out"
            if os.path.exists(cir_out):
                return cir_out

        return cir_file  # let it fail later with a clear message

    def _write_output(self, suffix, content, comment):
        folder = Path(self.cir_out_file).parent
        prefix = f"{comment} eSim Netlist-to-RTL SHA256: ".encode()
        body = content.encode("utf-8")
        data = prefix + hashlib.sha256(body).hexdigest().encode() + b"\n" + body
        number = 0
        protected = []
        while True:
            alternate = "" if not number else "_netlist" + (str(number) if number > 1 else "")
            path = folder / (self.project_name + alternate + suffix)
            try:
                with path.open("xb") as f:
                    f.write(data)
                break
            except FileExistsError:
                if _can_replace(path, prefix, body):
                    # Replace the file itself so aliases such as hard links stay untouched.
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                        temporary = Path(f.name)
                        try:
                            f.write(data)
                            f.close()
                            temporary.chmod(path.stat().st_mode & 0o777)
                            temporary.replace(path)
                        finally:
                            temporary.unlink(missing_ok=True)
                    break
                protected.append(str(path))
            number += 1

        if protected:
            note = f"Kept your own {', '.join(protected)}. The converted file is {path}"
            self.notes.append(note)
            self._log(note, "WARN")
        return str(path)

    def convert(self):
        """Convert the XSPICE netlist to synthesizable Verilog.

        Returns the path to the generated ``.v`` file.
        """
        try:
            from .spice_parser import parse_file
            from .circuit_graph import extract_circuit
            from .verilog_emitter import emit_verilog
            from .sdc_emitter import emit_sdc
            from .tb_generator import emit_testbench
        except ImportError:
            # Fallback when executed directly as a script by the eSim GUI
            from spice_parser import parse_file
            from circuit_graph import extract_circuit
            from verilog_emitter import emit_verilog
            from sdc_emitter import emit_sdc
            from tb_generator import emit_testbench

        if not os.path.exists(self.cir_out_file):
            raise FileNotFoundError(
                f"\nNetlist file not found:\n{self.cir_out_file}\n"
            )

        self._log(f"Parsing: {self.cir_out_file}")

        parsed = parse_file(self.cir_out_file)

        self._log(f"  Models found   : {len(parsed.models)}")
        self._log(f"  Instances (a)  : {len(parsed.instances)}")
        self._log(f"  Subckt inst (x): {len(parsed.subckt_instances)}")
        self._log(f"  V-sources      : {len(parsed.voltage_sources)}")
        self._log(f"  Includes       : {parsed.includes}")

        circuit = extract_circuit(
            parsed,
            self.module_name,
            needs_escape=self.needs_escape
        )
        self.circuit = circuit
        self.module_name = circuit.module_name

        self._log(f"Extracted circuit: {circuit.module_name}")
        self._log(f"  Ports  : {len(circuit.ports)}")
        self._log(f"  Wires  : {len(circuit.wires)}")
        self._log(f"  Gates  : {len(circuit.gates)}")

        if circuit.clock_net:
            self._log(f"  Clock  : {circuit.clock_net} (period={circuit.clock_period})")

        if getattr(circuit, "generated_clocks", None):
            self._log(f"  Generated Clocks: {len(circuit.generated_clocks)}")
            for gc in circuit.generated_clocks:
                self._log(f"    - {gc.name}: net={gc.target_net}, /={gc.divide_by} (from {gc.master_port})")

        verilog = emit_verilog(circuit)
        sdc = emit_sdc(circuit, self.period_ns)
        tb = emit_testbench(circuit, parsed)

        output_file = self._write_output(".v", verilog, "//")
        self.sdc_file = self._write_output(".sdc", sdc, "#")
        self.tb_file = self._write_output("_tb.v", tb, "//")
        return output_file


# ----------------------------------------
# MAIN
# ----------------------------------------

def main():

    if len(sys.argv) < 2:
        sys.stderr.write("\nUsage:\npython3 netlist2rtl.py file.cir.out\n\n")
        sys.exit(1)

    cir_file = sys.argv[1]
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logger.info("\n========== NETLIST TO RTL ==========")

    try:
        converter = NetlistToRTL(cir_file)
        output_file = converter.convert()
        logger.info("\n========== COMPLETED ==========")
        logger.info(f"\nGenerated : {output_file}\n")
    except Exception as e:
        logger.error(f"\nERROR: {e}\n")
        sys.exit(1)


if __name__ == "__main__":

    main()
