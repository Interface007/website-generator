"""Text-to-speech audio generation for articles, with pluggable providers.

Turns each article into a spoken-word audio file and reports the resulting
URL + duration so they can be added to the articles manifest (the
``audioUrl`` / ``audioDurationSec`` fields the C# generator reserved for
"the audio pipeline once it exists").

Providers implement a small interface (:class:`TTSProvider`) that synthesizes
one article to a WAV file; the orchestrator handles caching, duration and the
optional WAV→MP3 conversion (ffmpeg), so a provider only worries about turning
text into speech. Providers ship in separate modules and are re-exported here:

- :class:`PiperProvider` — local, offline Piper executable + voice models.
- :class:`AzureSpeechProvider` — Azure AI Speech (Foundry / Cognitive
    Services) via the REST synthesis endpoint (no SDK dependency).
- :class:`AzureSpeechSdkProvider` — Azure AI Speech via the Python SDK
    (azure-cognitiveservices-speech).

Everything degrades gracefully: a missing/misconfigured provider (no Piper
binary, no Azure key, missing voice, …) is reported clearly and the audio is
skipped — the build continues. Generation is cached by content hash (text +
provider + format; the voice is deliberately excluded, so a voice change
keeps existing audio), so a daily run only synthesizes new or changed articles.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .audio_base import TTSProvider, concat_wavs, synthesize_chapters  # noqa: F401 (re-export)
from .audio_azure_http import AZURE_DEFAULT_OUTPUT_FORMAT, AzureSpeechProvider
from .audio_azure_sdk import AzureSpeechSdkProvider
from .audio_piper import PiperProvider
from .logutil import log_ts

# -- Markdown -> plain readable speech text -------------------------------

_CODE_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BLOCKQUOTE_RE = re.compile(r"(?m)^\s*>\s?")
_LIST_MARKER_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_ROW_RE = re.compile(r"(?m)^\s*\|.*$")
_RULE_RE = re.compile(r"(?m)^\s*([-*_=:])\1{2,}\s*$")
_BLOCK_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"\$([^$\n]+)\$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_EMPHASIS_RE = re.compile(r"[*_`~]{1,3}")
# MAI voices (e.g. de-DE-Mia:MAI-Voice-2) reject any request containing "|"
# with "Bad MAI Request: invalid_request" — strip pipes (abs values, kets,
# "a || b", "Org | Unit") before synthesis.
_PIPE_RE = re.compile(r"[ \t]*\|+[ \t]*")
_LATEX_CMD_RE = re.compile(r"\\([A-Za-z]+)")
_LATEX_SYMBOLS = {
    "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "approx": "≈",
    "cdot": "·", "times": "×", "to": "→", "rightarrow": "→", "sqrt": "√",
    "infty": "∞", "pm": "±",
    # Pure layout commands carry no spoken content.
    "rangle": "", "langle": "", "left": "", "right": "", "quad": " ", "frac": "",
}


def _latex_cmd(match: re.Match) -> str:
    name = match.group(1)
    return _LATEX_SYMBOLS.get(name, name)


def _normalize_markdown(body_markdown: str) -> str:
    """Unify line endings and drop code blocks (they may contain '#' lines
    that must not count as headings)."""
    text = body_markdown.replace("\r\n", "\n").replace("\r", "\n")
    return _CODE_FENCE_RE.sub("", text)


def _spoken_title(title: str) -> str:
    title = title.strip()
    return title if not title or title[-1:] in ".!?:" else title + "."


def markdown_to_speech_text(title: str, body_markdown: str) -> str:
    """Reduce an article's Markdown body to clean prose suitable for TTS.

    Code blocks, images, tables, rules and markup are dropped; links and
    headings keep their text. The title is spoken first."""
    text = _clean_markdown(_normalize_markdown(body_markdown))
    spoken_title = _spoken_title(title)
    if spoken_title:
        return f"{spoken_title}\n\n{text}" if text else spoken_title
    return text


# Chapters shorter than this (e.g. a heading directly followed by a
# sub-heading) are merged into the next chapter instead of costing an extra
# synthesis call.
MIN_CHAPTER_CHARS = 200


def markdown_to_speech_chapters(title: str, body_markdown: str,
                                min_chars: int = MIN_CHAPTER_CHARS) -> list[str]:
    """Split an article at its Markdown headings into speech-ready chapters.

    Each chapter is cleaned like :func:`markdown_to_speech_text`; the title
    opens the first chapter. Synthesizing chapter by chapter keeps every TTS
    request short (the Speech service cancels very long single requests)."""
    text = _normalize_markdown(body_markdown)
    starts = [m.start() for m in _HEADING_RE.finditer(text)]
    bounds = [0, *[s for s in starts if s > 0], len(text)]
    raw_chunks = [text[a:b] for a, b in zip(bounds, bounds[1:])]

    chapters: list[str] = []
    pending = ""
    for chunk in raw_chunks:
        cleaned = _clean_markdown(chunk)
        if not cleaned:
            continue
        pending = f"{pending}\n\n{cleaned}" if pending else cleaned
        if len(pending) >= min_chars:
            chapters.append(pending)
            pending = ""
    if pending:
        if chapters:
            chapters[-1] = f"{chapters[-1]}\n\n{pending}"
        else:
            chapters.append(pending)

    spoken_title = _spoken_title(title)
    if spoken_title:
        if chapters:
            chapters[0] = f"{spoken_title}\n\n{chapters[0]}"
        else:
            chapters = [spoken_title]
    return chapters


def _clean_markdown(text: str) -> str:
    """Markdown fragment (code blocks already removed) -> plain speech text."""
    text = _IMAGE_RE.sub("", text)
    text = _LINK_RE.sub(r"\1", text)

    def _heading(match: re.Match) -> str:
        head = match.group(1).strip()
        return head if head[-1:] in ".!?:" else head + "."

    text = _HEADING_RE.sub(_heading, text)
    text = _BLOCKQUOTE_RE.sub("", text)
    text = _LIST_MARKER_RE.sub("", text)
    text = _TABLE_ROW_RE.sub("", text)
    text = _RULE_RE.sub("", text)
    text = _BLOCK_MATH_RE.sub(r"\1", text)
    text = _INLINE_MATH_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _EMPHASIS_RE.sub("", text)
    text = _html.unescape(text)
    text = _LATEX_CMD_RE.sub(_latex_cmd, text)
    text = text.replace("{,}", ",").replace("{", "").replace("}", "")
    text = _PIPE_RE.sub(" ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# -- ffmpeg WAV -> MP3 ----------------------------------------------------

def convert_to_mp3(ffmpeg_exe: str, wav_path: Path, mp3_path: Path, bitrate: str = "96k",
                   log: Callable[[str], None] = lambda _m: None) -> bool:
    if not ffmpeg_exe:
        return False
    cmd = [ffmpeg_exe, "-y", "-i", str(wav_path), "-b:a", bitrate, str(mp3_path)]
    started = time.monotonic()
    log(f"  ffmpeg: call started ({wav_path.name} -> {mp3_path.name}).")
    try:
        result = subprocess.run(cmd, capture_output=True)
    except OSError as exc:
        log(f"  could not run ffmpeg: {exc}")
        return False
    elapsed = time.monotonic() - started
    if result.returncode != 0 or not mp3_path.is_file():
        err = result.stderr.decode("utf-8", "replace").strip()
        log(f"  ffmpeg exit={result.returncode} after {elapsed:.1f}s; stderr: {err[-400:] or '(empty)'}")
        return False
    log(f"  ffmpeg: call finished in {elapsed:.1f}s.")
    return True


def wav_duration_seconds(wav_path: Path) -> float:
    """Duration of a WAV file (frames / sample rate) — no ffmpeg needed."""
    with wave.open(str(wav_path), "rb") as handle:
        rate = handle.getframerate()
        return handle.getnframes() / float(rate) if rate else 0.0


# -- orchestration --------------------------------------------------------

@dataclass
class AudioItem:
    slug: str
    lang: str
    # Full speech text: the cache key (unchanged by chapter splitting, so
    # existing audio is not re-synthesized).
    text: str
    # Optional chapter split of ``text``; synthesized one request per chapter
    # and merged into one file. ``None``/one entry -> single request.
    chapters: list[str] | None = None


def _synthesize_item(provider: TTSProvider, item: AudioItem, wav_path: Path,
                     log: Callable[[str], None]) -> bool:
    """One WAV for ``item``: chapter-wise when it has several chapters."""
    chapters = [c for c in (item.chapters or []) if c.strip()]
    if len(chapters) <= 1:
        return provider.synthesize_wav(item.text, item.lang, wav_path)
    log(f"  {len(chapters)} chapters.")
    chapter_synth = getattr(provider, "synthesize_chapters_wav", None)
    if chapter_synth is not None:
        return chapter_synth(chapters, item.lang, wav_path)
    # Duck-typed providers without chapter support.
    return synthesize_chapters(
        lambda text, part: provider.synthesize_wav(text, item.lang, part), chapters, wav_path, log
    )


@dataclass
class AudioResult:
    url: str
    duration_sec: int


def _content_hash(text: str, provider: str, fmt: str) -> str:
    """Cache key: text + provider + format. The voice is deliberately NOT
    part of it, so changing the configured voice keeps existing audio."""
    digest = hashlib.sha256()
    for part in ("v2", text, provider, fmt):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _legacy_content_hash(text: str, provider: str, voice_id: str, fmt: str) -> str:
    """Pre-1.0.7 cache key, which also included the voice."""
    digest = hashlib.sha256()
    for part in (text, provider, voice_id, fmt):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _known_voices(provider: TTSProvider, lang: str) -> list[str]:
    """Every voice the provider is configured with for ``lang`` (primary and
    fallback): candidates for matching legacy cache entries."""
    voices = [provider.voice_id(lang)]
    fallback = (getattr(provider, "fallback_voices", None) or {}).get(lang)
    if fallback:
        voices.append(str(fallback))
    return [v for v in dict.fromkeys(voices) if v]


def _cache_hit(cached: dict | None, digest: str, item: "AudioItem", provider: TTSProvider, fmt: str) -> bool:
    """True if ``cached`` belongs to the current text: by the current key, or
    by a legacy (voice-including) key for any configured voice."""
    if not cached:
        return False
    stored = cached.get("hash")
    if stored == digest:
        return True
    return any(
        stored == _legacy_content_hash(item.text, provider.name, voice, fmt)
        for voice in _known_voices(provider, item.lang)
    )


def generate_article_audio(
    items: Iterable[AudioItem],
    *,
    audio_dir: Path,
    url_prefix: str,
    provider: TTSProvider,
    ffmpeg_exe: str | None = None,
    mp3_bitrate: str = "96k",
    fmt: str = "mp3",
    batch_size: int | None = None,
    skip_slugs: Iterable[str] = (),
    cache_name: str = "audio-index.json",
    log: Callable[[str], None] = log_ts,
) -> dict[str, AudioResult]:
    """Synthesize audio for ``items`` into ``audio_dir`` with ``provider``,
    caching by content hash. Returns ``{slug: AudioResult}`` for the items
    that have audio (missing voice / failed synthesis are skipped).

    ``batch_size`` caps how many *new* files are synthesized in one run: once
    that many have been generated, the remaining cache misses are deferred to a
    later run (still reusing anything already cached). ``None`` means no cap.
    This throttles the cost of a paid provider (e.g. Azure) when first
    populating the audio library.

    ``skip_slugs`` lists articles that must never get audio: they are neither
    synthesized nor reused, and any stale local file for them is pruned."""
    items = list(items)
    skip = set(skip_slugs)
    if fmt == "mp3" and not ffmpeg_exe:
        log("WARNING: ffmpeg unavailable — falling back to WAV audio output.")
        fmt = "wav"
    ext = "mp3" if fmt == "mp3" else "wav"

    # Preflight: a broken provider is fatal for every article — report once.
    if not provider.available():
        log(f"WARNING: TTS provider '{provider.name}' is not usable — skipping all article audio.")
        return {}

    # Report each distinct per-language voice problem once.
    bad_langs: dict[str, str] = {}
    for lang in {item.lang for item in items}:
        problem = provider.voice_problem(lang)
        if problem:
            bad_langs[lang] = problem
            log(f"WARNING: {problem} — skipping all '{lang}' articles.")

    audio_dir.mkdir(parents=True, exist_ok=True)
    cache_path = audio_dir / cache_name
    cache: dict[str, dict] = {}
    if cache_path.is_file():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cache = {}

    results: dict[str, AudioResult] = {}
    new_cache: dict[str, dict] = {}
    generated = reused = skipped = deferred = excluded = 0

    for item in items:
        if item.slug in skip:
            excluded += 1
            continue
        if item.lang in bad_langs:
            skipped += 1
            continue

        digest = _content_hash(item.text, provider.name, ext)
        target = audio_dir / f"{item.slug}.{ext}"
        url = f"{url_prefix}/{item.slug}.{ext}"

        cached = cache.get(item.slug)
        if _cache_hit(cached, digest, item, provider, ext) and target.is_file():
            results[item.slug] = AudioResult(url=url, duration_sec=int(cached["duration"]))
            # Rewrite legacy entries with the voice-independent key.
            new_cache[item.slug] = {**cached, "hash": digest}
            reused += 1
            continue

        # Cache miss -> this item needs an (expensive) provider call. Honor the
        # batch cap by deferring further syntheses to a later run once we have
        # already generated ``batch_size`` files this run. Cached items above
        # are unaffected so their URLs stay in the manifest.
        if batch_size is not None and generated >= batch_size:
            deferred += 1
            # Keep the old entry so a deferred item is not forgotten.
            if cached:
                new_cache[item.slug] = cached
            continue

        # Progress logging per article (STORY 2026-07-15-003): name before the
        # synthesis starts, then "ok" / "failed" — makes long runs observable.
        log(f"Audio: {item.slug} ({len(item.text)} chars) ...")
        item_started = time.monotonic()
        wav_path = audio_dir / f"{item.slug}.wav"
        if not _synthesize_item(provider, item, wav_path, log):
            log(f"Audio: {item.slug} failed after {time.monotonic() - item_started:.1f}s")
            log(f"WARNING: {provider.name} synthesis failed for {item.slug} — skipping audio.")
            skipped += 1
            continue

        try:
            duration = int(round(wav_duration_seconds(wav_path)))
        except (wave.Error, EOFError, OSError) as exc:
            log(f"Audio: {item.slug} failed after {time.monotonic() - item_started:.1f}s")
            log(f"WARNING: could not read audio duration for {item.slug}: {exc} — skipping.")
            wav_path.unlink(missing_ok=True)
            skipped += 1
            continue

        if ext == "mp3":
            if convert_to_mp3(ffmpeg_exe, wav_path, target, mp3_bitrate, log):
                wav_path.unlink(missing_ok=True)
            else:
                log(f"  MP3 conversion failed for {item.slug} — keeping WAV.")
                # Drop any older or half-written MP3 and cache the WAV hash, so
                # the next MP3 run misses the cache and regenerates instead of
                # serving the stale recording.
                target.unlink(missing_ok=True)
                target = audio_dir / f"{item.slug}.wav"
                url = f"{url_prefix}/{item.slug}.wav"
                digest = _content_hash(item.text, provider.name, "wav")
        else:
            wav_path.replace(target)

        results[item.slug] = AudioResult(url=url, duration_sec=duration)
        new_cache[item.slug] = {"hash": digest, "duration": duration}
        generated += 1
        log(f"Audio: {item.slug} ok in {time.monotonic() - item_started:.1f}s")

    _prune_orphans(audio_dir, {item.slug for item in items} - skip, cache_name, log)
    cache_path.write_text(json.dumps(new_cache, indent=2, ensure_ascii=False), encoding="utf-8")
    summary = f"Audio ({provider.name}): {generated} generated, {reused} reused, {skipped} skipped"
    if excluded:
        summary += f", {excluded} excluded (skip_slugs)"
    if deferred:
        summary += f", {deferred} deferred (batch_size={batch_size})"
    log(summary + ".")
    return results


def _prune_orphans(audio_dir: Path, keep_slugs: set[str], cache_name: str, log) -> None:
    """Delete audio files for articles that no longer exist."""
    for path in audio_dir.iterdir():
        if not path.is_file() or path.name == cache_name:
            continue
        if path.suffix.lower() in {".mp3", ".wav"} and path.stem not in keep_slugs:
            path.unlink(missing_ok=True)
            log(f"Audio: removed orphaned {path.name}")
