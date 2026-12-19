"""Measure how a model bills images and pick the cheapest setting that still reads small text.

Providers bill images in different ways. Some charge a fixed number of tokens
per image, so a smaller image saves nothing. Others charge by pixel area, so a
smaller image costs less. Some also have a detail setting (Gemini
``mediaResolution``, OpenAI-compatible ``detail``) that changes the price and
can change how billing works.

Calibration sends the probes in ``probes/`` at several sizes and detail
settings. Each probe is a 1920x1080 frame with a short code in 22-point type
near the bottom-right corner, the size of a serial number or fine print in a
1080p video. For each setting it records the input tokens the backend reported
and whether the model read every probe's code. The profile it writes picks the
cheapest setting that read all probes at its size and at every larger size;
inspection runs use it when no size or detail is set explicitly.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from vlm_engine.providers import ModelBackend

PROBES_DIR = Path(__file__).parent / "probes"
PROBE_WIDTH = 1920
# Sizes sent, by longest edge; the probe's own width means the original.
WIDTHS = (480, 960, PROBE_WIDTH)
PROFILE_DIR_ENV = "VIDEO_PERCEPTION_VLM_PROFILE_DIR"
# Within this ratio, the largest image cost no more than the smallest: fixed price per image.
FLAT_RATIO = 1.15

PROMPT = (
    "Near the bottom-right corner of this image there is a short reference code in small "
    'white text. Return JSON {"code": "<the code exactly as printed>"}, or '
    '{"code": null} if you cannot read it.'
)


def load_probes() -> list[dict]:
    """The shipped probes: [{"path", "code"}]."""
    listing = json.loads((PROBES_DIR / "probes.json").read_text())
    return [{"path": str(PROBES_DIR / p["file"]), "code": p["code"]} for p in listing]


def _normalise(text) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def _read(answer, code: str) -> bool:
    """The answer holds the code; a model may also repeat the "Ref" label."""
    return _normalise(code) in _normalise(answer)


def billing(measurements: list[dict], detail: str | None) -> str:
    """'per-image' when the largest image cost no more than the smallest at this detail, else 'per-area'."""
    tokens = {m["width"]: m["input_tokens"] for m in measurements
              if m["detail"] == detail and m["input_tokens"] is not None}
    if min(WIDTHS) not in tokens or max(WIDTHS) not in tokens:
        return "unknown"
    return "per-image" if tokens[max(WIDTHS)] <= tokens[min(WIDTHS)] * FLAT_RATIO else "per-area"


def choose(measurements: list[dict]) -> dict | None:
    """The cheapest setting that read the probes at its size and at every larger size.

    Requiring the larger sizes too keeps one lucky answer near the limit of
    legibility from picking a setting that does not read reliably. Ties go to
    the larger image. The probe's own width becomes max size 0 (send the
    original) when a larger image costs no more at that detail. Returns None
    when no setting qualifies, so runs keep their defaults.
    """
    candidates = []
    for m in measurements:
        same_detail = [x for x in measurements if x["detail"] == m["detail"] and x["width"] >= m["width"]]
        if m["input_tokens"] is not None and all(x["read"] for x in same_detail):
            candidates.append(m)
    if not candidates:
        return None
    best = min(candidates, key=lambda m: (m["input_tokens"], -m["width"]))
    max_size = best["width"]
    if max_size == PROBE_WIDTH and billing(measurements, best["detail"]) == "per-image":
        max_size = 0
    return {"detail": best["detail"], "max_size": max_size, "input_tokens": best["input_tokens"]}


class CalibrationError(RuntimeError):
    """A request failed, so the measurements are incomplete and no profile is written."""


def calibrate(backend: ModelBackend, model: str) -> dict:
    """Send every probe at every size and detail setting; return the measurements and the choice."""
    from vlm_engine.main import prepare_image  # main imports this module

    probes = load_probes()
    details = [None] + (["low"] if "low" in backend.detail_levels else [])
    measurements, errors = [], []
    with tempfile.TemporaryDirectory() as work:
        for detail in details:
            for width in WIDTHS:
                tokens, answers = [], []
                for probe in probes:
                    try:
                        send, _ = prepare_image(probe["path"], 0 if width == PROBE_WIDTH else width, work)
                        output, used = backend.query(send, "", PROMPT, model, detail=detail)
                    except Exception as e:
                        errors.append(f"detail={detail} width={width}: {str(e)[:200]}")
                        continue
                    tokens.append(used.get("input_tokens"))
                    answers.append(output.get("code"))
                measurements.append({
                    "detail": detail,
                    "width": width,
                    "input_tokens": None if not tokens or None in tokens else max(tokens),
                    "answers": answers,
                    "read": len(answers) == len(probes)
                    and all(_read(a, p["code"]) for a, p in zip(answers, probes)),
                })
    if errors:
        more = f" (+{len(errors) - 3} more)" if len(errors) > 3 else ""
        raise CalibrationError("; ".join(errors[:3]) + more)
    return {
        "backend": backend.name,
        "model": model,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "probes": [p["code"] for p in probes],
        "billing": {str(d or "default"): billing(measurements, d) for d in details},
        "measurements": measurements,
        "choice": choose(measurements),
    }


def profile_path(backend_id: str, model: str) -> Path:
    root = Path(os.environ.get(PROFILE_DIR_ENV) or Path.home() / ".cache" / "video-perception" / "vlm-profiles")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{backend_id}--{model}")
    return root / f"{safe}.json"


def save_profile(profile: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, indent=2) + "\n")


def load_choice(backend_id: str, model: str) -> tuple[dict | None, Path]:
    """The saved choice for this backend and model; None when never calibrated or nothing qualified."""
    path = profile_path(backend_id, model)
    if not path.is_file():
        return None, path
    return json.loads(path.read_text()).get("choice"), path
