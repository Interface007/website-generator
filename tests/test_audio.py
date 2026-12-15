"""Tests for the Piper TTS audio module. Piper itself is mocked (no real
executable / voice models needed); WAV files are created with the stdlib so
duration probing is exercised for real."""

import json
import wave
from pathlib import Path

import imageio_ffmpeg

from sitegen.audio import (
    AudioItem,
    AzureSpeechProvider,
    AzureSpeechSdkProvider,
    PiperProvider,
    generate_article_audio,
    markdown_to_speech_text,
    wav_duration_seconds,
)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _write_wav(path: Path, seconds: float = 1.0, rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * frames)


class FakeProvider:
    """Duck-typed TTS provider that writes a real short WAV."""

    name = "fake"

    def __init__(self, voices, fail_langs=(), seconds=2.0):
        self.voices = voices
        self.fail_langs = set(fail_langs)
        self.seconds = seconds
        self.synth_calls = []

    def available(self):
        return True

    def voice_problem(self, lang):
        return None if lang in self.voices else f"no voice for '{lang}'"

    def voice_id(self, lang):
        return self.voices.get(lang, "")

    def synthesize_wav(self, text, lang, wav_path):
        if lang in self.fail_langs:
            return False
        self.synth_calls.append(wav_path.stem)
        _write_wav(wav_path, self.seconds)
        return True


class TestSpeechText:
    def test_title_prepended_and_markup_stripped(self):
        body = (
            "# Heading One\n\n"
            "Some **bold** and *italic* and `code` text with a "
            "[link](https://x.y).\n\n"
            "```\ncode block\n```\n\n"
            "- item one\n- item two\n\n"
            "> a quote\n\n"
            "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
            "An equation $x^2$ inline.\n"
        )
        out = markdown_to_speech_text("My Title", body)
        assert out.startswith("My Title.\n\n")
        assert "Heading One." in out
        assert "**" not in out and "`" not in out
        assert "code block" not in out          # fenced code dropped
        assert "link" in out and "https://x.y" not in out
        assert "item one" in out
        assert "a quote" in out
        assert "| a |" not in out               # table row dropped
        assert "x^2" in out and "$" not in out

    def test_pipes_removed_for_mai_voices(self):
        # MAI-Voice-2 rejects any request containing "|" (invalid_request).
        body = (
            "Center for Astrophysics | Harvard.\n\n"
            "Es gilt h = H(a || b).\n\n"
            "Ein Zustand $|\\psi\\rangle$ und\n\n"
            "$$|S| \\leq 2\\sqrt{2} \\approx 2{,}828$$\n"
        )
        out = markdown_to_speech_text("T", body)
        assert "|" not in out
        assert "Center for Astrophysics Harvard." in out
        assert "H(a b)" in out
        assert "Zustand psi und" in out
        assert "S ≤ 2√2 ≈ 2,828" in out
        assert "$" not in out and "\\" not in out

    def test_empty_body(self):
        assert markdown_to_speech_text("Title", "") == "Title."

    def test_wav_duration(self, tmp_path):
        _write_wav(tmp_path / "a.wav", seconds=1.5)
        assert abs(wav_duration_seconds(tmp_path / "a.wav") - 1.5) < 0.01


