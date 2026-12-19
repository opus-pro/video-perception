#!/usr/bin/env python3
"""video-perception-vlm — VLM inference engine for Video Perception.

Runs built-in capability prompt packs against keyframes via a configurable
user-managed model backend (Ollama or Gemini).
Called internally by the Video Perception executor for registered capabilities.

Usage:
    video-perception-vlm --preset gibberish-text --scenes scenes.json --keyframe-dir stats/
    video-perception-vlm --preset gibberish-text,scene-description --scenes ... --keyframe-dir ...
    video-perception-vlm --list-presets
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from vlm_engine import calibrate
from vlm_engine.providers import ModelBackend, get_provider

DEFAULT_MODEL = "gemini-2.5-flash"

# Longest image edge sent to a model, matching `video-perception sample`.
# Most backends bill images by pixel area, so a full-resolution keyframe can
# cost several times a 960-pixel one; some charge a fixed amount per image.
# 0 sends the original image. `--calibrate` measures which one a model does.
DEFAULT_MAX_SIZE = 960
MAX_SIZE_ENV = "VIDEO_PERCEPTION_VLM_MAX_SIZE"
# The backend's image detail setting (Gemini mediaResolution, OpenAI-compatible detail).
DETAIL_ENV = "VIDEO_PERCEPTION_VLM_DETAIL"

# Reserved key query_vlm uses to hand what was sent back to the runner.
_SENT_KEY = "_model_input"

PRESETS_DIR = Path(__file__).parent / "presets"

# ── Prompt Loader ──────────────────────────────────────────────

def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Parse YAML frontmatter from a prompt.md file. Returns (meta, body)."""
    if not text.startswith("---"):
        return {}, text
    _, fm, body = text.split("---", 2)
    meta = {}
    for line in fm.strip().splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip().strip('"').strip("'")
    return meta, body.strip()


def load_prompt(path: Path) -> dict:
    """Load a registered capability prompt.md file.

    Returns dict with keys: system, prompt, version, name.
    """
    if not path.exists():
        raise FileNotFoundError(f"No prompt file: {path}")

    text = path.read_text()
    meta, body = _parse_frontmatter(text)

    sections = {"system": [], "prompt": []}
    current = None
    for line in body.splitlines():
        heading = line.strip().lower()
        if heading == "## system":
            current = "system"
            continue
        elif heading == "## prompt":
            current = "prompt"
            continue
        if current in sections:
            sections[current].append(line)

    return {
        "system": "\n".join(sections["system"]).strip(),
        "prompt": "\n".join(sections["prompt"]).strip(),
        "version": meta.get("version", "0.0"),
        "name": meta.get("task", path.stem),
        "model": meta.get("model", None),
    }


def fuse_prompts(prompts: list[dict]) -> dict:
    """Combine N preset prompts into a single fused prompt for one-call inference.

    The fused prompt asks the model to return a top-level JSON object with one
    key per task. Each task's capability contract is preserved under a section
    header so the model has the same context it would have in a single-task
    call.
    """
    if len(prompts) < 2:
        raise ValueError(f"fuse_prompts requires >=2 prompts, got {len(prompts)}")

    names = [p["name"] for p in prompts]

    system_parts = [
        "You are a video frame analyst handling multiple tasks in a single response.",
        "",
        "Each task below has its own observation contract. Apply each task independently to the same image.",
    ]
    for p in prompts:
        if p["system"]:
            system_parts.append("")
            system_parts.append(f"## Task: {p['name']}")
            system_parts.append(p["system"])

    user_parts = [
        "For the image, return a single JSON object with one top-level key per task. Each key's value must conform to its task's output contract.",
    ]
    for p in prompts:
        user_parts.append("")
        user_parts.append(f"## {p['name']}")
        user_parts.append(p["prompt"])

    user_parts.append("")
    user_parts.append("Required output shape:")
    user_parts.append("{")
    user_parts.extend(f'  "{n}": {{...task-specific fields...}}{"," if i < len(names) - 1 else ""}'
                     for i, n in enumerate(names))
    user_parts.append("}")
    user_parts.append("")
    user_parts.append("Return ONLY the JSON object — no commentary, no markdown fences.")

    return {
        "system": "\n".join(system_parts),
        "prompt": "\n".join(user_parts),
        "version": "fused-1.0",
        "name": "fused:" + ",".join(names),
        "task_names": names,
        "source_versions": {p["name"]: p["version"] for p in prompts},
        "model": None,
    }


