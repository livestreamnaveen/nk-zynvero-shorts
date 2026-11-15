"""Text-to-speech engines. Every engine returns audio plus per-word timings (native when the engine
provides them, otherwise from an aligner or an estimate) so captions land exactly on the voice.

  edge        Microsoft neural voices — free, no key, 320+ voices in 75 languages, native word timings (default)
  openai      OpenAI gpt-4o-mini-tts / tts-1-hd (OPENAI_API_KEY)
  elevenlabs  ElevenLabs premium voices, native timings (ELEVENLABS_API_KEY)
  kokoro      Kokoro-82M open-weight model, runs locally (pip install kokoro soundfile)
  coqui       Coqui TTS models, runs locally (pip install coqui-tts)
  system      The OS voice (macOS `say`, Linux espeak-ng, Windows SAPI) — offline
  silent      No voice; for layout previews and tests
"""

from __future__ import annotations

import base64
import logging
import os
import re
import random
import subprocess
import sys
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

from . import ffmpeg
from .config import Settings
from .timing import Word, estimate_timings, tokenize, transfer_timings
from .utils import PermanentError, http, raise_for_status, with_retries

log = logging.getLogger("purffle")

# Hand-picked, natural-sounding default voices per language (edge-tts). Override with TTS_VOICE.
EDGE_VOICES = {
    "en": "en-US-AndrewMultilingualNeural", "es": "es-MX-JorgeNeural", "fr": "fr-FR-HenriNeural",
    "de": "de-DE-ConradNeural", "it": "it-IT-DiegoNeural", "pt": "pt-BR-AntonioNeural",
    "hi": "hi-IN-MadhurNeural", "ta": "ta-IN-ValluvarNeural", "te": "te-IN-MohanNeural",
    "bn": "bn-IN-BashkarNeural", "mr": "mr-IN-ManoharNeural", "ur": "ur-PK-AsadNeural",
    "ar": "ar-SA-HamedNeural", "ru": "ru-RU-DmitryNeural", "ja": "ja-JP-KeitaNeural",
    "ko": "ko-KR-InJoonNeural", "zh": "zh-CN-YunxiNeural", "id": "id-ID-ArdiNeural",
    "tr": "tr-TR-AhmetNeural", "nl": "nl-NL-MaartenNeural", "pl": "pl-PL-MarekNeural",
    "vi": "vi-VN-NamMinhNeural", "th": "th-TH-NiwatNeural", "fil": "fil-PH-AngeloNeural",
    "uk": "uk-UA-OstapNeural", "sv": "sv-SE-MattiasNeural",
}
KOKORO_LANG = {"en": ("a", "am_michael"), "es": ("e", "em_alex"), "fr": ("f", "ff_siwis"),
               "hi": ("h", "hm_omega"), "it": ("i", "im_nicola"), "ja": ("j", "jm_kumo"),
               "pt": ("p", "pm_alex"), "zh": ("z", "zm_yunxi")}


@dataclass
class Speech:
    audio: Path
    words: list[Word]
    duration: float
    engine: str
    voice: str
    timing: str  # native | aligned | estimated


def _pick_voice(settings: Settings, default: str) -> str:
    voices = [v.strip() for v in settings.tts_voice.split(",") if v.strip()]
    return random.choice(voices) if voices else default


def _rate_multiplier(rate: str) -> float:
    try:
        return 1.0 + float(rate.strip().rstrip("%")) / 100.0
    except ValueError:
        return 1.0


