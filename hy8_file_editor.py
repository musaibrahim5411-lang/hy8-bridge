r"""
HY-8 Project File Editor
===========================
Read, modify, and write .hy8 project files programmatically.

The .hy8 format is a simple keyword-value text format:
    KEYWORD          value1   value2   value3

This module lets you:
  - Load a .hy8 file into a list of lines
  - Get the current values for a given keyword
  - Set new values for a given keyword (preserving the keyword and
    reasonable spacing)
  - Save the modified lines back to a new .hy8 file

IMPORTANT: Some keywords appear more than once in a file with different
meanings depending on context (e.g. multiple culverts each have their own
BARRELDATA line). The functions here operate on line index directly when
you need precision, or on the Nth occurrence of a keyword.

Usage as a library:
    from hy8_file_editor import Hy8File

    proj = Hy8File.load(r"C:\path\to\project.hy8")
    print(proj.get_field("BARRELDATA"))       # -> ['7.545932', '7.545932', '0.012000', '0.000000']
    proj.set_field("BARRELDATA", [8.0, 8.0, 0.012, 0.0])
    proj.save(r"C:\path\to\project_modified.hy8")

Usage from command line (inspect a field):
    python hy8_file_editor.py PATH_TO_PROJECT.hy8 BARRELDATA
"""

import sys
import re
from pathlib import Path


class Hy8File:
    # HY-8's .hy8 file format stores geometry values (BARRELDATA, CHANNELGEOMETRY,
    # elevations in INVERTDATA, etc.) internally in US customary units (feet),
    # REGARDLESS of the project's display unit setting (UNITS keyword). A
    # project displaying meters/mm in the HY-8 UI (SI mode) still has these
    # raw numbers stored in feet in the file. Confirmed empirically: writing
    # 9.0 into BARRELDATA displayed as Diameter = 2743.200 mm in the UI,
    # which is exactly 9.0 ft (9.0 * 0.3048 = 2.7432 m = 2743.2 mm).
    FEET_TO_METERS = 0.3048
    METERS_TO_FEET = 1.0 / 0.3048

    def __init__(self, lines):
        self.lines = lines  # list of raw lines, without trailing newline

    @classmethod
    def load(cls, path):
        path = Path(path)
        text = path.read_text(encoding="utf-8", errors="replace")
        # HY-8 files use \n line endings typically; split generically
        lines = text.splitlines()
        return cls(lines)

    def save(self, path):
        path = Path(path)
        # HY-8 files appear to use plain \n; join and write
        text = "\n".join(self.lines) + "\n"
        path.write_text(text, encoding="utf-8")

    def find_keyword_lines(self, keyword):
        """Return list of (index, line) for every line starting with this keyword."""
        pattern = re.compile(r"^\s*" + re.escape(keyword) + r"(\s|$)")
        return [(i, line) for i, line in enumerate(self.lines) if pattern.match(line)]

    def get_field(self, keyword, occurrence=0):
        """
        Return the list of value tokens (as strings) after the keyword,
        for the Nth occurrence (0-indexed) of that keyword in the file.
        """
        matches = self.find_keyword_lines(keyword)
        if not matches:
            raise KeyError(f"Keyword '{keyword}' not found in file.")
        if occurrence >= len(matches):
            raise IndexError(f"Keyword '{keyword}' only appears {len(matches)} time(s); "
                              f"occurrence {occurrence} requested.")
        idx, line = matches[occurrence]
        # Strip the keyword itself, keep the rest, split on whitespace
        rest = line[len(keyword):]
        tokens = rest.split()
        return tokens

    def set_field(self, keyword, new_values, occurrence=0, keyword_column_width=21):
        """
        Replace the value tokens after `keyword` (Nth occurrence) with
        new_values (list of numbers or strings). Preserves the same
        keyword-then-padded-spacing style as the original file uses
        (default column width matches HY-8's typical ~21 char keyword field).
        """
        matches = self.find_keyword_lines(keyword)
        if not matches:
            raise KeyError(f"Keyword '{keyword}' not found in file.")
        if occurrence >= len(matches):
            raise IndexError(f"Keyword '{keyword}' only appears {len(matches)} time(s); "
                              f"occurrence {occurrence} requested.")
        idx, old_line = matches[occurrence]

        # Format values: floats get 6 decimal places (matches HY-8 style),
        # ints/strings pass through as-is.
        formatted = []
        for v in new_values:
            if isinstance(v, float):
                formatted.append(f"{v:.6f}")
            else:
                formatted.append(str(v))

        value_str = "  ".join(formatted)
        padded_keyword = keyword.ljust(keyword_column_width)
        new_line = f"{padded_keyword}{value_str}"

        self.lines[idx] = new_line

    def get_field_meters(self, keyword, occurrence=0):
        """
        Like get_field, but converts every numeric token from feet to meters.
        Use this for geometry keywords (BARRELDATA, CHANNELGEOMETRY,
        INVERTDATA, elevations, etc.) when you want SI values.
        """
        tokens = self.get_field(keyword, occurrence)
        return [float(t) * self.FEET_TO_METERS for t in tokens]

    def set_field_meters(self, keyword, new_values_meters, occurrence=0, keyword_column_width=21):
        """
        Like set_field, but takes values in meters and converts to feet
        before writing (matching HY-8's internal storage convention).
        Non-numeric trailing values (rare) should use set_field directly.
        """
        feet_values = [v * self.METERS_TO_FEET for v in new_values_meters]
        self.set_field(keyword, feet_values, occurrence, keyword_column_width)

    def all_keywords(self):
        """Return the set of distinct keywords found (first token on each line)."""
        kws = set()
        for line in self.lines:
            stripped = line.strip()
            if not stripped:
                continue
            first_token = stripped.split()[0] if stripped.split() else ""
            if first_token and first_token.isupper():
                kws.add(first_token)
        return sorted(kws)


def main():
    if len(sys.argv) < 3:
        print("Usage: python hy8_file_editor.py <path_to_project.hy8> <KEYWORD> [occurrence]")
        print("       python hy8_file_editor.py <path_to_project.hy8> --list-keywords")
        sys.exit(1)

    proj_path = sys.argv[1]
    proj = Hy8File.load(proj_path)

    if sys.argv[2] == "--list-keywords":
        for kw in proj.all_keywords():
            print(kw)
        return

    keyword = sys.argv[2]
    occurrence = int(sys.argv[3]) if len(sys.argv) > 3 else 0

    matches = proj.find_keyword_lines(keyword)
    print(f"Found {len(matches)} occurrence(s) of '{keyword}':")
    for i, (idx, line) in enumerate(matches):
        marker = " <-- selected" if i == occurrence else ""
        print(f"  [{i}] line {idx}: {line}{marker}")

    values = proj.get_field(keyword, occurrence)
    print(f"\nParsed values: {values}")


if __name__ == "__main__":
    main()