def split_fused_response(response: dict, task_names: list[str]) -> dict[str, dict]:
    """Split a fused VLM response into per-task dicts.

    Handles three cases:
    - VLM returned the expected shape: one key per task.
    - VLM returned partial keys: missing tasks get an error entry.
    - VLM returned an error wrapper (no task keys at all): every task inherits the error.
    """
    if "error" in response and not any(n in response for n in task_names):
        return {n: {"error": response["error"]} for n in task_names}

    out: dict[str, dict] = {}
    for name in task_names:
        if name in response and isinstance(response[name], dict):
            out[name] = response[name]
        else:
            out[name] = {"error": f"task '{name}' missing in fused response"}
    return out


def failed_scenes(output: dict) -> list[str]:
    """Return human-readable failures from single or fused inspection output."""
    tasks = (
        [value for key, value in output.items() if key != "_fusion"]
        if "_fusion" in output
        else [output]
    )
    failures: list[str] = []
    for task in tasks:
        task_name = task.get("task", "unknown")
        for scene in task.get("scenes", []):
            if "error" in scene:
                failures.append(
                    f"{task_name} scene {scene.get('scene_idx', '?')}: {scene['error']}"
                )
    return failures


def ensure_inspection_succeeded(output: dict) -> None:
    """Prevent provider errors from being reported as successful capabilities."""
    failures = failed_scenes(output)
    if failures:
        preview = "; ".join(failures[:3])
        suffix = f" (+{len(failures) - 3} more)" if len(failures) > 3 else ""
        raise RuntimeError(f"VLM inspection failed: {preview}{suffix}")


# ── Image Preparation ──────────────────────────────────────────

def validate_max_size(value: int) -> int:
    """Accept 0 (send the original) or an edge length of 32..4096 pixels."""
    if value != 0 and not 32 <= value <= 4096:
        raise ValueError("max size must be 0 or 32..4096")
    return value


def image_size(path: str) -> tuple[int, int]:
    """Return (width, height) of an image as decoded by ffprobe."""
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", path,
        ],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    try:
        width, height = (int(v) for v in out.split("x")[:2])
    except ValueError:
        width = height = 0
    if width <= 0 or height <= 0:
        raise ValueError(f"cannot read image size: {path}")
    return width, height


def prepare_image(image_path: str, max_size: int, work_dir: str) -> tuple[str, dict]:
    """Downscale an image so its longest edge is at most max_size; never upscale.

    Returns the path to send and a record of the source and sent sizes.
    """
    width, height = image_size(image_path)
    send_path = image_path
    if max_size and max(width, height) > max_size:
        send_path = str(Path(work_dir) / f"{Path(image_path).stem}_max{max_size}.png")
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-i", image_path, "-vf",
                f"scale='min({max_size},iw)':'min({max_size},ih)'"
                ":force_original_aspect_ratio=decrease",
                send_path,
            ],
            capture_output=True, check=True,
        )
    sent_width, sent_height = (width, height) if send_path == image_path else image_size(send_path)
    return send_path, {
        "source_width": width,
        "source_height": height,
        "sent_width": sent_width,
        "sent_height": sent_height,
    }


def take_model_input(response: dict) -> dict | None:
    """Remove and return what query_vlm recorded about the request it sent."""
    return response.pop(_SENT_KEY, None)


