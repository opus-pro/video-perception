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

`GOOGLE_GEMINI_BASE_URL`, as in Gemini CLI, sends Gemini requests to a
compatible gateway instead of Google. The key goes in the `x-goog-api-key`
header, not the URL.

An OpenAI-compatible endpoint is declared in `VIDEO_PERCEPTION_PROVIDER_CONFIG`.
Some models reject parts of the default request: reasoning models accept only
the default temperature, and some endpoints refuse `json_object` output. Set
`"temperature": null` or `"json_mode": false` in the runtime to leave those
fields out:

```bash
VIDEO_PERCEPTION_VLM_BACKEND=user.my-vision \
VIDEO_PERCEPTION_PROVIDER_CONFIG='{"id": "user.my-vision", "runtime": {"type": "openai-compatible",
  "base_url_env": "MY_VISION_URL", "credential_env": "MY_VISION_KEY", "temperature": null}}' \
video-perception-vlm ...
```

## What is sent

Each keyframe is downscaled so its longest edge is at most 960 pixels before it
is sent; smaller images are sent unchanged and nothing is upscaled. Set
`--max-size` or `VIDEO_PERCEPTION_VLM_MAX_SIZE` to change the edge; `0` sends
the original. `--detail` or `VIDEO_PERCEPTION_VLM_DETAIL` sets the backend's
image detail setting: Gemini `mediaResolution` (`low`, `medium`, `high`) or
OpenAI-compatible `detail` (`low`, `high`, `auto`). Ollama has none.

## Calibrate a model

Models bill images in different ways. Some charge by pixel area, so a smaller
image costs less; others charge a fixed amount per image, so downscaling saves
nothing and only loses detail. A detail setting can change the price and the
way it is billed. `--calibrate` measures this for the configured backend and
model:

```bash
VIDEO_PERCEPTION_VLM_BACKEND=gemini VIDEO_PERCEPTION_VLM_MODEL=gemini-helium \
video-perception-vlm --calibrate
```

It sends three probe frames (`src/vlm_engine/probes`: a short code in 22-point
type in a 1080p frame) at 480, 960, and 1920 pixels, with the backend's default
detail and with `low` where the backend has one: 18 requests. It records the
input tokens each setting cost and whether the model read all three codes,
then picks the cheapest setting that read them at its size and at every larger
size. When a larger image costs no more, the choice sends the original.

The profile is saved under `~/.cache/video-perception/vlm-profiles/`
(`VIDEO_PERCEPTION_VLM_PROFILE_DIR` changes the folder). Later runs with the
same backend and model use its size and detail when neither `--max-size` nor
`--detail` (or their environment variables) is set, and record the profile path
in `cost_profile`. A failed request writes no profile; when no setting reads
every probe, the profile has no choice and runs keep the defaults.

The probes check one thing: small text. A task that needs finer detail than
22-point text in a 1080p frame may still need a larger image or a crop.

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
