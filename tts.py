"""Text-to-speech via espeak-ng (a robotic formant synthesiser). Requires the ``espeak-ng`` program to be installed
(``sudo apt install espeak-ng``)."""
from asyncio import create_subprocess_exec, wait_for
from asyncio.subprocess import DEVNULL, PIPE
from pathlib import Path

from settings import Settings


class TTSError(Exception):
    pass


async def synthesize(text: str, output_path: Path) -> None:
    """Write ``text`` spoken aloud to a WAV file. Raises TTSError on any failure."""
    try:
        process = await create_subprocess_exec(
            "espeak-ng",
            "-v", Settings.tts_voice,
            "-s", str(Settings.tts_speed),
            "-w", str(output_path),
            "--", text,  # "--" stops text starting with "-" from being read as an option
            stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE,
        )
    except OSError as e:
        raise TTSError(f"Could not start espeak-ng (is it installed?): {e}") from e

    try:
        _, stderr = await wait_for(process.communicate(), timeout=Settings.tts_timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise TTSError(f"espeak-ng took longer than {Settings.tts_timeout}s") from None

    if process.returncode != 0:
        raise TTSError(f"espeak-ng exited with code {process.returncode}: {stderr.decode(errors='replace')[-500:]}")
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise TTSError("espeak-ng produced no audio")
