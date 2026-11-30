"""The new LED mapping must light exactly the same bits as the original vu_display.disp_amp()."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from kitt.leds import bar_bits, vu_levels


def original_disp_amp(value):  # copied logic from the v1 vu_meter/vu_display/vu_display.py
    set1A = set1B = set2A = set2B = 0
    for i in range(min(value, 8)):
        set1B |= 1 << i
    if value >= 9:
        for i in range(min(value - 8, 2)):
            set1A |= 1 << i
    if value >= 4:
        for i in range(min(value - 3, 7)):
            set2A |= 1 << i
            set2B = set2A
    return set1A, set1B, set2A, set2B


def test_vu_matches_original():
    for v in range(11):
        assert bar_bits(*vu_levels(v)) == original_disp_amp(v), v


def test_independent_columns():
    assert bar_bits(10, 0, 7) == (0b11, 0xFF, 0, 0b1111111)
    assert bar_bits(-3, 99, 2) == (0, 0, 0b1111111, 0b11)


if __name__ == "__main__":
    test_vu_matches_original(); test_independent_columns(); print("ok")
