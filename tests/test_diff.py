"""Tests for fusionextractor.diff (fusion-diff)."""

import shutil
import xml.etree.ElementTree as ET

import pytest

from fusionextractor import FusionProject
from fusionextractor.diff import compare, format_report, load_design, main
from tests.conftest import SAMPLE_F3Z


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def sample_xml():
    with FusionProject(SAMPLE_F3Z) as p:
        return p.get_schematic(), p.get_board()


def _write_pair(tmp_path, name, sch_root, brd_root):
    base = tmp_path / name
    ET.ElementTree(sch_root).write(str(base) + ".sch", encoding="utf-8", xml_declaration=True)
    ET.ElementTree(brd_root).write(str(base) + ".brd", encoding="utf-8", xml_declaration=True)
    return base


@pytest.fixture
def unchanged_pair(tmp_path, sample_xml):
    sch, brd = sample_xml
    return _write_pair(tmp_path, "old", ET.fromstring(sch), ET.fromstring(brd))


def _first_signal_with_pads(brd, minimum):
    for sig in brd.iter("signal"):
        if len(sig.findall("contactref")) >= minimum:
            return sig
    raise AssertionError("sample board has no suitable signal")


# ---------------------------------------------------------------------------
# Identical designs
# ---------------------------------------------------------------------------

def test_f3z_compared_with_itself_is_identical():
    d = compare(SAMPLE_F3Z, SAMPLE_F3Z)
    assert d.is_identical
    assert d.connectivity_identical
    assert d.pad_groups_identical > 0
    assert d.old_signal_count == d.new_signal_count > 0


def test_f3z_and_extracted_eagle_pair_are_identical(unchanged_pair):
    assert compare(SAMPLE_F3Z, unchanged_pair).is_identical


def test_identical_report_says_no_differences():
    report = format_report(compare(SAMPLE_F3Z, SAMPLE_F3Z))
    assert "RESULT: no differences" in report
    assert "MOVED/ROTATED elements: 0" in report


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("suffix", ["", ".sch", ".brd"])
def test_eagle_input_forms(unchanged_pair, suffix):
    sch, brd = load_design(str(unchanged_pair) + suffix)
    assert sch.tag == "eagle" and brd.tag == "eagle"


def test_base_name_with_dots(tmp_path, sample_xml):
    sch, brd = sample_xml
    base = _write_pair(tmp_path, "board-v9.1", ET.fromstring(sch), ET.fromstring(brd))
    assert compare(base, SAMPLE_F3Z).is_identical


def test_missing_board_file(tmp_path, unchanged_pair):
    shutil.copy(str(unchanged_pair) + ".sch", tmp_path / "lonely.sch")
    with pytest.raises(FileNotFoundError):
        load_design(tmp_path / "lonely")


def test_missing_f3z():
    with pytest.raises(FileNotFoundError):
        load_design("does-not-exist.f3z")


# ---------------------------------------------------------------------------
# Detected changes
# ---------------------------------------------------------------------------

def test_part_value_change(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    part = next(p for p in sch.iter("part") if p.get("value"))
    old_value = part.get("value")
    part.set("value", old_value + "-CHANGED")
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    assert [(c.reference, c.field, c.old, c.new) for c in d.part_changes] == [
        (part.get("name"), "value", old_value, old_value + "-CHANGED")]
    assert d.connectivity_identical
    assert not d.is_identical


def test_element_moved(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    el = next(iter(brd.iter("element")))
    old_x = float(el.get("x"))
    el.set("x", str(old_x + 5))
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    assert len(d.elements_moved) == 1
    m = d.elements_moved[0]
    assert m.reference == el.get("name")
    assert m.new_x == pytest.approx(old_x + 5)
    assert d.connectivity_identical


def test_part_removed_from_both_views(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    name = next(iter(brd.iter("element"))).get("name")
    for parent in sch.iter():
        for child in list(parent):
            if child.tag == "part" and child.get("name") == name:
                parent.remove(child)
    for parent in brd.iter():
        for child in list(parent):
            if child.tag == "element" and child.get("name") == name:
                parent.remove(child)
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    assert d.parts_removed == [name]
    assert d.elements_removed == [name]
    assert d.parts_added == d.elements_added == []


def test_pad_moved_to_another_signal(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    src = _first_signal_with_pads(brd, 3)
    dst = next(s for s in brd.iter("signal") if s is not src and s.findall("contactref"))
    pad = src.findall("contactref")[0]
    src.remove(pad)
    dst.append(pad)
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    moved = (pad.get("element"), pad.get("pad"))
    changes = {c.name: c for c in d.signal_changes}
    assert changes[src.get("name")].removed == [moved]
    assert changes[dst.get("name")].added == [moved]
    assert not d.connectivity_identical
    assert d.pad_groups_only_old == d.pad_groups_only_new == 2
    assert "board connectivity is different" in format_report(d)


def test_renamed_signal_keeps_connectivity(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    sig = _first_signal_with_pads(brd, 2)
    old_name = sig.get("name")
    sig.set("name", "RENAMED_SIGNAL")
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    assert list(d.signals_removed) == [old_name]
    assert list(d.signals_added) == ["RENAMED_SIGNAL"]
    assert d.connectivity_identical


def test_package_change(tmp_path, sample_xml):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    el = next(iter(brd.iter("element")))
    el.set("package", "OTHER-PACKAGE")
    new = _write_pair(tmp_path, "new", sch, brd)

    d = compare(SAMPLE_F3Z, new)
    assert [(c.reference, c.field, c.new) for c in d.element_changes] == [
        (el.get("name"), "package", "OTHER-PACKAGE")]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def test_cli_identical_exit_0(capsys):
    assert main([str(SAMPLE_F3Z), str(SAMPLE_F3Z)]) == 0
    assert "RESULT: no differences" in capsys.readouterr().out


def test_cli_differences_exit_1(tmp_path, sample_xml, capsys):
    sch, brd = ET.fromstring(sample_xml[0]), ET.fromstring(sample_xml[1])
    next(iter(brd.iter("element"))).set("x", "999")
    new = _write_pair(tmp_path, "new", sch, brd)
    assert main([str(SAMPLE_F3Z), str(new)]) == 1
    assert "MOVED/ROTATED elements: 1" in capsys.readouterr().out


def test_cli_missing_file_exit_2(capsys):
    assert main([str(SAMPLE_F3Z), "does-not-exist.f3z"]) == 2
    assert "fusion-diff:" in capsys.readouterr().err
