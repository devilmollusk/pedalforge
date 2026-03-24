"""
dsn_reorder.py — Parse a KiCad Specctra DSN file, classify nets by their
pedal-circuit role, and rewrite the (network ...) section with priority
ordering so freerouting routes signal-path nets before power rails.

Priority groups (lower = routed first):
  0  SIGNAL      — audio signal path (jacks, inter-stage, pot wipers)
  1  VREF        — bias / mid-rail reference voltages
  2  BOOST       — charge-pump / boost converter switching nodes
  3  POWER       — DC rails (GND, VCC, V9, …)
  4  FEEDBACK    — op-amp feedback loops
  5  CLIPPING    — diode clipping networks in signal path
  6  TONE        — passive RC tone / filter networks
  7  OTHER       — everything else
  8  UNCONNECTED — skip (freerouting ignores these anyway)

Usage (standalone):
  python3 dsn_reorder.py input.dsn output.dsn

Usage (from plugin):
  from .dsn_reorder import reorder_dsn, classify_nets
  nets = reorder_dsn("board.dsn", "board_prioritized.dsn")
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Dict, List, Optional, Set, Tuple


# ---------------------------------------------------------------------------
# Priority enum
# ---------------------------------------------------------------------------

class NetPriority(IntEnum):
    SIGNAL      = 0
    VREF        = 1
    BOOST       = 2
    POWER       = 3
    FEEDBACK    = 4
    CLIPPING    = 5
    TONE        = 6
    OTHER       = 7
    UNCONNECTED = 8


PRIORITY_LABELS = {
    NetPriority.SIGNAL:      "Signal Path",
    NetPriority.VREF:        "Bias / VREF",
    NetPriority.BOOST:       "Boost / Charge Pump",
    NetPriority.POWER:       "Power Rails",
    NetPriority.FEEDBACK:    "Feedback",
    NetPriority.CLIPPING:    "Clipping",
    NetPriority.TONE:        "Tone / Filter",
    NetPriority.OTHER:       "Other",
    NetPriority.UNCONNECTED: "Unconnected",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class DsnNet:
    name: str                               # bare net name (no outer quotes)
    pins: List[str]                         # ["C1-1", "J1-1", "R1-2", ...]
    raw_block: str                          # verbatim text including trailing newline
    priority: NetPriority = NetPriority.OTHER
    ref_prefixes: Set[str] = field(default_factory=set)   # {"C", "J", "R", …}
    user_override: bool = False             # True if UI manually set priority


# ---------------------------------------------------------------------------
# Name-based patterns
# ---------------------------------------------------------------------------

# Each entry: (compiled regex, NetPriority)
_NAME_RULES: List[Tuple[re.Pattern, NetPriority]] = [
    # Unconnected — always last
    (re.compile(r"^unconnected-", re.I),                  NetPriority.UNCONNECTED),

    # Power rails — common names used in pedal schematics
    (re.compile(r"^(GND|AGND|DGND|PGND|SGND|Earth)$", re.I),  NetPriority.POWER),
    (re.compile(r"^(\+?9V|\+?V9|\+?5V|\+?V5|\+?3V3|VCC|VDD|V\+|PWR\w*)$", re.I),
                                                           NetPriority.POWER),

    # Boost / charge pump outputs
    (re.compile(r"(VNEG|NEG_RAIL|V-|VBOOST|BOOST|VCHARGE|V18|VN\b|VNEG)", re.I),
                                                           NetPriority.BOOST),

    # Bias / reference
    (re.compile(r"^/?(VREF|BIAS|VBIAS|MID|VMID|HALF|HALF_VCC|MIDVCC|MID_RAIL|MID_VCC)$", re.I),
                                                           NetPriority.VREF),

    # Named signal path
    (re.compile(r"^/?(IN|INPUT|SEND|RETURN|IN_.+|SIGNAL)$", re.I),  NetPriority.SIGNAL),
    (re.compile(r"^/?(OUT|OUTPUT|OUT_.+)$", re.I),                   NetPriority.SIGNAL),
    (re.compile(r"^/?S\d+_SIG", re.I),                              NetPriority.SIGNAL),

    # LFO / modulation
    (re.compile(r"^/?(LFO|MOD_|DEPTH|RATE|SWEEP)", re.I),           NetPriority.OTHER),
]


def _classify_by_name(name: str) -> Optional[NetPriority]:
    """Return a priority from net name alone, or None if no rule matched."""
    for pattern, priority in _NAME_RULES:
        if pattern.search(name):
            return priority
    return None


# ---------------------------------------------------------------------------
# Prefix-based rules
# ---------------------------------------------------------------------------

# Component reference prefix → rough circuit role
_ACTIVE = {"Q", "U", "IC"}     # transistors, op-amps, ICs
_PASSIVE = {"R", "C", "L"}
_DIODE = {"D", "LED"}
_JACK = {"J", "P", "H", "CON"}
_POT = {"RV", "VR", "POT"}
_SWITCH = {"SW", "S", "BTN"}


def _ref_prefix(pin_ref: str) -> str:
    """Extract the alphabetic prefix from a pin reference like 'R10-2' → 'R'."""
    m = re.match(r"([A-Z]+)", pin_ref.upper())
    return m.group(1) if m else ""


def _collect_prefixes(pins: List[str]) -> Set[str]:
    return {_ref_prefix(p) for p in pins} - {""}


def _classify_by_pins(name: str, prefixes: Set[str]) -> NetPriority:
    """Classify a net from its connected component prefixes."""

    has_jack    = bool(prefixes & _JACK)
    has_pot     = bool(prefixes & _POT)
    has_active  = bool(prefixes & _ACTIVE)
    has_diode   = bool(prefixes & _DIODE)
    has_passive = bool(prefixes & _PASSIVE)

    # Jack-connected → always signal
    if has_jack:
        return NetPriority.SIGNAL

    # Pot wiper is signal; we can't distinguish wiper from end pads here,
    # but if the net also has active components it's almost certainly signal
    if has_pot and has_active:
        return NetPriority.SIGNAL

    # Diodes in a context with active components → clipping
    if has_diode and has_active:
        return NetPriority.CLIPPING

    # Diodes only with passives → clipping or rectifier
    if has_diode and has_passive and not has_active:
        return NetPriority.CLIPPING

    # Inter-stage: connects two or more active devices
    active_count = sum(
        1 for p in prefixes if p in _ACTIVE
    )
    if active_count >= 2:
        return NetPriority.SIGNAL

    # Only passives (R, C, L) → tone / filter network
    if has_passive and not has_active and not has_diode and not has_jack:
        return NetPriority.TONE

    return NetPriority.OTHER


def classify_net(net: DsnNet) -> NetPriority:
    """Determine the routing priority for a net."""
    if net.user_override:
        return net.priority

    # Name-based rules first (highest confidence)
    by_name = _classify_by_name(net.name)
    if by_name is not None:
        return by_name

    # Pin-topology rules
    return _classify_by_pins(net.name, net.ref_prefixes)


# ---------------------------------------------------------------------------
# DSN parser
# ---------------------------------------------------------------------------

def _parse_net_name(header_line: str) -> str:
    """Extract the bare net name from a '    (net NAME' line."""
    # Quoted: (net "some name")
    m = re.search(r'\(net\s+"([^"]+)"', header_line)
    if m:
        return m.group(1)
    # Unquoted: (net GND
    m = re.search(r'\(net\s+(\S+)', header_line)
    if m:
        return m.group(1)
    return header_line.strip()


def _parse_pins(block: str) -> List[str]:
    """Extract pin references from a net block."""
    m = re.search(r'\(pins\s+(.+?)\)', block, re.DOTALL)
    if not m:
        return []
    return m.group(1).split()


def parse_dsn(path: str) -> Tuple[str, List[DsnNet], str]:
    """
    Parse a DSN file and extract the network section.

    Returns:
        pre_network  — everything before (and including) '  (network\\n'
        nets         — list of DsnNet objects
        post_network — everything from the closing '  )' of network onward
    """
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()

    # Find the (network section
    net_start = re.search(r'^  \(network\n', text, re.MULTILINE)
    if not net_start:
        raise ValueError(f"No (network section found in {path}")

    # Find the matching closing paren at 2-space indent
    # Walk forward from after '  (network\n' counting depth
    search_from = net_start.end()
    depth = 1
    i = search_from
    while i < len(text) and depth > 0:
        if text[i] == '(':
            depth += 1
        elif text[i] == ')':
            depth -= 1
        i += 1

    # i now points just after the ')' that closes (network
    # Find end of that line
    line_end = text.find('\n', i - 1)
    if line_end == -1:
        line_end = len(text)
    net_end = line_end + 1  # include the newline

    pre_network  = text[:net_start.end()]          # up to and including '  (network\n'
    network_body = text[net_start.end():i - 1]     # content between (network ... )
    post_network = text[net_end:]                  # everything after

    # Parse individual (net ...) blocks from network_body
    nets = _extract_nets(network_body)

    return pre_network, nets, post_network


def _extract_nets(body: str) -> List[DsnNet]:
    """Split the network body into individual DsnNet objects."""
    nets: List[DsnNet] = []
    lines = body.split('\n')

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()

        if stripped.startswith('(net ') or stripped == '(net)':
            # Collect lines until this net's closing ')' at the same indent
            net_indent = len(line) - len(stripped)
            block_lines = [line]
            depth = stripped.count('(') - stripped.count(')')
            i += 1
            while i < len(lines) and depth > 0:
                block_lines.append(lines[i])
                depth += lines[i].count('(') - lines[i].count(')')
                i += 1

            raw = '\n'.join(block_lines) + '\n'
            name = _parse_net_name(block_lines[0])
            pins = _parse_pins(raw)
            prefixes = _collect_prefixes(pins)

            net = DsnNet(name=name, pins=pins, raw_block=raw, ref_prefixes=prefixes)
            net.priority = classify_net(net)
            nets.append(net)
        else:
            # Non-net lines inside network (e.g. class rules) — attach to last net
            # or skip if no nets yet
            if nets:
                nets[-1].raw_block += line + '\n'
            i += 1

    return nets


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------

def write_dsn(
    path: str,
    pre_network: str,
    nets: List[DsnNet],
    post_network: str,
    included_net_names: Optional[Set[str]] = None,
) -> None:
    """Write a reordered DSN file.

    Args:
        included_net_names — if provided, only nets whose names are in this set
                             are written to (network ...).  Nets not included
                             are omitted entirely — freerouting will not route
                             them this pass, preserving any existing wiring.
    """
    ordered = sorted(nets, key=lambda n: (n.priority, nets.index(n)))

    if included_net_names is not None:
        ordered = [n for n in ordered if n.name in included_net_names]

    network_body = "".join(n.raw_block for n in ordered)

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(pre_network)
        fh.write(network_body)
        fh.write("  )\n")         # closing paren for (network
        fh.write(post_network)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def reorder_dsn(
    path_in: str,
    path_out: str,
    overrides: Optional[Dict[str, NetPriority]] = None,
    included_net_names: Optional[Set[str]] = None,
) -> List[DsnNet]:
    """
    Parse, classify, apply any manual overrides, reorder, and write.

    Args:
        path_in            — source DSN file (read-only)
        path_out           — destination DSN file (may be same as path_in)
        overrides          — {net_name: NetPriority} from the UI dialog
        included_net_names — if provided, only these nets appear in (network …);
                             all others are excluded from this routing pass.

    Returns:
        The ordered list of DsnNet objects (for UI display / reporting).
    """
    pre, nets, post = parse_dsn(path_in)

    if overrides:
        for net in nets:
            if net.name in overrides:
                net.priority = overrides[net.name]
                net.user_override = True

    write_dsn(path_out, pre, nets, post, included_net_names=included_net_names)
    return sorted(nets, key=lambda n: (n.priority, nets.index(n)))


def summarize(nets: List[DsnNet]) -> str:
    """Return a human-readable summary of the classification."""
    from collections import defaultdict
    groups: Dict[NetPriority, List[str]] = defaultdict(list)
    for n in nets:
        groups[n.priority].append(n.name)

    lines = []
    for p in sorted(groups):
        label = PRIORITY_LABELS[p]
        names = ", ".join(groups[p])
        lines.append(f"[{p}] {label}: {names}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: dsn_reorder.py INPUT.dsn OUTPUT.dsn")
        sys.exit(1)

    result = reorder_dsn(sys.argv[1], sys.argv[2])
    print(summarize(result))
    print(f"\nWrote {sys.argv[2]}")
