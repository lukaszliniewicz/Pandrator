"""The graphics probe Pandrator and the Manager share."""

from pathlib import Path

import pytest

from pandrator_manager.components import graphics_card

ROOT = Path(__file__).resolve().parents[1]


def test_the_two_copies_are_the_same_byte_for_byte():
    assert (ROOT / "pandrator" / "logic" / "graphics_card.py").read_bytes() == (
        ROOT / "pandrator_manager" / "components" / "graphics_card.py"
    ).read_bytes()


@pytest.mark.parametrize(
    "vendor,name,integrated",
    [
        ("NVIDIA", "NVIDIA GeForce RTX 3060", False),
        ("Intel", "Intel(R) UHD Graphics 620", True),
        ("Intel", "Intel(R) Arc(TM) Graphics", True),
        ("Intel", "Intel(R) Arc(TM) A770 Graphics", False),
        ("Intel", "DG2 [Arc A380]", False),
        ("AMD", "AMD Radeon(TM) Graphics", True),
        ("AMD", "AMD Radeon RX Vega 11 Graphics", True),
        ("AMD", "Advanced Micro Devices, Inc. [AMD/ATI] Raphael", True),
        ("AMD", "AMD Radeon RX 6600", False),
        ("AMD", "AMD Radeon 780M Graphics", True),
        ("AMD", "AMD Radeon RX 6600M", False),
        ("AMD", "AMD GPU (0x67df)", None),
        ("AMD", "AMD Device", None),
        ("Apple", "Apple M2", True),
        ("Unknown", "Something", None),
    ],
)
def test_integrated_graphics_are_recognised_when_it_can_be_told(vendor, name, integrated):
    assert graphics_card.is_integrated({"vendor": vendor, "name": name}) is integrated