# ------------------------------------------------------------------------------------------ engines
def _edge(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    try:
        import edge_tts
    except ImportError as e:
        raise PermanentError("edge-tts is not installed:  pip install edge-tts") from e
    voice = _pick_voice(settings, EDGE_VOICES.get(settings.language, EDGE_VOICES["en"]))
    path = out / "voice.mp3"

    def _do(part: str, dest: Path) -> list[Word]:
        words: list[Word] = []
        # short timeouts: when Edge hangs (it did for whole runs on Nov 14-15) a quick retry beats a 75-800 s wait
        comm = edge_tts.Communicate(part, voice, rate=settings.tts_rate, boundary="WordBoundary",
                                    connect_timeout=10, receive_timeout=25)
        with open(dest, "wb") as f:
            for chunk in comm.stream_sync():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    start = chunk["offset"] / 1e7
                    words.append(Word(chunk["text"], start, start + chunk["duration"] / 1e7))
        if dest.stat().st_size == 0:
            raise RuntimeError("edge-tts returned no audio")
        return words

    parts = _chunks(text, int(os.getenv("EDGE_CHUNK_WORDS") or 220))
    if len(parts) == 1:
        words = with_retries(lambda: _do(text, path), attempts=3, label=f"edge-tts {voice}")
        return path, words, voice
    # long narration (weekly video): voice it in ~220-word pieces, each retried on its own, then join them
    files, words, offset = [], [], 0.0
    for k, part in enumerate(parts):
        dest = out / f"voice_part{k:02d}.mp3"
        pw = with_retries(lambda: _do(part, dest), attempts=4, label=f"edge-tts {voice} part {k + 1}/{len(parts)}")
        words += [Word(w.text, w.start + offset, w.end + offset) for w in pw]
        offset += ffmpeg.duration(dest)
        files.append(dest)
    lst = out / "voice_parts.txt"
    lst.write_text("".join(f"file '{f.name}'\n" for f in files))
    subprocess.run([ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(lst), "-c", "copy", str(path)], check=True, cwd=str(out))
    log.info("Edge voice: %d parts joined (%.0fs)", len(parts), offset)
    return path, words, voice


def _chunks(text: str, max_words: int) -> list[str]:
    """Split at sentence ends into pieces of at most ~max_words words."""
    sents = re.split(r"(?<=[.!?])\s+", text.strip())
    out, cur = [], []
    for st in sents:
        if cur and len(" ".join(cur + [st]).split()) > max_words:
            out.append(" ".join(cur))
            cur = []
        cur.append(st)
    if cur:
        out.append(" ".join(cur))
    return out or [text]


def _openai(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    if not settings.openai_api_key:
        raise PermanentError("TTS_ENGINE=openai needs OPENAI_API_KEY")
    model = settings.tts_model or "gpt-4o-mini-tts"
    voice = _pick_voice(settings, "onyx")
    body = {"model": model, "voice": voice, "input": text, "response_format": "mp3"}
    if model.startswith("gpt-4o"):
        body["instructions"] = settings.tts_instructions
    else:
        body["speed"] = max(0.25, min(4.0, _rate_multiplier(settings.tts_rate)))
    path = out / "voice.mp3"

    def _do():
        r = http().post("https://api.openai.com/v1/audio/speech", json=body, timeout=180,
                        headers={"Authorization": f"Bearer {settings.openai_api_key}"})
        raise_for_status(r, "OpenAI TTS")
        path.write_bytes(r.content)

    with_retries(_do, attempts=3, label="OpenAI TTS")
    return path, [], voice


def _elevenlabs(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    if not settings.elevenlabs_api_key:
        raise PermanentError("TTS_ENGINE=elevenlabs needs ELEVENLABS_API_KEY")
    voice = _pick_voice(settings, "pNInz6obpgDQGcFmaJgB")  # "Adam" premade voice; use any voice id
    model = settings.tts_model or "eleven_multilingual_v2"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps?output_format=mp3_44100_128"
    path = out / "voice.mp3"

    def _do():
        r = http().post(url, timeout=180, headers={"xi-api-key": settings.elevenlabs_api_key},
                        json={"text": text, "model_id": model,
                              "voice_settings": {"stability": 0.45, "similarity_boost": 0.8, "style": 0.3}})
        raise_for_status(r, "ElevenLabs TTS")
        return r.json()

    data = with_retries(_do, attempts=3, label="ElevenLabs TTS")
    path.write_bytes(base64.b64decode(data["audio_base64"]))
    al = data.get("alignment") or data.get("normalized_alignment") or {}
    words: list[Word] = []
    cur, cs, prev_e = "", 0.0, 0.0
    for ch, s, e in zip(al.get("characters", []), al.get("character_start_times_seconds", []),
                        al.get("character_end_times_seconds", [])):
        if ch.isspace():
            if cur:
                words.append(Word(cur, cs, prev_e))
            cur = ""
            continue
        if not cur:
            cs = s
        cur += ch
        prev_e = e
    if cur:
        words.append(Word(cur, cs, prev_e))
    return path, words, voice


_model_lock = threading.Lock()
_model_cache: dict[str, object] = {}


def _kokoro(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    try:
        import numpy as np
        from kokoro import KPipeline
    except ImportError as e:
        raise PermanentError("TTS_ENGINE=kokoro needs:  pip install kokoro soundfile") from e
    lang_code, default_voice = KOKORO_LANG.get(settings.language, KOKORO_LANG["en"])
    voice = _pick_voice(settings, default_voice)
    with _model_lock:
        pipe = _model_cache.get(f"kokoro-{lang_code}")
        if pipe is None:
            pipe = _model_cache[f"kokoro-{lang_code}"] = KPipeline(lang_code=lang_code)
        parts = [np.asarray(audio, dtype=np.float32)
                 for _, _, audio in pipe(text, voice=voice, speed=_rate_multiplier(settings.tts_rate))]
    if not parts:
        raise RuntimeError("kokoro produced no audio")
    pcm = (np.clip(np.concatenate(parts), -1, 1) * 32767).astype("<i2")
    path = out / "voice.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm.tobytes())
    return path, [], voice


def _coqui(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    try:
        from TTS.api import TTS
    except ImportError as e:
        raise PermanentError("TTS_ENGINE=coqui needs:  pip install coqui-tts") from e
    model = settings.tts_model or "tts_models/en/ljspeech/vits"
    path = out / "voice.wav"
    with _model_lock:
        tts = _model_cache.get(model)
        if tts is None:
            tts = _model_cache[model] = TTS(model_name=model)
        tts.tts_to_file(text=text, file_path=str(path))
    return path, [], model


def _system(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    txt = out / "voice.txt"
    txt.write_text(text, encoding="utf-8")
    voice = settings.tts_voice or ""
    if sys.platform == "darwin":
        raw = out / "voice.aiff"
        cmd = ["say", "-r", str(int(185 * _rate_multiplier(settings.tts_rate))), "-o", str(raw), "-f", str(txt)]
        if voice:
            cmd[1:1] = ["-v", voice]
    elif sys.platform.startswith("win"):
        raw = out / "voice.wav"
        ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.SetOutputToWaveFile('{raw}'); $s.Speak([IO.File]::ReadAllText('{txt}')); $s.Dispose()")
        cmd = ["powershell", "-NoProfile", "-Command", ps]
    else:
        raw = out / "voice.wav"
        exe = "espeak-ng"
        cmd = [exe, "-v", voice or settings.language, "-s", str(int(165 * _rate_multiplier(settings.tts_rate))),
               "-w", str(raw), "-f", str(txt)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except FileNotFoundError as e:
        raise PermanentError(f"System voice not available ({cmd[0]} missing). On Linux: apt install espeak-ng") from e
    return raw, [], voice or "system-default"


def _silent(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    seconds = max(2.0, len(tokenize(text)) / 2.6)
    path = out / "voice.wav"
    ffmpeg.run(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", f"{seconds:.2f}", str(path)],
               label="silent-voice")
    return path, [], "silent"


def _gemini(text: str, out: Path, settings: Settings) -> tuple[Path, list[Word], str]:
    """Google Gemini TTS (free tier with a GEMINI_API_KEY). Returns 24 kHz PCM, converted to WAV; no word timings,
    so captions are aligned afterwards (faster-whisper). Any failure -> the pipeline falls back to Edge."""
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        raise PermanentError("TTS_ENGINE=gemini needs GEMINI_API_KEY")
    model = os.getenv("GEMINI_TTS_MODEL") or "gemini-3.8-flash-tts"
    voice = os.getenv("GEMINI_TTS_VOICE") or "Charon"
    # No spoken style prompt by default: Gemini sometimes READ the instruction aloud ("Read this like a documentary
    # narrator...") - the Oct 23 PS2 Short shipped with it. Plain text only; GEMINI_TTS_STYLE can opt back in.
    style = (os.getenv("GEMINI_TTS_STYLE") or "").strip()
    body = {"contents": [{"parts": [{"text": f"{style}:\n\n{text}" if style else text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    pcm = out / "voice.pcm"
    path = out / "voice.wav"

    def _do():
        r = http().post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        json=body, timeout=180, headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        raise_for_status(r, "Gemini TTS")
        part = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
        pcm.write_bytes(base64.b64decode(part["data"]))
        rate = re.search(r"rate=(\d+)", part.get("mimeType", "")) or None
        sr = rate.group(1) if rate else "24000"
        subprocess.run([ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-f", "s16le", "-ar", sr,
                        "-ac", "1", "-i", str(pcm), str(path)], check=True)

    with_retries(_do, attempts=2, label="Gemini TTS")
    return path, [], f"gemini:{voice}"


_ENGINE_FUNCS = {"edge": _edge, "gemini": _gemini, "openai": _openai, "elevenlabs": _elevenlabs, "kokoro": _kokoro,
                 "coqui": _coqui, "system": _system, "silent": _silent}


# ------------------------------------------------------------------------------------------ aligners
def _align_faster_whisper(audio: Path, language: str) -> list[Word]:
    from faster_whisper import WhisperModel  # optional dependency
    with _model_lock:
        model = _model_cache.get("whisper")
        if model is None:
            model = _model_cache["whisper"] = WhisperModel("base", device="auto", compute_type="int8")
        # decode with our own ffmpeg (16 kHz mono float) instead of faster-whisper's PyAV reader, which breaks
        # with newer PyAV versions ("open() got an unexpected keyword argument 'metadata_errors'")
        import numpy as np
        raw = subprocess.run([ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(audio), "-f", "s16le",
                              "-ac", "1", "-ar", "16000", "-"], capture_output=True, check=True).stdout
        samples = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
        segments, _ = model.transcribe(samples, language=language, word_timestamps=True)
        return [Word(w.word.strip(), w.start, w.end) for seg in segments for w in (seg.words or [])]


def _align_openai(audio: Path, language: str, api_key: str) -> list[Word]:
    with open(audio, "rb") as f:
        r = http().post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            data={"model": "whisper-1", "response_format": "verbose_json", "language": language,
                  "timestamp_granularities[]": "word"},
            files={"file": (audio.name, f)}, timeout=180)
    raise_for_status(r, "OpenAI alignment")
    return [Word(w["word"], float(w["start"]), float(w["end"])) for w in r.json().get("words", [])]


def _align(audio: Path, settings: Settings) -> tuple[list[Word], str]:
    mode = settings.align
    if mode == "none":
        return [], "estimated"
    lang = settings.language.split("-")[0]
    if mode in ("auto", "faster-whisper"):
        try:
            return _align_faster_whisper(audio, lang), "aligned"
        except ImportError:
            if mode == "faster-whisper":
                log.warning("ALIGN=faster-whisper but it isn't installed (pip install faster-whisper)")
        except Exception as e:
            log.warning("faster-whisper alignment failed: %s", e)
    if mode == "openai" and settings.openai_api_key:
        try:
            return _align_openai(audio, lang, settings.openai_api_key), "aligned"
        except Exception as e:
            log.warning("OpenAI alignment failed: %s", e)
    return [], "estimated"


def synthesize(text: str, out_dir: Path, settings: Settings) -> Speech:
    """Speak ``text`` and return audio + one timed Word per script token."""
    engine = settings.tts_engine if settings.tts_engine in _ENGINE_FUNCS else "edge"
    out_dir.mkdir(parents=True, exist_ok=True)
    # hard time limit: a voice service that hangs (Edge did on Oct 13, twice for 2 hours) must not stall the run
    box: dict = {}

    def _run():
        try:
            box["r"] = _ENGINE_FUNCS[engine](text, out_dir, settings)
        except BaseException as e:  # noqa: BLE001 - passed back to the caller
            box["e"] = e
    th = threading.Thread(target=_run, daemon=True)
    th.start()
    # 150 s is plenty for a Short; a long video's narration (1,000+ words) needs more - scale with the text length
    limit = max(float(os.getenv("TTS_TIMEOUT") or 150), len(text.split()) * 0.45)
    th.join(limit)
    if th.is_alive():
        raise RuntimeError(f"voice engine '{engine}' did not answer within {limit:.0f}s")
    if "e" in box:
        raise box["e"]
    audio, native, voice = box["r"]
    dur = ffmpeg.duration(audio)
    if dur <= 0:
        raise RuntimeError(f"{engine} produced unreadable audio: {audio}")
    tokens = tokenize(text, settings.language)
    if native:
        words, timing = transfer_timings(tokens, native, dur), "native"
    elif engine == "silent":
        words, timing = estimate_timings(tokens, dur), "estimated"
    else:
        aligned, timing = _align(audio, settings)
        if not aligned and engine == "gemini":  # never publish captions that drift from the voice
            raise RuntimeError("Gemini voice: caption alignment failed; using the Edge voice instead")
        if aligned and engine == "gemini":  # the voice must say the script and nothing else (no read-out prompt)
            said = _said_words(" ".join(w.text for w in aligned))
            want = _said_words(" ".join(tokens))
            script = set(want)
            run, longest, worst = 0, 0, []
            for k, w in enumerate(said):  # a read-out prompt is a long RUN of words the script doesn't have;
                run = run + 1 if w not in script else 0  # single mishearings ('yamas', '5 949') are not
                if run > longest:
                    longest, worst = run, said[k - run + 1:k + 1]
            if len(said) > len(want) * 1.3 + 5 or longest >= 6:
                raise RuntimeError(f"Gemini voice said words that are not in the script ({' '.join(worst[:8])}); "
                                   "using the Edge voice instead")
        words = transfer_timings(tokens, aligned, dur) if aligned else estimate_timings(tokens, dur)
    if words and timing in ("native", "aligned"):
        audio, words, dur = add_pauses(audio, words, dur)
    log.info("Voice: %s/%s, %.1fs, %d words (%s timing)", engine, voice, dur, len(words), timing)
    return Speech(audio=audio, words=words, duration=dur, engine=engine, voice=voice, timing=timing)


_SPELL = {"metres": "meters", "metre": "meter", "kilometres": "kilometers", "kilometre": "kilometer",
          "centimetres": "centimeters", "tonnes": "tons", "tonne": "ton", "colour": "color", "centre": "center"}


def _said_words(text: str) -> list[str]:
    """Words for comparing a transcript with the script: digit groups joined ('5,949' / '5 949' -> '5949'),
    British/American spellings unified, punctuation dropped."""
    t = re.sub(r"(?<=\d)[,\s](?=\d{3}\b)", "", text.lower())
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return [_SPELL.get(w, w) for w in t.split()]


def tempo(audio: Path, words: list[Word], dur: float, factor: float) -> tuple[Path, list[Word], float]:
    """Speed the voice up slightly (factor <= 1.06 is inaudible) instead of skipping a Short that is a second too
    long. Word timings are scaled to match."""
    out = audio.with_name("voice_tempo.wav")
    subprocess.run([ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio),
                    "-filter:a", f"atempo={factor:.4f}", "-ar", "24000", "-ac", "1", str(out)], check=True)
    return out, [Word(w.text, w.start / factor, w.end / factor) for w in words], ffmpeg.duration(out)


def add_pauses(audio: Path, words: list[Word], dur: float) -> tuple[Path, list[Word], float]:
    """Neural voices barely pause at commas and full stops, so the narration sounds rushed and run-together.
    Insert real silence after every sentence end (PAUSE_SENTENCE, default 0.32 s) and comma/colon/semicolon
    (PAUSE_COMMA, default 0.14 s), cutting the audio at the word-end times and shifting the caption timings to match.
    Any problem -> the original audio is kept unchanged."""
    p_sent = float(os.getenv("PAUSE_SENTENCE") or 0.32)
    p_comma = float(os.getenv("PAUSE_COMMA") or 0.14)
    if p_sent <= 0 and p_comma <= 0:
        return audio, words, dur
    cuts = []  # (time, pause) after punctuated words, never after the very last word
    for i, w in enumerate(words[:-1]):
        tail = w.text.rstrip("\"'”’)]")
        pause = p_sent if tail.endswith((".", "!", "?", "…")) else p_comma if tail.endswith((",", ";", ":")) else 0
        if pause > 0:
            at = min(max(w.end, w.start), words[i + 1].start) if words[i + 1].start > w.start else w.end
            cuts.append((round(at, 3), pause))
    if not cuts:
        return audio, words, dur
    fit = float(os.getenv("PAUSE_FIT_SECONDS") or 0)  # Shorts: never let the pauses push the voice past the length limit
    room, want = fit - dur, sum(c[1] for c in cuts)
    if fit and want > room:
        if room < 0.5:
            return audio, words, dur
        scale = room / want
        cuts = [(t, round(p * scale, 3)) for t, p in cuts if p * scale >= 0.04]
        if not cuts:
            return audio, words, dur
    try:
        bounds = [0.0] + [c[0] for c in cuts] + [dur]
        parts, labels = [], []
        for k in range(len(bounds) - 1):
            a, b = bounds[k], bounds[k + 1]
            parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[s{k}]")
            labels.append(f"[s{k}]")
            if k < len(cuts):
                parts.append(f"aevalsrc=0:d={cuts[k][1]:.3f}:s=24000,aformat=channel_layouts=mono[z{k}]")
                labels.append(f"[z{k}]")
        graph = ";".join(parts) + ";" + "".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]"
        out = audio.with_name("voice_paced.wav")
        subprocess.run([ffmpeg.ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(audio),
                        "-filter_complex", graph, "-map", "[out]", "-ar", "24000", "-ac", "1", str(out)], check=True)
        shifted, k, extra = [], 0, 0.0
        for w in words:
            while k < len(cuts) and w.start >= cuts[k][0] - 1e-3:
                extra += cuts[k][1]
                k += 1
            shifted.append(Word(w.text, w.start + extra, w.end + extra))
        new_dur = ffmpeg.duration(out)
        log.info("Voice pacing: %d pauses added (+%.1fs)", len(cuts), new_dur - dur)
        return out, shifted, new_dur
    except Exception as e:
        log.warning("Voice pacing skipped: %s", str(e)[:120])
        return audio, words, dur


def list_edge_voices(language: str = "") -> list[dict]:
    import asyncio

    import edge_tts
    voices = asyncio.run(edge_tts.list_voices())
    if language:
        voices = [v for v in voices if v["Locale"].lower().startswith(language.lower())]
    return sorted(voices, key=lambda v: v["ShortName"])