class TestGenerateAudio:
    def _items(self):
        return [
            AudioItem(slug="article-de", lang="de", text="Hallo Welt."),
            AudioItem(slug="article-en", lang="en", text="Hello world."),
        ]

    def test_wav_generation_and_results(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"}, seconds=2.0)
        res = generate_article_audio(
            self._items(), audio_dir=tmp_path / "audio", url_prefix="/audio",
            provider=provider, fmt="wav", log=lambda m: None,
        )
        assert set(res) == {"article-de", "article-en"}
        assert res["article-de"].url == "/audio/article-de.wav"
        assert res["article-de"].duration_sec == 2
        assert (tmp_path / "audio" / "article-de.wav").is_file()
        assert (tmp_path / "audio" / "audio-index.json").is_file()

    def test_cache_reuse_skips_regeneration(self, tmp_path):
        items = self._items()
        p1 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", log=lambda m: None)
        assert len(p1.synth_calls) == 2
        p2 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        res = generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=p2, fmt="wav", log=lambda m: None)
        assert p2.synth_calls == []              # everything reused from cache
        assert res["article-de"].duration_sec == 2

    def test_changed_text_regenerates(self, tmp_path):
        p1 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", log=lambda m: None)
        changed = [AudioItem("article-de", "de", "Anderer Text."),
                   AudioItem("article-en", "en", "Hello world.")]
        p2 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(changed, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p2, fmt="wav", log=lambda m: None)
        assert p2.synth_calls == ["article-de"]  # only the changed one

    def test_switching_provider_regenerates(self, tmp_path):
        p1 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        p1.name = "piper"
        generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", log=lambda m: None)
        p2 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        p2.name = "azure"
        generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p2, fmt="wav", log=lambda m: None)
        assert p2.synth_calls == ["article-de", "article-en"]   # hash includes provider name

    def test_missing_voice_is_skipped(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx"})   # no en voice
        res = generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=provider, fmt="wav", log=lambda m: None)
        assert set(res) == {"article-de"}

    def test_synthesis_failure_is_skipped(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"}, fail_langs={"en"})
        res = generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=provider, fmt="wav", log=lambda m: None)
        assert set(res) == {"article-de"}

    def test_mp3_with_real_ffmpeg(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        res = generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=provider, ffmpeg_exe=FFMPEG, fmt="mp3",
                                     log=lambda m: None)
        assert res["article-de"].url.endswith(".mp3")
        assert (tmp_path / "a" / "article-de.mp3").is_file()
        assert not (tmp_path / "a" / "article-de.wav").exists()   # wav cleaned up

    def test_mp3_falls_back_to_wav_without_ffmpeg(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        res = generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=provider, ffmpeg_exe=None, fmt="mp3",
                                     log=lambda m: None)
        assert res["article-de"].url.endswith(".wav")

    def test_failed_mp3_conversion_does_not_cache_stale_mp3(self, tmp_path):
        audio_dir = tmp_path / "a"
        items = [AudioItem("article-de", "de", "Alter Text.")]
        generate_article_audio(items, audio_dir=audio_dir, url_prefix="/audio",
                               provider=FakeProvider({"de": "de.onnx"}), ffmpeg_exe=FFMPEG,
                               fmt="mp3", log=lambda m: None)
        assert (audio_dir / "article-de.mp3").is_file()

        # Article changes while ffmpeg cannot start -> WAV fallback.
        changed = [AudioItem("article-de", "de", "Neuer Text.")]
        res = generate_article_audio(changed, audio_dir=audio_dir, url_prefix="/audio",
                                     provider=FakeProvider({"de": "de.onnx"}),
                                     ffmpeg_exe=str(tmp_path / "missing-ffmpeg.exe"),
                                     fmt="mp3", log=lambda m: None)
        assert res["article-de"].url == "/audio/article-de.wav"
        assert not (audio_dir / "article-de.mp3").exists()   # stale MP3 removed

        # ffmpeg restored -> the new text is synthesized again as MP3.
        p3 = FakeProvider({"de": "de.onnx"})
        res = generate_article_audio(changed, audio_dir=audio_dir, url_prefix="/audio",
                                     provider=p3, ffmpeg_exe=FFMPEG, fmt="mp3",
                                     log=lambda m: None)
        assert p3.synth_calls == ["article-de"]
        assert res["article-de"].url == "/audio/article-de.mp3"
        assert (audio_dir / "article-de.mp3").is_file()
        assert not (audio_dir / "article-de.wav").exists()   # fallback WAV cleaned up

    def test_orphans_pruned(self, tmp_path):
        audio_dir = tmp_path / "a"
        audio_dir.mkdir()
        (audio_dir / "old-article.mp3").write_bytes(b"stale")
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(self._items(), audio_dir=audio_dir, url_prefix="/audio",
                               provider=provider, fmt="wav", log=lambda m: None)
        assert not (audio_dir / "old-article.mp3").exists()       # pruned
        assert (audio_dir / "article-de.wav").is_file()

    def test_skip_slugs_neither_generated_nor_reused(self, tmp_path):
        audio_dir = tmp_path / "a"
        p1 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(self._items(), audio_dir=audio_dir, url_prefix="/audio",
                               provider=p1, fmt="wav", log=lambda m: None)
        assert (audio_dir / "article-de.wav").is_file()

        logs = []
        p2 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        res = generate_article_audio(self._items(), audio_dir=audio_dir, url_prefix="/audio",
                                     provider=p2, fmt="wav", skip_slugs=["article-de"],
                                     log=logs.append)
        assert set(res) == {"article-en"}
        assert p2.synth_calls == []
        assert not (audio_dir / "article-de.wav").exists()       # stale file pruned
        index = json.loads((audio_dir / "audio-index.json").read_text(encoding="utf-8"))
        assert "article-de" not in index
        assert any("1 excluded (skip_slugs)" in m for m in logs)

    def _many_items(self, n):
        return [AudioItem(slug=f"article-{i}", lang="de", text=f"Text {i}.") for i in range(n)]

    def test_batch_size_caps_new_syntheses(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx"})
        res = generate_article_audio(
            self._many_items(5), audio_dir=tmp_path / "a", url_prefix="/audio",
            provider=provider, fmt="wav", batch_size=2, log=lambda m: None,
        )
        # Only two files synthesized this run; the rest deferred.
        assert len(provider.synth_calls) == 2
        assert set(res) == {"article-0", "article-1"}

    def test_batch_size_resumes_across_runs(self, tmp_path):
        items = self._many_items(5)
        p1 = FakeProvider({"de": "de.onnx"})
        generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", batch_size=2, log=lambda m: None)
        assert p1.synth_calls == ["article-0", "article-1"]
        # Second run reuses the two cached files (free) and generates two more.
        p2 = FakeProvider({"de": "de.onnx"})
        res = generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                                     provider=p2, fmt="wav", batch_size=2, log=lambda m: None)
        assert p2.synth_calls == ["article-2", "article-3"]
        assert set(res) == {f"article-{i}" for i in range(4)}   # cached + new, deferred one absent

    def test_batch_size_deferred_files_not_pruned(self, tmp_path):
        items = self._many_items(5)
        p1 = FakeProvider({"de": "de.onnx"})
        generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", batch_size=2, log=lambda m: None)
        # The two generated files survive a capped run (they are still current articles).
        assert (tmp_path / "a" / "article-0.wav").is_file()
        assert (tmp_path / "a" / "article-1.wav").is_file()

    def test_batch_size_reports_deferred(self, tmp_path):
        msgs: list[str] = []
        provider = FakeProvider({"de": "de.onnx"})
        generate_article_audio(self._many_items(5), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=provider, fmt="wav", batch_size=2, log=msgs.append)
        assert any("3 deferred" in m and "batch_size=2" in m for m in msgs)

    def test_no_batch_size_generates_all(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx"})
        res = generate_article_audio(
            self._many_items(5), audio_dir=tmp_path / "a", url_prefix="/audio",
            provider=provider, fmt="wav", log=lambda m: None,
        )
        assert len(provider.synth_calls) == 5
        assert len(res) == 5

    def test_progress_logging_name_then_ok_or_failed(self, tmp_path):
        # STORY 2026-07-15-003: article name before synthesis, then ok/failed.
        msgs: list[str] = []
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"}, fail_langs={"en"})
        generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=provider, fmt="wav", log=msgs.append)
        i_de = next(i for i, m in enumerate(msgs) if m.startswith("Audio: article-de ("))
        assert msgs[i_de + 1].startswith("Audio: article-de ok")
        i_en = next(i for i, m in enumerate(msgs) if m.startswith("Audio: article-en ("))
        assert msgs[i_en + 1].startswith("Audio: article-en failed")

    def test_progress_logging_absent_for_cache_hits(self, tmp_path):
        items = self._items()
        p1 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p1, fmt="wav", log=lambda m: None)
        msgs: list[str] = []
        p2 = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(items, audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=p2, fmt="wav", log=msgs.append)
        assert not any(m.startswith("Audio: article-de") for m in msgs)   # reused: no progress log

    def test_cache_index_content(self, tmp_path):
        provider = FakeProvider({"de": "de.onnx", "en": "en.onnx"})
        generate_article_audio(self._items(), audio_dir=tmp_path / "a", url_prefix="/audio",
                               provider=provider, fmt="wav", log=lambda m: None)
        index = json.loads((tmp_path / "a" / "audio-index.json").read_text(encoding="utf-8"))
        assert set(index) == {"article-de", "article-en"}
        assert "hash" in index["article-de"] and index["article-de"]["duration"] == 2


