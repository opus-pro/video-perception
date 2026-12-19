#!/usr/bin/env python3
"""Render the calibration probes shipped in vlm_engine/probes.

Each probe is a 1920x1080 frame with a short code in 22-point bold type near
the bottom-right corner, on a textured background: the size of a serial number
or fine print in a 1080p video. The codes differ from the perception eval's
fixtures, so the eval stays an independent check of what calibration picks.

Needs ImageMagick and the macOS Arial Bold font:

    python3 tools/vlm/scripts/make_probes.py
"""

import json
import subprocess
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "vlm_engine" / "probes"
FONT_BOLD = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
PROBES = [
    {"file": "probe-1.jpg", "code": "KD4-7RW", "seed": 11, "plasma": "#4b5563-#9ca3af"},
    {"file": "probe-2.jpg", "code": "H8T-3MV", "seed": 23, "plasma": "#6d28d9-#f9a8d4"},
    {"file": "probe-3.jpg", "code": "P2X-9EN", "seed": 37, "plasma": "#065f46-#a7f3d0"},
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for p in PROBES:
        subprocess.run(
            ["magick", "-seed", str(p["seed"]), "-size", "1920x1080", f"plasma:{p['plasma']}",
             "-blur", "0x1.5", "-fill", "white", "-stroke", "#111827", "-strokewidth", "1",
             "-font", FONT_BOLD, "-pointsize", "22", "-gravity", "southeast",
             "-annotate", "+60+50", "Ref " + p["code"], "-quality", "92", str(OUT / p["file"])],
            check=True,
        )
    (OUT / "probes.json").write_text(
        json.dumps([{"file": p["file"], "code": p["code"]} for p in PROBES], indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