def usage_totals(model_inputs: list[dict]) -> dict:
    """Sum token usage over calls; a total is None unless every call reported it."""
    def total(key: str) -> int | None:
        values = [m["usage"].get(key) for m in model_inputs]
        if not values or any(v is None for v in values):
            return None
        return sum(values)

    return {
        "calls": len(model_inputs),
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
    }


# ── VLM Client ─────────────────────────────────────────────────

def query_vlm(
    image_path: str,
    system_prompt: str,
    user_prompt: str,
    model: str,
    backend: ModelBackend | None = None,
    max_size: int = DEFAULT_MAX_SIZE,
    detail: str | None = None,
) -> dict:
    """Send an image to the configured VLM backend and get structured JSON back.

    The image is downscaled to max_size first. The returned observation carries
    the sent image size and the backend's token usage under a reserved key that
    the runner moves to ``model_input``.
    """
    backend = backend or get_provider()
    try:
        with tempfile.TemporaryDirectory() as work_dir:
            send_path, image = prepare_image(image_path, max_size, work_dir)
            output, reported = backend.query(send_path, system_prompt, user_prompt, model, detail=detail)
        return {**output, _SENT_KEY: {"image": image, "usage": reported}}
    except Exception as e:
        return {"error": str(e)}


def find_keyframe(keyframe_dir: str, scene_idx: int) -> str | None:
    """Find keyframe file for a scene. Tries common naming patterns."""
    for pattern in [
        f"scene_{scene_idx:02d}_key.png",
        f"frame_{scene_idx:02d}.png",
        f"scene_{scene_idx:03d}_key.png",
        f"frame_{scene_idx:03d}.png",
    ]:
        path = Path(keyframe_dir) / pattern
        if path.exists():
            return str(path)
    return None


# ── Core Runner ─────────────────────────────────────────────────

