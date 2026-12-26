"""Fail when the add-on asks for a newer openskp than FreeCAD's Addon Manager installs.

The Addon Manager installs Python packages with pip and
``--constraint .../FreeCAD/Addons/.../Data/Python/<version>/constraints.txt``,
which pins one exact openskp version. It ignores ``version_gte`` in
package.xml. If our minimum is above that pin, every Addon Manager user gets
"OpenSKP requires openskp>=..." and cannot fix it (freecad-openskp #62).

    python tools/check_openskp_pin.py

Checks that importer.py and package.xml state the same minimum, and that it
is not above the pin for any Python version FreeCAD ships.
"""
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHONS = ("3.11", "3.12", "3.13")
URL = "https://raw.githubusercontent.com/FreeCAD/Addons/refs/heads/main/Data/Python/{}/constraints.txt"


def version(text):
    return tuple(int(part) for part in text.split("."))


def fetch(url):
    """The text at ``url``. GitHub sometimes answers 503 for a moment, so a
    failed try is repeated twice."""
    for wait in (5, 15, None):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - fixed https URL
                return response.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError) as exc:
            if wait is None:
                raise
            print(f"{url}: {exc}; trying again in {wait} s")
            time.sleep(wait)


def main():
    source = (ROOT / "freecad" / "openskp_importer" / "importer.py").read_text(encoding="utf-8")
    m = re.search(r"^MIN_OPENSKP_VERSION = \((\d+), (\d+), (\d+)\)", source, re.M)
    if not m:
        sys.exit("MIN_OPENSKP_VERSION not found in importer.py")
    minimum = tuple(int(g) for g in m.groups())

    ns = "{https://wiki.freecad.org/Package_Metadata}"
    root = ET.parse(ROOT / "package.xml").getroot()  # noqa: S314 - this repository's own file
    deps = [d for d in root.iter(ns + "depend") if (d.text or "").strip() == "openskp"]
    if not deps or not deps[0].get("version_gte"):
        sys.exit('package.xml has no <depend type="python" version_gte="..."> for openskp')
    declared = version(deps[0].get("version_gte"))
    if declared != minimum:
        sys.exit(f"package.xml asks for openskp>={'.'.join(map(str, declared))}, "
                 f"importer.py for >={'.'.join(map(str, minimum))}")

    problems = []
    for py in PYTHONS:
        text = fetch(URL.format(py))
        pin = re.search(r"^openskp==([\d.]+)\s*$", text, re.M | re.I)
        if pin is None:
            print(f"Python {py}: FreeCAD pins no openskp version")
            continue
        pinned = version(pin.group(1))
        state = "ok" if minimum <= pinned else "TOO NEW"
        print(f"Python {py}: FreeCAD installs openskp {pin.group(1)}, "
              f"we need {'.'.join(map(str, minimum))}: {state}")
        if minimum > pinned:
            problems.append(py)
    if problems:
        sys.exit("Our minimum openskp is above what FreeCAD's Addon Manager installs for Python "
                 + ", ".join(problems) + ". Wait for FreeCAD/Addons to raise the pin before "
                 "raising the minimum (see CONTRIBUTING.md).")


if __name__ == "__main__":
    main()
