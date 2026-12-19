"""Tests for image cost calibration and the profile the runner applies."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys

import pytest

from vlm_engine import calibrate, providers
from vlm_engine import main as vlm_main
from vlm_engine.main import image_size

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg not installed",
)


def m(detail, width, tokens, read):
    return {"detail": detail, "width": width, "input_tokens": tokens, "answers": [], "read": read}


def test_probes_ship_with_their_codes():
    probes = calibrate.load_probes()
    assert len(probes) >= 2
    for p in probes:
        assert os.path.isfile(p["path"]) and calibrate._normalise(p["code"])


def test_an_answer_may_repeat_the_label():
    assert calibrate._read("Ref KD4-7RW", "KD4-7RW")
    assert calibrate._read("kd47rw", "KD4-7RW")
    assert not calibrate._read("KD4-7RV", "KD4-7RW")
    assert not calibrate._read(None, "KD4-7RW")


def test_flat_cost_across_sizes_is_per_image():
    ms = [m(None, 480, 1145, False), m(None, 960, 1145, True), m(None, 1920, 1145, True)]
    assert calibrate.billing(ms, None) == "per-image"


def test_billing_is_measured_per_detail():
    ms = [m(None, 480, 1389, True), m(None, 1920, 1389, True),
          m("low", 480, 159, False), m("low", 1920, 1289, True)]
    assert calibrate.billing(ms, None) == "per-image"
    assert calibrate.billing(ms, "low") == "per-area"


def test_billing_is_unknown_without_counts():
    assert calibrate.billing([m(None, 480, None, True), m(None, 1920, None, True)], None) == "unknown"


def test_choice_is_the_cheapest_setting_that_reads_at_every_larger_size():
    ms = [m(None, 480, 200, False), m(None, 960, 650, True), m(None, 1920, 2500, True),
          m("low", 480, 180, False), m("low", 960, 190, True), m("low", 1920, 190, False)]
    # low/960 read once but low/1920 did not: a lucky answer, not a reliable setting.
    assert calibrate.choose(ms) == {"detail": None, "max_size": 960, "input_tokens": 650}


def test_per_image_choice_sends_the_original_and_ties_go_to_the_larger_image():
    ms = [m(None, 480, 1145, False), m(None, 1920, 1145, True),
          m("low", 480, 300, True), m("low", 960, 300, True), m("low", 1920, 300, True)]
    assert calibrate.choose(ms) == {"detail": "low", "max_size": 0, "input_tokens": 300}


def test_a_per_area_detail_keeps_the_probe_width():
    ms = [m(None, 480, 1389, False), m(None, 960, 1389, False), m(None, 1920, 1389, True),
          m("low", 480, 159, False), m("low", 960, 392, False), m("low", 1920, 1289, True)]
    assert calibrate.choose(ms) == {"detail": "low", "max_size": 1920, "input_tokens": 1289}


def test_nothing_read_keeps_the_defaults():
    assert calibrate.choose([m(None, 480, 200, False), m(None, 1920, 2500, False)]) is None


class AreaBackend:
    """Bills by area and reads the codes from 960 pixels wide up; 'low' is cheap and cannot read."""

    name = "fake"
    detail_levels = ("low",)

    def __init__(self, fail=False):
        self.fail = fail
        self.codes = {p["path"]: p["code"] for p in calibrate.load_probes()}

    def query(self, image_path, system_prompt, user_prompt, model, detail=None):
        if self.fail:
            raise RuntimeError("HTTP 500: upstream")
        width, height = image_size(image_path)
        if detail == "low":
            return {"code": None}, providers.usage(100, 5)
        code = next((c for p, c in self.codes.items() if os.path.basename(p)[:-4] in image_path), None)
        return ({"code": "Ref " + code if width >= 960 and code else "??"},
                providers.usage(width * height // 750, 5))


@needs_ffmpeg
def test_calibrate_measures_every_setting_and_picks_960():
    profile = calibrate.calibrate(AreaBackend(), "fake-model")
    assert profile["billing"] == {"default": "per-area", "low": "per-image"}
    assert [(x["detail"], x["width"]) for x in profile["measurements"]] == [
        (None, 480), (None, 960), (None, 1920), ("low", 480), ("low", 960), ("low", 1920)]
    assert profile["choice"] == {"detail": None, "max_size": 960, "input_tokens": 691}


@needs_ffmpeg
def test_failed_requests_leave_no_profile():
    with pytest.raises(calibrate.CalibrationError, match="HTTP 500"):
        calibrate.calibrate(AreaBackend(fail=True), "fake-model")


def test_profile_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv(calibrate.PROFILE_DIR_ENV, str(tmp_path))
    path = calibrate.profile_path("user.gw", "vendor/model:1")
    assert path.parent == tmp_path and "/" not in path.name[:-5].replace("--", "")
    calibrate.save_profile({"choice": {"detail": "low", "max_size": 0}}, path)
    assert calibrate.load_choice("user.gw", "vendor/model:1") == ({"detail": "low", "max_size": 0}, path)
    assert calibrate.load_choice("user.gw", "other")[0] is None


# ── the runner applies the profile ──────────────────────────────


def run_main(monkeypatch, tmp_path, *flags):
    seen = {}

    def fake_run(prompt, scenes, keyframes, model, max_size, detail):
        seen.update(model=model, max_size=max_size, detail=detail)
        return {"task": "t", "scenes": []}

    monkeypatch.setattr(vlm_main, "run_inspection", fake_run)
    monkeypatch.setattr(sys, "argv", ["video-perception-vlm", "--preset", "scene-description",
                                      "--scenes", "s.json", "--keyframe-dir", "k", "--model", "m1", *flags])
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    vlm_main.main()
    seen["output"] = json.loads(sys.stdout.getvalue())
    return seen


def test_runner_uses_the_profile_when_nothing_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv(calibrate.PROFILE_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("VIDEO_PERCEPTION_VLM_BACKEND", "gemini")
    for env in (vlm_main.MAX_SIZE_ENV, vlm_main.DETAIL_ENV):
        monkeypatch.delenv(env, raising=False)
    path = calibrate.profile_path("gemini", "m1")
    calibrate.save_profile({"choice": {"detail": "low", "max_size": 0}}, path)
    seen = run_main(monkeypatch, tmp_path)
    assert (seen["max_size"], seen["detail"]) == (0, "low")
    assert seen["output"]["cost_profile"] == str(path)


def test_explicit_settings_override_the_profile(monkeypatch, tmp_path):
    monkeypatch.setenv(calibrate.PROFILE_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("VIDEO_PERCEPTION_VLM_BACKEND", "gemini")
    monkeypatch.delenv(vlm_main.DETAIL_ENV, raising=False)
    monkeypatch.delenv(vlm_main.MAX_SIZE_ENV, raising=False)
    calibrate.save_profile({"choice": {"detail": "low", "max_size": 0}}, calibrate.profile_path("gemini", "m1"))
    seen = run_main(monkeypatch, tmp_path, "--max-size", "480")
    assert (seen["max_size"], seen["detail"]) == (480, None)
    assert seen["output"]["cost_profile"] is None


def test_without_a_profile_the_defaults_apply(monkeypatch, tmp_path):
    monkeypatch.setenv(calibrate.PROFILE_DIR_ENV, str(tmp_path))
    monkeypatch.delenv(vlm_main.DETAIL_ENV, raising=False)
    monkeypatch.delenv(vlm_main.MAX_SIZE_ENV, raising=False)
    seen = run_main(monkeypatch, tmp_path)
    assert (seen["max_size"], seen["detail"]) == (vlm_main.DEFAULT_MAX_SIZE, None)


# ── providers send the detail setting ───────────────────────────


class Captured:
    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()


def capture(monkeypatch, body):
    sent = {}

    def fake_urlopen(req, timeout=None):
        sent.update(url=req.full_url, headers=dict(req.header_items()), payload=json.loads(req.data))
        return Captured(body)

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    return sent


def test_gemini_sends_media_resolution_to_the_configured_base(monkeypatch, tmp_path):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://gw.example/gemini/")
    sent = capture(monkeypatch, {"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                                 "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 1}})
    _, used = providers.GeminiProvider().query(str(img), "", "u", "g1", detail="low")
    assert sent["url"] == "https://gw.example/gemini/v1beta/models/g1:generateContent"
    assert "key=" not in sent["url"]
    assert sent["payload"]["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_LOW"
    assert used == {"input_tokens": 9, "output_tokens": 1}


def test_openai_compatible_sends_image_detail(monkeypatch, tmp_path):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    sent = capture(monkeypatch, {"choices": [{"message": {"content": "{}"}}], "usage": {}})
    providers.OpenAICompatibleProvider({"base_url": "https://gw.example/v1"}).query(
        str(img), "", "u", "m", detail="low")
    image = sent["payload"]["messages"][0]["content"][1]
    assert image["image_url"]["detail"] == "low"


def test_unsupported_detail_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="does not accept detail"):
        providers.OllamaProvider().query(str(tmp_path / "i.png"), "", "u", "m", detail="low")


def test_openai_compatible_can_leave_out_temperature_and_json_mode(monkeypatch, tmp_path):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    sent = capture(monkeypatch, {"choices": [{"message": {"content": "{}"}}], "usage": {}})
    providers.OpenAICompatibleProvider(
        {"base_url": "https://gw.example/v1", "temperature": None, "json_mode": False}
    ).query(str(img), "", "u", "m")
    assert "temperature" not in sent["payload"] and "response_format" not in sent["payload"]


def test_http_errors_carry_the_server_message(monkeypatch, tmp_path):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")

    def refuse(req, timeout=None):
        raise providers.urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                               io.BytesIO(b'{"error": "temperature unsupported"}'))

    monkeypatch.setattr(providers.urllib.request, "urlopen", refuse)
    with pytest.raises(RuntimeError, match="HTTP 400: .*temperature unsupported"):
        providers.OpenAICompatibleProvider({"base_url": "https://gw.example/v1"}).query(str(img), "", "u", "m")


@pytest.mark.parametrize("reply", [
    '{"code": "A"}',
    '```json\n{"code": "A"}\n```',
    'The code reads "A".\n\n```json\n{"code": "A"}\n```',
    'Sure: {"code": "A"} hope that helps',
])
def test_json_is_found_in_fenced_or_wrapped_replies(reply):
    assert providers._parse_json(reply) == {"code": "A"}


def test_media_type_follows_the_file():
    assert providers._mime("/x/probe-1.jpg") == "image/jpeg"
    assert providers._mime("/x/scene_00_key.png") == "image/png"
