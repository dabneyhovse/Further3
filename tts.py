
import re
from asyncio import create_subprocess_exec, wait_for, to_thread
from asyncio.subprocess import DEVNULL, PIPE
from pathlib import Path
from sys import stderr
from threading import Lock

from settings import Settings


class TTSError(Exception):
    pass


class UnknownVoiceError(TTSError):
    pass


async def _run_espeak(*arguments: str) -> tuple[bytes, bytes]:
    """Run espeak-ng and return its (stdout, stderr). Raises TTSError on any failure."""
    try:
        process = await create_subprocess_exec(
            "espeak-ng", *arguments,
            stdin=DEVNULL, stdout=PIPE, stderr=PIPE,
        )
    except OSError as e:
        raise TTSError(f"Could not start espeak-ng (is it installed?): {e}") from e

    try:
        stdout, stderr = await wait_for(process.communicate(), timeout=Settings.tts_timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise TTSError(f"espeak-ng took longer than {Settings.tts_timeout}s") from None

    if process.returncode != 0:
        raise TTSError(f"espeak-ng exited with code {process.returncode}: {stderr.decode(errors='replace')[-500:]}")
    return stdout, stderr


def parse_voices(espeak_output: str) -> dict[str, str]:
    """Language code -> name, from the table printed by ``espeak-ng --voices``. Short codes such as ``fr`` (listed
    in the last column as, e.g., ``(fr 5)``) are included too.

    Columns: Pty, Language, Age/Gender, VoiceName, File, Other Languages
    """
    voices: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for line in espeak_output.splitlines()[1:]:  # The first line is the header
        columns = line.split()
        if len(columns) >= 4:
            name = columns[3].replace("_", " ")
            voices[columns[1].lower()] = name
            for alias in re.findall(r"\(([^\s()]+)\s+\d+\)", line):
                aliases.setdefault(alias.lower(), name)
    return {**aliases, **voices}  # A full code beats an alias with the same spelling


_voices: dict[str, str] | None = None


async def list_voices() -> dict[str, str]:
    """Every language espeak-ng can speak, as language code -> name"""
    global _voices
    if _voices is None:
        stdout, _ = await _run_espeak("--voices")
        _voices = parse_voices(stdout.decode(errors="replace"))
    return _voices


async def check_voice(voice: str) -> str:
    """Return ``voice`` (a language code, optionally with a variant such as ``fr`` or ``en-gb+f3``) if espeak-ng has
    it. Raises UnknownVoiceError if not."""
    voice = voice.lower()
    if not re.fullmatch(r"[a-z0-9-]+(\+[a-z0-9]+)?", voice) or voice.split("+")[0] not in await list_voices():
        raise UnknownVoiceError(voice)
    return voice


_language_identifier = None  # Loaded on first use, as it takes a moment


def _detect_language(text: str) -> str | None:
    global _language_identifier
    # Chinese and Japanese are told apart by their characters: the detector takes short Chinese for Cantonese etc.,
    # and kanji-heavy Japanese for Chinese. Kana only occur in Japanese.
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if 2 * len(re.findall(r"[\u3400-\u9fff]", text)) > sum(character.isalpha() for character in text):
        return "zh"  # Mostly Han characters. (Cantonese needs /tts {yue})
    try:
        if _language_identifier is None:
            from py3langid.langid import LanguageIdentifier, MODEL_DIR, MODEL_FILE
            _language_identifier = LanguageIdentifier.from_modelpath(Path(MODEL_DIR) / MODEL_FILE, norm_probs=True)
    except ImportError:  # py3langid isn't installed: no automatic detection
        return None
    language, confidence = _language_identifier.classify(text)
    return language if confidence >= Settings.tts_detection_confidence else None


async def detect_voice(text: str) -> str | None:
    """The voice for the language ``text`` is written in, or None to use the default voice: when the language is the
    default's, unclear (short texts often are), or not one espeak-ng speaks."""
    if not Settings.tts_detect_language:
        return None
    language = await to_thread(_detect_language, text)
    if language is None or language == re.split(r"[-+]", Settings.tts_voice)[0].lower():
        return None
    try:
        return await check_voice(language)
    except UnknownVoiceError:
        return None


_kana_converter = None  # Loaded on first use


def _to_kana(text: str) -> str:
    """Japanese text with the kanji replaced by their readings in hiragana, since espeak-ng can't read kanji"""
    global _kana_converter
    try:
        if _kana_converter is None:
            from pykakasi import kakasi
            _kana_converter = kakasi()
    except ImportError:  # pykakasi isn't installed: leave the kanji for espeak-ng to skip
        print("TTS: pykakasi is not installed, so kanji can't be read (pip install pykakasi)", file=stderr)
        return text
    return " ".join(word["hira"] for word in _kana_converter.convert(text))


async def synthesize(text: str, output_path: Path, voice: str | None = None) -> None:
    """Write ``text`` spoken aloud to a WAV file. Raises TTSError on any failure."""
    voice = voice or Settings.tts_voice
    if re.split(r"[-+]", voice)[0].lower() == "ja":
        text = await to_thread(_to_kana, text)
    await _run_espeak(
        "-v", voice,
        "-s", str(Settings.tts_speed),
        "-w", str(output_path),
        "--", text,
    )
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TTSError("espeak-ng produced no audio")


# Kokoro, a natural-sounding neural voice: language code -> (language for the phonemes, voice)
KOKORO_VOICES: dict[str, tuple[str, str]] = {
    "en": ("en-us", "af_heart"), "en-us": ("en-us", "af_heart"), "en-gb": ("en-gb", "bf_emma"),
    "ja": ("ja", "jf_alpha"), "zh": ("cmn", "zf_xiaobei"), "cmn": ("cmn", "zf_xiaobei"),
    "es": ("es", "ef_dora"), "fr": ("fr-fr", "ff_siwis"), "hi": ("hi", "hf_alpha"),
    "it": ("it", "if_sara"), "pt": ("pt-br", "pf_dora"), "pt-br": ("pt-br", "pf_dora"),
}

_kokoro = None  # Loaded on first use: the model is large
_kokoro_lock = Lock()


def _load_kokoro():
    global _kokoro
    with _kokoro_lock:
        if _kokoro is None:
            try:
                from kokoro_onnx import Kokoro
            except ImportError as e:
                raise TTSError("kokoro-onnx isn't installed (pip install kokoro-onnx soundfile)") from e
            for path in (Path(Settings.kokoro_model_path), Path(Settings.kokoro_voices_path)):
                if not path.is_file():
                    raise TTSError(f"Kokoro file not found: {path}")
            _kokoro = Kokoro(Settings.kokoro_model_path, Settings.kokoro_voices_path)
        return _kokoro


def check_kokoro_language(language: str) -> str:
    """Return ``language`` (lower case) if Kokoro speaks it. Raises UnknownVoiceError if not."""
    language = language.lower()
    if language not in KOKORO_VOICES:
        raise UnknownVoiceError(language)
    return language


def _synthesize_kokoro(text: str, output_path: Path, language: str) -> None:
    try:
        import soundfile
    except ImportError as e:
        raise TTSError("soundfile isn't installed (pip install kokoro-onnx soundfile)") from e
    phoneme_language, voice = KOKORO_VOICES[language]
    if phoneme_language == "ja":
        text = _to_kana(text)
    samples, sample_rate = _load_kokoro().create(text, voice=voice, speed=Settings.kokoro_speed, lang=phoneme_language)
    soundfile.write(output_path, samples, sample_rate)


async def synthesize_kokoro(text: str, output_path: Path, language: str | None = None) -> None:
    """Write ``text`` spoken aloud, in a natural voice, to a WAV file. ``language`` is a key of KOKORO_VOICES; if it's
    None, the text's language is detected (English when unsure). Raises TTSError on any failure."""
    if language is None:
        detected = None
        if Settings.tts_detect_language:
            detected = await to_thread(_detect_language, text)
        language = detected or "en"
    language = check_kokoro_language(language)
    try:
        await wait_for(to_thread(_synthesize_kokoro, text, output_path, language), timeout=Settings.kokoro_timeout)
    except TimeoutError:
        raise TTSError(f"Kokoro took longer than {Settings.kokoro_timeout}s") from None
    except TTSError:
        raise
    except Exception as e:  # The model or its libraries failed
        raise TTSError(f"Kokoro failed: {e}") from e
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TTSError("Kokoro produced no audio")