def run_inspection(
    prompt: dict,
    scenes_path: str,
    keyframe_dir: str,
    model: str,
    max_size: int = DEFAULT_MAX_SIZE,
    detail: str | None = None,
) -> dict:
    """Run a prompt pack against all scenes. Returns structured JSON output."""
    with open(scenes_path) as f:
        scenes_data = json.load(f)
    scenes = scenes_data.get("scenes", [])
    backend = get_provider()

    if not scenes:
        return {
            "task": prompt["name"],
            "model": model,
            "backend": backend.name,
            "sensor_class": "probabilistic",
            "prompt_version": prompt["version"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "scenes": [],
        }

    print(f"vlm: {prompt['name']} model={model} scenes={len(scenes)}", file=sys.stderr)

    results = []
    model_inputs: list[dict] = []
    for scene in scenes:
        idx = scene["idx"]
        keyframe = find_keyframe(keyframe_dir, idx)

        if not keyframe:
            print(f"  scene {idx}: no keyframe, skipping", file=sys.stderr)
            results.append({"scene_idx": idx, "error": "no keyframe"})
            continue

        print(f"  scene {idx}: {Path(keyframe).name} ...", end="", file=sys.stderr, flush=True)
        response = query_vlm(
            keyframe, prompt["system"], prompt["prompt"], model, backend,
            max_size=max_size, detail=detail,
        )
        model_input = take_model_input(response)
        if model_input:
            response["model_input"] = model_input
            model_inputs.append(model_input)
        response["scene_idx"] = idx

        if "error" not in response:
            print(" ok", file=sys.stderr)
        else:
            print(f" error: {response['error'][:60]}", file=sys.stderr)

        results.append(response)

    return {
        "task": prompt["name"],
        "model": model,
        "backend": backend.name,
        "sensor_class": "probabilistic",
        "prompt_version": prompt["version"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "image_max_size": max_size,
        "image_detail": detail,
        "usage_totals": usage_totals(model_inputs),
        "scenes": results,
    }


def run_inspection_fused(
    prompts: list[dict],
    scenes_path: str,
    keyframe_dir: str,
    model: str,
    max_size: int = DEFAULT_MAX_SIZE,
    detail: str | None = None,
) -> dict:
    """Run N preset prompts against all scenes via a single fused VLM call per scene.

    Returns a dict keyed by task name; each value has the same shape as a
    single-task run_inspection result, so consumers can treat them
    interchangeably.
    """
    fused = fuse_prompts(prompts)
    task_names = fused["task_names"]
    created_at = datetime.now(timezone.utc).isoformat()

    with open(scenes_path) as f:
        scenes_data = json.load(f)
    scenes = scenes_data.get("scenes", [])
    backend = get_provider()

    if not scenes:
        return {
            n: {"task": n, "model": model, "backend": backend.name, "scenes": []}
            for n in task_names
        }

    print(f"vlm[fused]: {','.join(task_names)} model={model} scenes={len(scenes)}", file=sys.stderr)

    per_task_scenes: dict[str, list[dict]] = {n: [] for n in task_names}
    model_inputs: list[dict] = []

    for scene in scenes:
        idx = scene["idx"]
        keyframe = find_keyframe(keyframe_dir, idx)

        if not keyframe:
            print(f"  scene {idx}: no keyframe, skipping", file=sys.stderr)
            for n in task_names:
                per_task_scenes[n].append({"scene_idx": idx, "error": "no keyframe"})
            continue

        print(f"  scene {idx}: {Path(keyframe).name} ...", end="", file=sys.stderr, flush=True)
        raw = query_vlm(
            keyframe, fused["system"], fused["prompt"], model, backend, max_size=max_size, detail=detail
        )
        model_input = take_model_input(raw)
        if model_input:
            model_inputs.append(model_input)
        split = split_fused_response(raw, task_names)

        any_error = any("error" in v for v in split.values())
        if not any_error:
            print(" ok", file=sys.stderr)
        else:
            errors = [n for n, v in split.items() if "error" in v]
            print(f" partial: {','.join(errors)} failed", file=sys.stderr)

        for n in task_names:
            entry = dict(split[n])
            if model_input:
                # One call served every task; the same record appears under each.
                entry["model_input"] = model_input
            entry["scene_idx"] = idx
            per_task_scenes[n].append(entry)

    out: dict[str, dict] = {}
    for p in prompts:
        n = p["name"]
        out[n] = {
            "task": n,
            "model": model,
            "backend": backend.name,
            "sensor_class": "probabilistic",
            "prompt_version": p["version"],
            "created_at": created_at,
            "fusion_call": True,
            "scenes": per_task_scenes[n],
        }
    out["_fusion"] = {
        "task_names": task_names,
        "fused_prompt_version": fused["version"],
        "scene_count": len(scenes),
        "model": model,
        "backend": backend.name,
        "created_at": created_at,
        "image_max_size": max_size,
        "image_detail": detail,
        "usage_totals": usage_totals(model_inputs),
    }
    return out


def _load_preset_by_name(name: str) -> dict:
    path = PRESETS_DIR / name / "prompt.md"
    if not path.exists():
        available = [d.name for d in PRESETS_DIR.iterdir() if (d / "prompt.md").exists()]
        raise SystemExit(f"Unknown preset: {name}. Available: {', '.join(available)}")
    return load_prompt(path)


# ── CLI ─────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="VLM inference engine for video-perception",
        epilog="Presets are registered, reusable capability prompt packs. "
               "Pass multiple presets comma-separated (e.g. a,b) to fuse them into a single VLM call per scene."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--preset", help="Built-in preset name, or comma-separated list to fuse")
    group.add_argument("--list-presets", action="store_true", help="List built-in presets")
    group.add_argument(
        "--calibrate", action="store_true",
        help="Measure how the model bills images and save the cheapest setting that reads small text",
    )

    parser.add_argument("--scenes", help="Path to scenes.json")
    parser.add_argument("--keyframe-dir", help="Directory with keyframe PNGs")
    parser.add_argument("--model", default=None, help=f"Override model (default: {DEFAULT_MODEL})")
    parser.add_argument(
        "--max-size",
        type=int,
        default=None,
        help=f"Longest image edge sent to the model, never upscaled; 0 sends the original "
             f"(default: ${MAX_SIZE_ENV}, else the calibrated profile, else {DEFAULT_MAX_SIZE})",
    )
    parser.add_argument(
        "--detail",
        default=None,
        help=f"Backend image detail setting, e.g. low or high (default: ${DETAIL_ENV}, "
             "else the calibrated profile, else the backend default)",
    )
    args = parser.parse_args()

    if args.list_presets:
        for d in sorted(PRESETS_DIR.iterdir()):
            if (d / "prompt.md").exists():
                p = load_prompt(d / "prompt.md")
                print(f"  {d.name:<20} v{p['version']}  model={p.get('model') or DEFAULT_MODEL}", file=sys.stderr)
        return

    backend = os.environ.get("VIDEO_PERCEPTION_VLM_BACKEND", "ollama")
    backend_default = {
        "ollama": "gemma4",
        "gemini": "gemini-2.5-flash",
    }.get(backend, DEFAULT_MODEL)
    env_model = os.environ.get("VIDEO_PERCEPTION_VLM_MODEL") or os.environ.get("OLLAMA_MODEL")

    if args.calibrate:
        model = args.model or env_model or backend_default
        try:
            profile = calibrate.calibrate(get_provider(backend), model)
        except calibrate.CalibrationError as e:
            raise SystemExit(f"calibration incomplete, no profile written: {e}")
        path = calibrate.profile_path(backend, model)
        calibrate.save_profile(profile, path)
        print(f"saved {path}", file=sys.stderr)
        print(json.dumps(profile, indent=2))
        if profile["choice"] is None:
            print("warning: no setting read every probe; runs keep the default size and detail",
                  file=sys.stderr)
        return

    if not args.preset:
        parser.error("--preset is required")

    if not args.scenes or not args.keyframe_dir:
        parser.error("--scenes and --keyframe-dir are required")

    def image_settings(model: str) -> tuple[int, str | None, str | None]:
        """Size and detail from the flags or environment; else the calibrated profile; else defaults."""
        size = args.max_size if args.max_size is not None else os.environ.get(MAX_SIZE_ENV)
        detail = args.detail or os.environ.get(DETAIL_ENV) or None
        profile = None
        if size is None and detail is None:
            choice, path = calibrate.load_choice(backend, model)
            if choice:
                size, detail, profile = choice["max_size"], choice["detail"], str(path)
        try:
            size = validate_max_size(int(size) if size is not None else DEFAULT_MAX_SIZE)
        except ValueError as e:
            parser.error(f"--max-size / ${MAX_SIZE_ENV}: {e}")
        return size, detail, profile

    if args.preset and "," in args.preset:
        names = [n.strip() for n in args.preset.split(",") if n.strip()]
        if len(names) < 2:
            parser.error("--preset list needs at least 2 presets when comma-separated")
        prompts = [_load_preset_by_name(n) for n in names]
        model = args.model or env_model or backend_default
        max_size, detail, profile = image_settings(model)
        output = run_inspection_fused(prompts, args.scenes, args.keyframe_dir, model, max_size, detail)
        output["_fusion"]["cost_profile"] = profile
        ensure_inspection_succeeded(output)
        print(json.dumps(output, indent=2))
        return

    prompt = _load_preset_by_name(args.preset)

    model = args.model or prompt.get("model") or env_model or backend_default
    max_size, detail, profile = image_settings(model)
    output = run_inspection(prompt, args.scenes, args.keyframe_dir, model, max_size, detail)
    output["cost_profile"] = profile
    ensure_inspection_succeeded(output)
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
