"""Tests for what the engine sends to a model: image size and token usage."""

from __future__ import annotations

import io
import json
import shutil
import subprocess

import pytest

from vlm_engine import main as vlm_main
from vlm_engine import providers
from vlm_engine.main import (
    prepare_image,
    query_vlm,
    run_inspection,
    run_inspection_fused,
    usage_totals,
    validate_max_size,
)

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="FFmpeg not installed",
)


def _png(path, width, height):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"color=c=gray:s={width}x{height}", "-frames:v", "1", str(path)],
        check=True,
    )
    return str(path)


class FakeBackend:
    name = "fake"
    detail_levels = ("low",)

    def __init__(self, reported=None):
        self.sent = []
        self.details = []
        self.reported = reported or providers.usage(100, 10)

    def query(self, image_path, system_prompt, user_prompt, model, detail=None):
        self.sent.append(image_path)
        self.details.append(detail)
        return {"ok": True}, self.reported


# ── image size ─────────────────────────────────────────────────


@needs_ffmpeg
def test_large_image_is_downscaled_preserving_aspect(tmp_path):
    src = _png(tmp_path / "key.png", 1920, 1080)
    send_path, image = prepare_image(src, 960, str(tmp_path))
    assert send_path != src
    assert image == {"source_width": 1920, "source_height": 1080,
                     "sent_width": 960, "sent_height": 540}


@needs_ffmpeg
def test_small_image_is_sent_unchanged(tmp_path):
    src = _png(tmp_path / "key.png", 640, 360)
    send_path, image = prepare_image(src, 960, str(tmp_path))
    assert send_path == src
    assert (image["sent_width"], image["sent_height"]) == (640, 360)


@needs_ffmpeg
def test_zero_max_size_sends_the_original(tmp_path):
    src = _png(tmp_path / "key.png", 1920, 1080)
    send_path, image = prepare_image(src, 0, str(tmp_path))
    assert send_path == src
    assert image["sent_width"] == 1920


@pytest.mark.parametrize("value", [-1, 1, 31, 4097])
def test_invalid_max_size_is_rejected(value):
    with pytest.raises(ValueError):
        validate_max_size(value)


# ── usage ──────────────────────────────────────────────────────


@needs_ffmpeg
def test_query_records_sent_size_and_usage(tmp_path):
    src = _png(tmp_path / "key.png", 1280, 720)
    backend = FakeBackend()
    out = query_vlm(src, "s", "p", "m", backend, max_size=640)
    assert out["ok"] is True
    record = out["_model_input"]
    assert record["image"]["sent_width"] == 640
    assert record["usage"] == {"input_tokens": 100, "output_tokens": 10}


def test_unreadable_image_is_an_error_not_a_silent_send(tmp_path):
    bad = tmp_path / "key.png"
    bad.write_bytes(b"not an image")
    backend = FakeBackend()
    out = query_vlm(str(bad), "s", "p", "m", backend)
    assert "error" in out
    assert backend.sent == []


def test_totals_are_unknown_when_any_call_did_not_report():
    full = {"usage": providers.usage(100, 10)}
    partial = {"usage": providers.usage(None, None)}
    assert usage_totals([full, full]) == {"calls": 2, "input_tokens": 200, "output_tokens": 20}
    assert usage_totals([full, partial])["input_tokens"] is None
    assert usage_totals([]) == {"calls": 0, "input_tokens": None, "output_tokens": None}


def _scenes(tmp_path, n):
    path = tmp_path / "scenes.json"
    path.write_text(json.dumps({"scenes": [{"idx": i} for i in range(n)]}))
    return str(path)


def _fake_query(*_args, **_kw):
    return {"a": {"ok": True}, "b": {"ok": True}, "ok": True,
            "_model_input": {"image": {"sent_width": 960}, "usage": providers.usage(300, 20)}}


def test_single_run_moves_record_to_scene_and_sums_usage(tmp_path, monkeypatch):
    kdir = tmp_path / "stats"
    kdir.mkdir()
    for i in range(2):
        (kdir / f"scene_{i:02d}_key.png").write_bytes(b"x")
    monkeypatch.setattr(vlm_main, "query_vlm", _fake_query)
    monkeypatch.setattr(vlm_main, "get_provider", lambda: FakeBackend())
    prompt = {"name": "a", "system": "", "prompt": "", "version": "1"}
    out = run_inspection(prompt, _scenes(tmp_path, 2), str(kdir), "m", max_size=960)
    assert "_model_input" not in out["scenes"][0]
    assert out["scenes"][0]["model_input"]["usage"]["input_tokens"] == 300
    assert out["usage_totals"] == {"calls": 2, "input_tokens": 600, "output_tokens": 40}
    assert out["image_max_size"] == 960


def test_fused_run_counts_each_call_once(tmp_path, monkeypatch):
    kdir = tmp_path / "stats"
    kdir.mkdir()
    (kdir / "scene_00_key.png").write_bytes(b"x")
    monkeypatch.setattr(vlm_main, "query_vlm", _fake_query)
    monkeypatch.setattr(vlm_main, "get_provider", lambda: FakeBackend())
    prompts = [{"name": n, "system": "", "prompt": "", "version": "1", "model": None} for n in "ab"]
    out = run_inspection_fused(prompts, _scenes(tmp_path, 1), str(kdir), "m")
    assert out["_fusion"]["usage_totals"]["input_tokens"] == 300
    assert out["a"]["scenes"][0]["model_input"] == out["b"]["scenes"][0]["model_input"]


# ── provider parsing ───────────────────────────────────────────


class _Response(io.BytesIO):
    pass


def _serve(monkeypatch, body):
    monkeypatch.setattr(providers.urllib.request, "urlopen",
                        lambda *_a, **_kw: _Response(json.dumps(body).encode()))


def test_openai_compatible_usage_is_read(tmp_path, monkeypatch):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    _serve(monkeypatch, {"choices": [{"message": {"content": '{"ok": true}'}}],
                         "usage": {"prompt_tokens": 612, "completion_tokens": 9}})
    provider = providers.OpenAICompatibleProvider({"base_url": "https://example.com/v1"})
    assert provider.query(str(img), "", "p", "m") == ({"ok": True}, providers.usage(612, 9))


def test_gemini_usage_is_read(tmp_path, monkeypatch):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    _serve(monkeypatch, {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                         "usageMetadata": {"promptTokenCount": 270, "candidatesTokenCount": 7}})
    assert providers.GeminiProvider().query(str(img), "", "p", "m") == (
        {"ok": True}, providers.usage(270, 7))


def test_ollama_usage_is_read_and_missing_counts_stay_unknown(tmp_path, monkeypatch):
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    _serve(monkeypatch, {"message": {"content": '{"ok": true}'}, "prompt_eval_count": 1200})
    assert providers.OllamaProvider().query(str(img), "", "p", "m") == (
        {"ok": True}, providers.usage(1200, None))
