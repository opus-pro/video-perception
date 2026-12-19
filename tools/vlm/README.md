# video-perception-vlm

Model-backed capability runner for Video Perception. It executes registered, consumer-agnostic prompt packs and records backend/model provenance.

```bash
video-perception-vlm --preset scene-description \
  --scenes observation/signals/scenes.json \
  --keyframe-dir observation/assets/keyframes

video-perception-vlm --preset gibberish-text,scene-description \
  --scenes observation/signals/scenes.json \
  --keyframe-dir observation/assets/keyframes
```

List registered prompt packs with `video-perception-vlm --list-presets`.

## Model backends

Ollama is the local default:

```bash
VIDEO_PERCEPTION_VLM_BACKEND=ollama OLLAMA_MODEL=gemma4 video-perception-vlm ...
```

Gemini is an explicit remote route owned by the user:

```bash
VIDEO_PERCEPTION_VLM_BACKEND=gemini \
VIDEO_PERCEPTION_VLM_MODEL=gemini-2.5-flash \
GEMINI_API_KEY=your_key \
video-perception-vlm ...
```

## What is sent

Each keyframe is downscaled so its longest edge is at most 960 pixels before it
is sent; smaller images are sent unchanged and nothing is upscaled. Image token
cost grows with pixel count, so this keeps a 1080p or 4K keyframe from costing
several times a 960-pixel one. Set `--max-size` or
`VIDEO_PERCEPTION_VLM_MAX_SIZE` to change the edge; `0` sends the original,
which a small-text question may need.

Each scene result carries `model_input` with the source and sent image size and
the token usage the backend reported (`input_tokens`, `output_tokens`; `null`
when the backend does not report it). `usage_totals` sums the calls of a run,
or of the fused call in `_fusion`, and is `null` unless every call reported a
count.

The CLI exits non-zero when a provider fails, a keyframe is missing, or any scene result contains an error. This prevents a failed model call from appearing as a successful Video Perception capability.

## Tests

```bash
python -m pytest tests -v
```

Tests mock inference; no network or model is required.
