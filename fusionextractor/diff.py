"""Compare two revisions of an EAGLE / Fusion Electronics design.

The comparison covers schematic parts and nets, board elements and signals, and a
name-independent check of board connectivity. Each side of the comparison can be a
Fusion Electronics ``.f3z`` file or an EAGLE ``.sch`` / ``.brd`` pair.

Library use::

    from fusionextractor.diff import compare, format_report

    result = compare("board-v1.f3z", "board-v2.f3z")
    if not result.connectivity_identical:
        print(format_report(result))

Command line::

    fusion-diff OLD NEW

Exit status: 0 if the designs have no differences, 1 if they have differences,
2 on an error.
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .exceptions import FusionExtractorError
from .f3z import FusionProject

try:
    _VERSION = version("fusionextractor")
except PackageNotFoundError:  # running from a source tree that is not installed
    _VERSION = "unknown"

_PART_FIELDS = ("library", "deviceset", "device", "technology", "value")
_ELEMENT_FIELDS = ("library", "package", "value")

# A schematic pin: (part, gate, pin). A board pad: (element, pad).
Pin = tuple[str, str, str]
Pad = tuple[str, str]


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass
class FieldChange:
    """One field of a part or element that has a different value in the new design."""

    reference: str
    field: str        # e.g. "value", "device", "package", or "attr:MPN"
    old: str | None
    new: str | None


@dataclass
class ConnectionChange:
    """A net or signal that exists in both designs but connects to different pins or pads."""

    name: str
    removed: list[tuple]   # pins or pads that the net had in the old design only
    added: list[tuple]     # pins or pads that the net has in the new design only


@dataclass
class ElementMove:
    """A board element that moved or rotated. Coordinates are in board units (normally mm)."""

    reference: str
    old_x: float
    old_y: float
    old_rotation: str      # EAGLE rotation string, e.g. "R90" or "MR180"
    new_x: float
    new_y: float
    new_rotation: str


@dataclass
class DesignDiff:
    """The result of :func:`compare`. "Old" is the first design, "new" is the second."""

    old_name: str
    new_name: str

    # Schematic
    parts_removed: list[str] = field(default_factory=list)
    parts_added: list[str] = field(default_factory=list)
    part_changes: list[FieldChange] = field(default_factory=list)
    nets_removed: dict[str, list[Pin]] = field(default_factory=dict)
    nets_added: dict[str, list[Pin]] = field(default_factory=dict)
    net_changes: list[ConnectionChange] = field(default_factory=list)

    # Board
    elements_removed: list[str] = field(default_factory=list)
    elements_added: list[str] = field(default_factory=list)
    element_changes: list[FieldChange] = field(default_factory=list)
    elements_moved: list[ElementMove] = field(default_factory=list)
    signals_removed: dict[str, list[Pad]] = field(default_factory=dict)
    signals_added: dict[str, list[Pad]] = field(default_factory=dict)
    signal_changes: list[ConnectionChange] = field(default_factory=list)

    # Name-independent connectivity: a "pad group" is the set of pads joined by one signal.
    old_signal_count: int = 0
    new_signal_count: int = 0
    pad_groups_identical: int = 0
    pad_groups_only_old: int = 0
    pad_groups_only_new: int = 0
    old_via_count: int = 0
    new_via_count: int = 0

    @property
    def connectivity_identical(self) -> bool:
        """True if both boards join the same pads together, whatever the signal names are."""
        return self.pad_groups_only_old == 0 and self.pad_groups_only_new == 0

    @property
    def is_identical(self) -> bool:
        """True if the comparison found no differences of any kind."""
        return not any((
            self.parts_removed, self.parts_added, self.part_changes,
            self.nets_removed, self.nets_added, self.net_changes,
            self.elements_removed, self.elements_added, self.element_changes,
            self.elements_moved, self.signals_removed, self.signals_added,
            self.signal_changes,
            self.old_via_count != self.new_via_count,
        )) and self.connectivity_identical


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _parse_xml(data: bytes, source: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise FusionExtractorError(f"Cannot parse {source} as EAGLE XML: {exc}") from exc


def load_design(path: str | os.PathLike) -> tuple[ET.Element, ET.Element]:
    """Return the (schematic, board) XML roots of a design.

    ``path`` can be a ``.f3z`` file, an EAGLE ``.sch`` or ``.brd`` file, or an EAGLE
    base name without an extension (``board-v1`` reads ``board-v1.sch`` and
    ``board-v1.brd``). Base names that contain dots, such as ``board-v1.2``, are
    accepted.
    """
    p = Path(path)
    if p.suffix.lower() == ".f3z":
        with FusionProject(p) as proj:
            return (_parse_xml(proj.get_schematic(), f"{p} (schematic)"),
                    _parse_xml(proj.get_board(), f"{p} (board)"))

    base = str(p.with_suffix("")) if p.suffix.lower() in (".sch", ".brd") else str(p)
    sch, brd = Path(base + ".sch"), Path(base + ".brd")
    for f in (sch, brd):
        if not f.is_file():
            raise FileNotFoundError(f"File not found: {f}")
    return _parse_xml(sch.read_bytes(), str(sch)), _parse_xml(brd.read_bytes(), str(brd))


def _sch_parts(root: ET.Element) -> dict[str, dict]:
    out = {}
    for p in root.iter("part"):
        info = {k: p.get(k, "") for k in _PART_FIELDS}
        info["attrs"] = {a.get("name"): a.get("value") for a in p.findall("attribute")}
        out[p.get("name")] = info
    return out


def _sch_nets(root: ET.Element) -> dict[str, set[Pin]]:
    nets: dict[str, set[Pin]] = defaultdict(set)
    for net in root.iter("net"):
        for pr in net.iter("pinref"):
            nets[net.get("name")].add((pr.get("part"), pr.get("gate"), pr.get("pin")))
    return nets


def _brd_elements(root: ET.Element) -> dict[str, dict]:
    out = {}
    for e in root.iter("element"):
        info = {k: e.get(k, "") for k in _ELEMENT_FIELDS}
        info["x"] = float(e.get("x", 0))
        info["y"] = float(e.get("y", 0))
        info["rot"] = e.get("rot", "R0")
        out[e.get("name")] = info
    return out


def _brd_signals(root: ET.Element) -> dict[str, set[Pad]]:
    sigs: dict[str, set[Pad]] = defaultdict(set)
    for s in root.iter("signal"):
        sigs[s.get("name")]  # a signal with no pads is still a signal
        for c in s.findall("contactref"):
            sigs[s.get("name")].add((c.get("element"), c.get("pad")))
    return sigs


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def _compare_connections(old: dict[str, set], new: dict[str, set]):
    removed = {n: sorted(old[n]) for n in sorted(set(old) - set(new))}
    added = {n: sorted(new[n]) for n in sorted(set(new) - set(old))}
    changed = [ConnectionChange(n, sorted(old[n] - new[n]), sorted(new[n] - old[n]))
               for n in sorted(set(old) & set(new)) if old[n] != new[n]]
    return removed, added, changed


def compare(old: str | os.PathLike, new: str | os.PathLike) -> DesignDiff:
    """Compare two designs. See :func:`load_design` for the accepted inputs."""
    old_sch, old_brd = load_design(old)
    new_sch, new_brd = load_design(new)
    d = DesignDiff(old_name=str(old), new_name=str(new))

    # Schematic parts
    pa, pb = _sch_parts(old_sch), _sch_parts(new_sch)
    d.parts_removed = sorted(set(pa) - set(pb))
    d.parts_added = sorted(set(pb) - set(pa))
    for ref in sorted(set(pa) & set(pb)):
        x, y = pa[ref], pb[ref]
        for k in _PART_FIELDS:
            if x[k] != y[k]:
                d.part_changes.append(FieldChange(ref, k, x[k], y[k]))
        for k in sorted(set(x["attrs"]) | set(y["attrs"])):
            if x["attrs"].get(k) != y["attrs"].get(k):
                d.part_changes.append(FieldChange(ref, f"attr:{k}", x["attrs"].get(k), y["attrs"].get(k)))

    # Schematic nets
    d.nets_removed, d.nets_added, d.net_changes = _compare_connections(_sch_nets(old_sch), _sch_nets(new_sch))

    # Board elements
    ea, eb = _brd_elements(old_brd), _brd_elements(new_brd)
    d.elements_removed = sorted(set(ea) - set(eb))
    d.elements_added = sorted(set(eb) - set(ea))
    for ref in sorted(set(ea) & set(eb)):
        x, y = ea[ref], eb[ref]
        for k in _ELEMENT_FIELDS:
            if x[k] != y[k]:
                d.element_changes.append(FieldChange(ref, k, x[k], y[k]))
        if (x["x"], x["y"], x["rot"]) != (y["x"], y["y"], y["rot"]):
            d.elements_moved.append(ElementMove(ref, x["x"], x["y"], x["rot"], y["x"], y["y"], y["rot"]))

    # Board signals
    ga, gb = _brd_signals(old_brd), _brd_signals(new_brd)
    d.signals_removed, d.signals_added, d.signal_changes = _compare_connections(ga, gb)

    # Name-independent connectivity
    ca = {frozenset(v) for v in ga.values() if v}
    cb = {frozenset(v) for v in gb.values() if v}
    d.old_signal_count, d.new_signal_count = len(ga), len(gb)
    d.pad_groups_identical = len(ca & cb)
    d.pad_groups_only_old = len(ca - cb)
    d.pad_groups_only_new = len(cb - ca)
    d.old_via_count = sum(1 for _ in old_brd.iter("via"))
    d.new_via_count = sum(1 for _ in new_brd.iter("via"))
    return d


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _fmt_num(v: float) -> str:
    return f"{v:g}"


def format_report(d: DesignDiff) -> str:
    """Return a plain-text report of a :class:`DesignDiff`."""
    out = [f"A (old) = {d.old_name}", f"B (new) = {d.new_name}"]

    out += ["", "=== SCHEMATIC PARTS ==="]
    out += [f"REMOVED {r}" for r in d.parts_removed]
    out += [f"ADDED   {r}" for r in d.parts_added]
    out += [f"CHANGED {c.reference} {c.field}: {c.old!r} -> {c.new!r}" for c in d.part_changes]

    out += ["", "=== SCHEMATIC NETS (by name) ==="]
    out += [f"REMOVED net {n} {pins}" for n, pins in d.nets_removed.items()]
    out += [f"ADDED   net {n} {pins}" for n, pins in d.nets_added.items()]
    out += [f"CHANGED net {c.name}  -: {c.removed}  +: {c.added}" for c in d.net_changes]

    out += ["", "=== BOARD ELEMENTS ==="]
    out += [f"REMOVED {r}" for r in d.elements_removed]
    out += [f"ADDED   {r}" for r in d.elements_added]
    out += [f"CHANGED {c.reference} {c.field}: {c.old!r} -> {c.new!r}" for c in d.element_changes]
    out.append(f"MOVED/ROTATED elements: {len(d.elements_moved)}")
    out += [f"  {m.reference:<10} ({_fmt_num(m.old_x)},{_fmt_num(m.old_y)} {m.old_rotation})"
            f" -> ({_fmt_num(m.new_x)},{_fmt_num(m.new_y)} {m.new_rotation})" for m in d.elements_moved]

    out += ["", "=== BOARD SIGNALS (by name) ==="]
    out += [f"REMOVED sig {n} {pads}" for n, pads in d.signals_removed.items()]
    out += [f"ADDED   sig {n} {pads}" for n, pads in d.signals_added.items()]
    out += [f"CHANGED sig {c.name}  -: {c.removed}  +: {c.added}" for c in d.signal_changes]

    out += ["", "=== BOARD CONNECTIVITY (name-independent) ==="]
    out.append(f"signals: A {d.old_signal_count}, B {d.new_signal_count}")
    out.append(f"pad groups: identical {d.pad_groups_identical}, only in A {d.pad_groups_only_old},"
               f" only in B {d.pad_groups_only_new}")
    out.append(f"vias: A {d.old_via_count}, B {d.new_via_count}")
    out.append("")
    if d.is_identical:
        out.append("RESULT: no differences")
    elif d.connectivity_identical:
        out.append("RESULT: differences found; board connectivity is identical")
    else:
        out.append("RESULT: differences found; board connectivity is different")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fusion-diff",
        description="Compare two revisions of an EAGLE / Fusion Electronics design: parts, nets, "
                    "board elements, signals and connectivity.",
        epilog="Each design can be a .f3z file, an EAGLE .sch or .brd file, or an EAGLE base name "
               "(name reads name.sch and name.brd). Exit status: 0 no differences, "
               "1 differences found, 2 error.",
    )
    parser.add_argument("old", help="the first (old) design")
    parser.add_argument("new", help="the second (new) design")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_VERSION}")
    args = parser.parse_args(argv)

    try:
        result = compare(args.old, args.new)
    except (FileNotFoundError, FusionExtractorError) as exc:
        print(f"fusion-diff: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(format_report(result))
    return 0 if result.is_identical else 1


if __name__ == "__main__":
    sys.exit(main())
