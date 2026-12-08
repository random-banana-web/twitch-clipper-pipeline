"""
Deepgram Transcription Client (Stage 2)
Calls Deepgram Pre-recorded API (nova-2/nova-3) with word-level timestamps,
with fallback to local faster-whisper if configured.
"""
from __future__ import annotations

import functools
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
import config

def transcribe_deepgram(
    media_path: Path,
    api_key: str | None = None,
    model: str = config.DEEPGRAM_MODEL,
) -> list[tuple[str, float, float]]:
    """
    Transcribes audio/video file using Deepgram's pre-recorded API.
    Deepgram supports video files directly (MP4, TS, MKV, etc.).
    Returns a list of (WORD, start_sec, end_sec).
    """
    key = api_key or config.DEEPGRAM_API_KEY
    if not key:
        print("[Deepgram] DEEPGRAM_API_KEY is not set.")
        return []

    if not media_path.exists():
        print(f"[Deepgram] Media file not found: {media_path}")
        return []

    # API Endpoint: https://api.deepgram.com/v1/listen
    params = {
        "model": model,
        "smart_format": "true",
        "punctuate": "true",
        "vad_events": "true",
    }
    url = f"https://api.deepgram.com/v1/listen?{urllib.parse.urlencode(params)}"

    file_size_mb = media_path.stat().st_size / (1024 * 1024)
    print(f"[Deepgram] Sending {media_path.name} ({file_size_mb:.1f} MB) to Deepgram ({model})...")

    # Read binary payload
    with open(media_path, "rb") as f:
        payload = f.read()

    # Determine Content-Type based on extension
    content_type = "video/mp4"
    if media_path.suffix.lower() in (".ts", ".mpeg"):
        content_type = "video/mp2t"
    elif media_path.suffix.lower() in (".wav", ".mp3", ".aac", ".ogg", ".m4a"):
        content_type = f"audio/{media_path.suffix.lstrip('.')}"

    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Token {key}",
            "Content-Type": content_type,
        },
        method="POST",
    )

    data = None
    retry_delays = (5, 15, 30)
    for attempt in range(len(retry_delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                res_body = response.read().decode("utf-8")
                data = json.loads(res_body)
                break
        except urllib.error.HTTPError as e:
            err_msg = e.read().decode("utf-8", errors="ignore")
            print(f"[Deepgram HTTP Error {e.code}]: {err_msg}")
            return []
        except Exception as e:
            if attempt < len(retry_delays):
                wait_s = retry_delays[attempt]
                print(f"[Deepgram Error]: {e} — retrying in {wait_s}s...")
                time.sleep(wait_s)
            else:
                print(f"[Deepgram Error]: {e} — out of retries.")
                return []

    if data is None:
        return []

    # Extract word timestamps from results
    try:
        channels = data.get("results", {}).get("channels", [])
        if not channels:
            return []
        words_data = channels[0].get("alternatives", [{}])[0].get("words", [])
    except (IndexError, KeyError):
        return []

    words: list[tuple[str, float, float]] = []
    for item in words_data:
        w_text = item.get("punctuated_word") or item.get("word") or ""
        clean = w_text.strip()
        start = float(item.get("start", 0.0))
        end = float(item.get("end", 0.0))
        if clean:
            words.append((clean.upper(), start, end))

    print(f"[Deepgram] Successfully transcribed {len(words)} words.")
    return words


def transcribe_whisper_fallback(video_path: Path) -> list[tuple[str, float, float]]:
    """
    Offline fallback using faster-whisper (CPU int8, small.en model, with VAD and initial prompt).
    """
    try:
        import av

        def _compat_av_open(orig_open, *args, **kwargs):
            try:
                return orig_open(*args, **kwargs)
            except TypeError as e:
                if "metadata_errors" in str(e):
                    kwargs.pop("metadata_errors", None)
                    return orig_open(*args, **kwargs)
                raise

        av.open = functools.partial(_compat_av_open, av.open)
        from faster_whisper import WhisperModel
    except ImportError:
        print("[Whisper] faster-whisper not installed; skipping fallback.")
        return []

    try:
        print("[Whisper Fallback] Transcribing audio with faster-whisper small.en on CPU...")
        model = WhisperModel(
            "small.en",
            device="cpu",
            compute_type="int8",
            local_files_only=True,
        )
        segments, _ = model.transcribe(
            str(video_path),
            word_timestamps=True,
            vad_filter=True,
            initial_prompt="Live stream commentary and dialogue.",
        )

        words: list[tuple[str, float, float]] = []
        for seg in segments:
            if seg.words:
                for w in seg.words:
                    clean = w.word.strip()
                    if clean:
                        words.append((clean.upper(), w.start, w.end))
        return words
    except Exception as e:
        print(f"[Whisper Fallback Error]: {e}")
        return []


def transcribe_media(media_path: Path) -> list[tuple[str, float, float]]:
    """
    Unified transcriber: tries Deepgram first; falls back to faster-whisper if configured.
    """
    if config.DEEPGRAM_API_KEY:
        words = transcribe_deepgram(media_path)
        if words:
            return words
        print("[Deepgram] Returned empty or failed. Attempting local Whisper fallback...")

    # Fallback to local whisper if available
    return transcribe_whisper_fallback(media_path)
