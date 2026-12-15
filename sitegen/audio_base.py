"""Shared TTS provider base classes and chapter helpers."""

from __future__ import annotations

import time
import wave
from contextlib import suppress
from pathlib import Path
from typing import Callable, Sequence

# Short silence between merged chapters so a new section is audible.
DEFAULT_CHAPTER_PAUSE_MS = 700


def concat_wavs(parts: Sequence[Path], target: Path, pause_ms: int = DEFAULT_CHAPTER_PAUSE_MS) -> None:
    """Concatenate WAV ``parts`` (identical format required) into ``target``,
    with ``pause_ms`` of silence between two parts."""
    if not parts:
        raise ValueError("no WAV parts to concatenate")
    with wave.open(str(parts[0]), "rb") as first:
        params = first.getparams()
    silence_frames = int(params.framerate * pause_ms / 1000)
    silence = b"\x00" * (silence_frames * params.sampwidth * params.nchannels)
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as out:
        out.setnchannels(params.nchannels)
        out.setsampwidth(params.sampwidth)
        out.setframerate(params.framerate)
        for index, part in enumerate(parts):
            with wave.open(str(part), "rb") as handle:
                p = handle.getparams()
                if (p.nchannels, p.sampwidth, p.framerate) != (params.nchannels, params.sampwidth, params.framerate):
                    raise ValueError(f"WAV format mismatch in {part.name}: {p} vs {params}")
                if index:
                    out.writeframes(silence)
                out.writeframes(handle.readframes(handle.getnframes()))


def synthesize_chapters(
    synth: Callable[[str, Path], bool],
    chapters: Sequence[str],
    wav_path: Path,
    log: Callable[[str], None] = lambda _m: None,
    pause_ms: int = DEFAULT_CHAPTER_PAUSE_MS,
) -> bool:
    """Synthesize each chapter with ``synth(text, part_path)`` and merge the
    parts into ``wav_path``. Any failed chapter fails the whole article (no
    partial audio); part files are always cleaned up."""
    chapters = [c for c in chapters if c.strip()]
    if len(chapters) <= 1:
        return synth(chapters[0] if chapters else "", wav_path)

    parts: list[Path] = []
    try:
        for index, text in enumerate(chapters, start=1):
            part = wav_path.with_name(f"{wav_path.stem}.part{index:03d}.wav")
            started = time.monotonic()
            log(f"  Chapter {index}/{len(chapters)} ({len(text)} chars) ...")
            if not synth(text, part):
                log(f"  Chapter {index}/{len(chapters)} failed after {time.monotonic() - started:.1f}s.")
                return False
            parts.append(part)
            log(f"  Chapter {index}/{len(chapters)} ok in {time.monotonic() - started:.1f}s.")
        try:
            concat_wavs(parts, wav_path, pause_ms)
        except (wave.Error, EOFError, OSError, ValueError) as exc:
            log(f"  Merging {len(parts)} chapters failed: {exc}")
            with suppress(FileNotFoundError, PermissionError):
                wav_path.unlink()
            return False
        log(f"  Merged {len(parts)} chapters into {wav_path.name}.")
        return True
    finally:
        for part in parts:
            with suppress(FileNotFoundError, PermissionError):
                part.unlink()


class TTSProvider:
    """Base class for TTS providers."""

    name = "tts"

    def __init__(self, voices: dict[str, str] | None = None, log: Callable[[str], None] | None = None,
                 debug: bool = False):
        self.voices = voices or {}
        self.log = log or (lambda _msg: None)
        self.debug = debug

    def available(self) -> bool:
        return True

    def voice_id(self, lang: str) -> str:
        return str(self.voices.get(lang, ""))

    def voice_problem(self, lang: str) -> str | None:
        if lang not in self.voices:
            return f"no voice configured for language '{lang}'"
        return None

    def synthesize_wav(self, text: str, lang: str, wav_path):
        raise NotImplementedError

    def synthesize_chapters_wav(self, chapters: Sequence[str], lang: str, wav_path: Path) -> bool:
        """Synthesize an article chapter by chapter into one WAV file."""
        return synthesize_chapters(
            lambda text, part: self.synthesize_wav(text, lang, part), chapters, wav_path, self.log
        )