class TestPiperDiagnostics:
    def test_available_false_for_bogus_exe(self):
        assert PiperProvider("definitely-not-a-real-piper-xyz", {}).available() is False

    def test_available_true_for_existing_file(self, tmp_path):
        exe = tmp_path / "piper.exe"
        exe.write_text("x", encoding="utf-8")
        assert PiperProvider(str(exe), {}).available() is True

    def test_voice_problem_messages(self, tmp_path):
        onnx = tmp_path / "de.onnx"
        p = PiperProvider("piper", {"de": str(onnx), "en": str(tmp_path / "missing.onnx")})
        assert "no Piper voice configured" in p.voice_problem("fr")   # not configured
        assert "not found" in p.voice_problem("en")                   # .onnx missing
        onnx.write_text("x", encoding="utf-8")
        assert ".onnx.json" in p.voice_problem("de")                  # sidecar missing
        (tmp_path / "de.onnx.json").write_text("{}", encoding="utf-8")
        assert p.voice_problem("de") is None                          # all good

    def test_synthesize_logs_reason_when_exe_missing(self, tmp_path):
        onnx = tmp_path / "de.onnx"
        onnx.write_text("x", encoding="utf-8")
        (tmp_path / "de.onnx.json").write_text("{}", encoding="utf-8")
        msgs: list[str] = []
        p = PiperProvider("definitely-not-a-real-piper-xyz", {"de": str(onnx)}, log=msgs.append)
        assert p.synthesize_wav("hi", "de", tmp_path / "o.wav") is False
        assert any("not found" in m for m in msgs)

    def test_generate_aborts_when_piper_unavailable(self, tmp_path):
        msgs: list[str] = []
        p = PiperProvider("definitely-not-a-real-piper-xyz", {"de": "x.onnx"})
        res = generate_article_audio(
            [AudioItem("a", "de", "text")], audio_dir=tmp_path / "a",
            url_prefix="/audio", provider=p, fmt="wav", log=msgs.append,
        )
        assert res == {}
        assert any("not usable" in m for m in msgs)

    def test_generate_reports_missing_voice_once(self, tmp_path):
        # real exe (dummy file so available() passes), voice files absent
        exe = tmp_path / "piper.exe"
        exe.write_text("x", encoding="utf-8")
        msgs: list[str] = []
        p = PiperProvider(str(exe), {"de": str(tmp_path / "de.onnx")})
        res = generate_article_audio(
            [AudioItem("a1", "de", "t"), AudioItem("a2", "de", "t")],
            audio_dir=tmp_path / "a", url_prefix="/audio", provider=p, fmt="wav", log=msgs.append,
        )
        assert res == {}
        # the voice problem is reported once, not once per article
        assert sum("voice model for 'de' not found" in m for m in msgs) == 1


