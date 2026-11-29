"""Text-to-speech via Piper (https://github.com/OHF-Voice/piper1-gpl).

Piper voices are two files with the same base name: ``<voice>.onnx`` and ``<voice>.onnx.json``. They are not part of
the ``piper-tts`` package; see install.sh for how they are downloaded into ``Settings.tts_data_dir``.
"""
import re
import sys
from asyncio import create_subprocess_exec, wait_for
from asyncio.subprocess import DEVNULL, PIPE
from pathlib import Path

from settings import Settings

# Telegram command names may only contain lowercase letters, digits and underscores (max. 32 characters).
_COMMAND_NAME_PATTERN = re.compile(r"[^a-z0-9_]+")


class TTSError(Exception):
    pass


def command_name(voice: str) -> str:
    """The Telegram command for a Piper voice, e.g. "en_US-lessac-medium" -> "lessac"."""
    parts = voice.split("-")
    name = parts[1] if len(parts) >= 3 else voice
    return _COMMAND_NAME_PATTERN.sub("_", name.lower()).strip("_")[:32]


def voice_files_exist(voice: str) -> bool:
    model = Path(Settings.tts_data_dir) / f"{voice}.onnx"
    return model.is_file() and model.with_suffix(".onnx.json").is_file()


async def synthesize(voice: str, text: str, output_path: Path) -> None:
    """Write ``text`` spoken in ``voice`` to a WAV file. Raises TTSError on any failure."""
    if not voice_files_exist(voice):
        raise TTSError(f"Voice files for {voice} not found in {Settings.tts_data_dir}")

    try:
        process = await create_subprocess_exec(
            sys.executable, "-m", "piper",
            "-m", voice,
            "--data-dir", Settings.tts_data_dir,
            "-f", str(output_path),
            "--", text,  # "--" stops text starting with "-" from being read as an option
            stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE,
        )
    except OSError as e:
        raise TTSError(f"Could not start Piper: {e}") from e

    try:
        _, stderr = await wait_for(process.communicate(), timeout=Settings.tts_timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise TTSError(f"Piper took longer than {Settings.tts_timeout}s") from None

    if process.returncode != 0:
        raise TTSError(f"Piper exited with code {process.returncode}: {stderr.decode(errors='replace')[-500:]}")
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TTSError("Piper produced no audio")
