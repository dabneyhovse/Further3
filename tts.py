
import re
from asyncio import create_subprocess_exec, wait_for, to_thread
from asyncio.subprocess import DEVNULL, PIPE
from pathlib import Path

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
    # Kana only occur in Japanese, whereas kanji-heavy Japanese looks like Chinese to the detector
    language = "ja" if re.search(r"[\u3040-\u30ff]", text) else await to_thread(_detect_language, text)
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