class TestAzureProvider:
    def _fake_response(self, data: bytes):
        class _Resp:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

            def read(self_inner):
                return data

        return _Resp()

    def test_available_requires_key_and_region(self):
        assert AzureSpeechProvider("", region="westeurope").available() is False
        assert AzureSpeechProvider("key", region=None).available() is False
        assert AzureSpeechProvider("key", region="westeurope").available() is True

    def test_endpoint_url_from_region_and_endpoint(self):
        a = AzureSpeechProvider("k", region="westeurope")
        assert a.endpoint_url == "https://westeurope.tts.speech.microsoft.com/cognitiveservices/v1"
        b = AzureSpeechProvider("k", endpoint="https://my-foundry.cognitiveservices.azure.com")
        assert b.endpoint_url.endswith("/cognitiveservices/v1")

    def test_voice_problem(self):
        a = AzureSpeechProvider("k", region="we", voices={"de": "de-DE-KatjaNeural", "en": "bad"})
        assert a.voice_problem("fr") is not None            # not configured
        assert "invalid" in a.voice_problem("en")           # not a real voice name
        assert a.voice_problem("de") is None

    def test_ssml_and_locale(self):
        a = AzureSpeechProvider("k", region="we", voices={"de": "de-DE-KatjaNeural"})
        assert AzureSpeechProvider._locale("de-DE-KatjaNeural") == "de-DE"
        ssml = a._ssml("de-DE-KatjaNeural", 'A & B <x>')
        assert "name='de-DE-KatjaNeural'" in ssml
        assert "xml:lang='de-DE'" in ssml
        assert "A &amp; B &lt;x&gt;" in ssml               # text XML-escaped

    def test_synthesize_writes_response_bytes(self, tmp_path):
        wav = tmp_path / "src.wav"
        _write_wav(wav, seconds=1.0)
        payload = wav.read_bytes()
        a = AzureSpeechProvider("k", region="we", voices={"de": "de-DE-KatjaNeural"})
        a._urlopen = lambda req, timeout=0: self._fake_response(payload)
        out = tmp_path / "out.wav"
        assert a.synthesize_wav("Hallo", "de", out) is True
        assert out.read_bytes() == payload
        assert abs(wav_duration_seconds(out) - 1.0) < 0.05

    def test_synthesize_reports_http_error(self, tmp_path):
        import urllib.error

        msgs: list[str] = []
        a = AzureSpeechProvider("badkey", region="we", voices={"de": "de-DE-KatjaNeural"},
                                log=msgs.append)

        def _raise(req, timeout=0):
            raise urllib.error.HTTPError(a.endpoint_url, 401, "Unauthorized", {}, None)

        a._urlopen = _raise
        assert a.synthesize_wav("Hallo", "de", tmp_path / "o.wav") is False
        assert any("401" in m for m in msgs)

    def test_synthesize_retries_transient_then_succeeds(self, tmp_path):
        import urllib.error

        wav = tmp_path / "src.wav"
        _write_wav(wav, seconds=1.0)
        payload = wav.read_bytes()
        msgs: list[str] = []
        a = AzureSpeechProvider("k", region="we", voices={"de": "de-DE-KatjaNeural"}, log=msgs.append)
        a._sleep = lambda _s: None                       # no real waiting in tests
        calls = {"n": 0}

        def _flaky(req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(a.endpoint_url, 502, "Bad Gateway", {}, None)
            if calls["n"] == 2:
                raise TimeoutError("The read operation timed out")
            return self._fake_response(payload)

        a._urlopen = _flaky
        out = tmp_path / "o.wav"
        assert a.synthesize_wav("Hallo", "de", out) is True   # third attempt wins
        assert calls["n"] == 3
        assert out.read_bytes() == payload

    def test_synthesize_gives_up_after_retries(self, tmp_path):
        import urllib.error

        a = AzureSpeechProvider("k", region="we", voices={"de": "de-DE-KatjaNeural"},
                                retries=2, log=lambda m: None)
        a._sleep = lambda _s: None
        calls = {"n": 0}

        def _always_503(req, timeout=0):
            calls["n"] += 1
            raise urllib.error.HTTPError(a.endpoint_url, 503, "Service Unavailable", {}, None)

        a._urlopen = _always_503
        assert a.synthesize_wav("Hallo", "de", tmp_path / "o.wav") is False
        assert calls["n"] == 2                            # exactly `retries` attempts

    def test_synthesize_does_not_retry_auth_error(self, tmp_path):
        import urllib.error

        a = AzureSpeechProvider("badkey", region="we", voices={"de": "de-DE-KatjaNeural"},
                                log=lambda m: None)
        a._sleep = lambda _s: None
        calls = {"n": 0}

        def _raise_401(req, timeout=0):
            calls["n"] += 1
            raise urllib.error.HTTPError(a.endpoint_url, 401, "Unauthorized", {}, None)

        a._urlopen = _raise_401
        assert a.synthesize_wav("Hallo", "de", tmp_path / "o.wav") is False
        assert calls["n"] == 1                            # 401 is not retried

    def test_end_to_end_with_fake_azure(self, tmp_path):
        wav = tmp_path / "src.wav"
        _write_wav(wav, seconds=3.0)
        payload = wav.read_bytes()
        a = AzureSpeechProvider("k", region="we",
                                voices={"de": "de-DE-KatjaNeural", "en": "en-US-JennyNeural"})
        a._urlopen = lambda req, timeout=0: self._fake_response(payload)
        res = generate_article_audio(
            [AudioItem("article-de", "de", "Hallo"), AudioItem("article-en", "en", "Hi")],
            audio_dir=tmp_path / "a", url_prefix="/audio", provider=a, fmt="wav",
            log=lambda m: None,
        )
        assert set(res) == {"article-de", "article-en"}
        assert res["article-de"].duration_sec == 3


class TestAzureSpeechSdkProvider:
    def test_available_requires_sdk_module(self, monkeypatch):
        monkeypatch.setattr("sitegen.audio_azure_sdk._load_speechsdk", lambda: None)
        provider = AzureSpeechSdkProvider("k", region="we")
        assert provider.available() is False

    def test_synthesize_writes_fake_sdk_response(self, tmp_path, monkeypatch):
        import types

        wav = tmp_path / "src.wav"
        _write_wav(wav, seconds=1.0)
        payload = wav.read_bytes()

        class FakeSpeechSdk:
            class ResultReason:
                SynthesizingAudioCompleted = object()
                Canceled = object()

            class SpeechSynthesisOutputFormat:
                Riff24Khz16BitMonoPcm = object()

            class audio:
                class AudioOutputConfig:
                    def __init__(self, filename):
                        self.filename = filename

            class SpeechConfig:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.format = None

                def set_speech_synthesis_output_format(self, format_id):
                    self.format = format_id

            class SpeechSynthesizer:
                def __init__(self, speech_config, audio_config):
                    self.audio_config = audio_config

                def speak_ssml_async(self, ssml):
                    Path(self.audio_config.filename).write_bytes(payload)
                    return types.SimpleNamespace(
                        get=lambda: types.SimpleNamespace(
                            reason=FakeSpeechSdk.ResultReason.SynthesizingAudioCompleted
                        )
                    )

        monkeypatch.setattr("sitegen.audio_azure_sdk._load_speechsdk", lambda: FakeSpeechSdk)
        provider = AzureSpeechSdkProvider("k", region="we", voices={"de": "de-DE-KatjaNeural"})
        out = tmp_path / "out.wav"
        assert provider.synthesize_wav("Hallo", "de", out) is True
        assert out.read_bytes() == payload


class TestChapters:
    BODY = (
        "Intro paragraph " + "a" * 250 + "\n\n"
        "## First chapter\n\n" + "b" * 250 + "\n\n"
        "```\n# not a heading\n```\n\n"
        "## Tiny\n\n### Sub\n\n" + "c" * 250 + "\n"
    )

    def test_split_at_headings_and_merge_short_chunks(self):
        from sitegen.audio import markdown_to_speech_chapters

        chapters = markdown_to_speech_chapters("Title", self.BODY)
        assert len(chapters) == 3
        assert chapters[0].startswith("Title.\n\nIntro paragraph")
        assert chapters[1].startswith("First chapter.")
        assert "not a heading" not in "".join(chapters)
        # "Tiny" alone is too short -> merged with "Sub".
        assert chapters[2].startswith("Tiny.\n\nSub.")

    def test_no_headings_single_chapter(self):
        from sitegen.audio import markdown_to_speech_chapters

        assert markdown_to_speech_chapters("T", "just text") == ["T.\n\njust text"]

    def test_full_text_unchanged_for_cache_key(self):
        assert markdown_to_speech_text("Title", "## H\n\nBody") == "Title.\n\nH.\nBody"

    def test_chapters_synthesized_and_merged(self, tmp_path):
        provider = FakeProvider({"de": "v"}, seconds=1.0)
        item = AudioItem("art", "de", "full", chapters=["one", "two", "three"])
        res = generate_article_audio([item], audio_dir=tmp_path, url_prefix="/a",
                                     provider=provider, fmt="wav")
        assert provider.synth_calls == ["art.part001", "art.part002", "art.part003"]
        # 3 x 1s + 2 x 0.7s pause.
        assert res["art"].duration_sec == 4
        assert sorted(p.name for p in tmp_path.glob("*.wav")) == ["art.wav"]

    def test_failed_chapter_fails_article_without_leftovers(self, tmp_path):
        class FailSecond(FakeProvider):
            def synthesize_wav(self, text, lang, wav_path):
                if text == "two":
                    return False
                return super().synthesize_wav(text, lang, wav_path)

        provider = FailSecond({"de": "v"})
        item = AudioItem("art", "de", "full", chapters=["one", "two"])
        res = generate_article_audio([item], audio_dir=tmp_path, url_prefix="/a",
                                     provider=provider, fmt="wav")
        assert res == {}
        assert list(tmp_path.glob("*.wav")) == []

    def test_concat_rejects_format_mismatch(self, tmp_path):
        import pytest
        from sitegen.audio import concat_wavs

        _write_wav(tmp_path / "a.wav", 1.0, rate=8000)
        _write_wav(tmp_path / "b.wav", 1.0, rate=16000)
        with pytest.raises(ValueError):
            concat_wavs([tmp_path / "a.wav", tmp_path / "b.wav"], tmp_path / "out.wav")


class TestAzureSdkChaptersAndWatchdog:
    def _provider(self, monkeypatch, outcomes, **kwargs):
        """SDK provider whose single attempts are scripted per voice."""
        provider = AzureSpeechSdkProvider(
            "k", region="we", voices={"de": "primary"}, fallback_voices={"de": "fallback"}, **kwargs
        )
        monkeypatch.setattr(provider, "_sdk", lambda: object())
        calls = []

        def fake_once(_sdk, text, voice, wav_path):
            calls.append((voice, text))
            ok = outcomes(voice, text)
            if ok:
                _write_wav(wav_path, 1.0)
            return ok

        monkeypatch.setattr(provider, "_synthesize_once", fake_once)
        return provider, calls

    def test_fallback_redoes_all_chapters_with_one_voice(self, tmp_path, monkeypatch):
        provider, calls = self._provider(
            monkeypatch, lambda voice, text: not (voice == "primary" and text == "two")
        )
        assert provider.synthesize_chapters_wav(["one", "two"], "de", tmp_path / "x.wav") is True
        assert calls == [("primary", "one"), ("primary", "two"), ("fallback", "one"), ("fallback", "two")]

    def _sdk_with_stream(self, chunks, interval):
        """Fake SDK whose synthesis emits ``chunks`` (bytes sizes) every
        ``interval`` seconds via the synthesizing event, then completes."""
        import threading
        import time as _time
        import types

        class Event:
            def __init__(self):
                self.handlers = []

            def connect(self, handler):
                self.handlers.append(handler)

        class FakeSdk:
            class ResultReason:
                SynthesizingAudioCompleted = object()
                Canceled = object()

            class SpeechSynthesisOutputFormat:
                Riff24Khz16BitMonoPcm = object()

            class audio:
                class AudioOutputConfig:
                    def __init__(self, filename):
                        self.filename = filename

            class SpeechConfig:
                def __init__(self, **kwargs):
                    pass

                def set_speech_synthesis_output_format(self, _f):
                    pass

            class SpeechSynthesizer:
                def __init__(self, speech_config, audio_config):
                    self.audio_config = audio_config
                    self.synthesis_started = Event()
                    self.synthesizing = Event()

                def speak_ssml_async(self, _ssml):
                    synth = self

                    def get():
                        for size in chunks:
                            _time.sleep(interval)
                            evt = types.SimpleNamespace(result=types.SimpleNamespace(audio_data=b"\0" * size))
                            for h in synth.synthesizing.handlers:
                                h(evt)
                        _write_wav(Path(synth.audio_config.filename), 0.1)
                        return types.SimpleNamespace(reason=FakeSdk.ResultReason.SynthesizingAudioCompleted)

                    return types.SimpleNamespace(get=get)

        return FakeSdk

    def test_long_synthesis_with_progress_is_not_aborted(self, tmp_path, monkeypatch):
        sdk = self._sdk_with_stream([20000] * 6, interval=0.5)  # 3s total, window 1s
        monkeypatch.setattr("sitegen.audio_azure_sdk._load_speechsdk", lambda: sdk)
        provider = AzureSpeechSdkProvider("k", region="we", voices={"de": "de-DE-X"}, timeout=1)
        assert provider.synthesize_wav("Hallo", "de", tmp_path / "o.wav") is True

    def test_stalled_synthesis_is_aborted(self, tmp_path, monkeypatch):
        logs = []
        sdk = self._sdk_with_stream([100] * 4, interval=0.6)  # < 10 KB per 1s window
        monkeypatch.setattr("sitegen.audio_azure_sdk._load_speechsdk", lambda: sdk)
        provider = AzureSpeechSdkProvider("k", region="we", voices={"de": "de-DE-X"}, timeout=1,
                                          log=logs.append)
        assert provider.synthesize_wav("Hallo", "de", tmp_path / "o.wav") is False
        assert any("STALLED" in line for line in logs)


class TestVoiceIndependentCache:
    def _items(self):
        return [AudioItem("article-de", "de", "Hallo Welt")]

    def test_voice_change_keeps_audio(self, tmp_path):
        generate_article_audio(self._items(), audio_dir=tmp_path, url_prefix="/a",
                               provider=FakeProvider({"de": "de-DE-Mia:MAI-Voice-2.1"}), fmt="wav")
        p2 = FakeProvider({"de": "de-DE-Seraphina:DragonHDLatestNeural"})
        res = generate_article_audio(self._items(), audio_dir=tmp_path, url_prefix="/a", provider=p2, fmt="wav")
        assert p2.synth_calls == [] and "article-de" in res

    def test_legacy_entry_matched_via_fallback_voice_and_migrated(self, tmp_path):
        from sitegen.audio import _content_hash, _legacy_content_hash

        _write_wav(tmp_path / "article-de.wav", 3.0)
        legacy = _legacy_content_hash("Hallo Welt", "fake", "de-DE-Mia:MAI-Voice-2.1", "wav")
        (tmp_path / "audio-index.json").write_text(
            json.dumps({"article-de": {"hash": legacy, "duration": 3}}), encoding="utf-8")
        provider = FakeProvider({"de": "de-DE-Seraphina:DragonHDLatestNeural"})
        provider.fallback_voices = {"de": "de-DE-Mia:MAI-Voice-2.1"}
        res = generate_article_audio(self._items(), audio_dir=tmp_path, url_prefix="/a",
                                     provider=provider, fmt="wav")
        assert provider.synth_calls == [] and res["article-de"].duration_sec == 3
        index = json.loads((tmp_path / "audio-index.json").read_text(encoding="utf-8"))
        assert index["article-de"]["hash"] == _content_hash("Hallo Welt", "fake", "wav")

    def test_legacy_entry_with_unknown_voice_regenerates(self, tmp_path):
        from sitegen.audio import _legacy_content_hash

        _write_wav(tmp_path / "article-de.wav", 3.0)
        legacy = _legacy_content_hash("Hallo Welt", "fake", "some-other-voice", "wav")
        (tmp_path / "audio-index.json").write_text(
            json.dumps({"article-de": {"hash": legacy, "duration": 3}}), encoding="utf-8")
        provider = FakeProvider({"de": "de-DE-Seraphina:DragonHDLatestNeural"})
        generate_article_audio(self._items(), audio_dir=tmp_path, url_prefix="/a", provider=provider, fmt="wav")
        assert provider.synth_calls == ["article-de"]

    def test_deferred_item_keeps_cache_entry(self, tmp_path):
        items = [AudioItem("a", "de", "x"), AudioItem("b", "de", "y")]
        (tmp_path / "audio-index.json").write_text(
            json.dumps({"b": {"hash": "old", "duration": 9}}), encoding="utf-8")
        generate_article_audio(items, audio_dir=tmp_path, url_prefix="/a",
                               provider=FakeProvider({"de": "v"}), fmt="wav", batch_size=1)
        index = json.loads((tmp_path / "audio-index.json").read_text(encoding="utf-8"))
        assert index["b"] == {"hash": "old", "duration": 9}
