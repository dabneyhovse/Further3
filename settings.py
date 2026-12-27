from pathlib import Path

from persistent_singleton import persistent_singleton, PersistenceSource


@persistent_singleton(PersistenceSource.JSON, Path("store/admin_settings.json"))
class Settings:
    debug: bool = False

    # Bot config paths
    further_bot_token_path: str = "sensitive/further_bot_token.txt"
    supervisor_bot_token_path: str = "sensitive/supervisor_bot_token.txt"

    # User and chat registration
    registered_primary_chat_id: int
    owner_id: int
    comptroller_ids: list[int] = []

    # Volume control
    max_absolute_volume: float = 1
    hundred_percent_volume_value: float = 0.75

    # Times expressed as hours since midnight (e.g. 10:45 PM = 22.75)
    normal_quiet_hours_start_time: float = 22
    weekend_quiet_hours_start_time: float = 0
    quiet_hours_end_time: float = 7

    # Waiting refresh rates
    async_sleep_refresh_rate: float = 0.25
    download_lookahead: int = 1  # Songs to download ahead of the one playing; the rest wait their turn

    # Automated error recovery
    flood_control_buffer_time: float = 1
    max_telegram_flood_control_retries: int = 4

    # Hampter
    hampter_path: str | None = "audio_files/hampter.wav"

    # Text-to-speech (espeak-ng)
    tts_voice: str = "en-us"
    tts_speed: int = 175
    tts_max_characters: int = 1984
    tts_timeout: float = 30
    tts_ignores_quiet_hours: bool = True  # /tts may play during quiet hours
    tts_detect_language: bool = True  # Pick the voice from the text's language, unless /tts {code} says otherwise
    tts_detection_confidence: float = 0.5  # Below this (0 to 1) the text is read with tts_voice

    # /kokoro (natural voice; files from the kokoro-onnx releases, see install.sh)
    kokoro_model_path: str = "models/kokoro-v1.0.onnx"
    kokoro_voices_path: str = "models/voices-v1.0.bin"
    kokoro_speed: float = 1.0  # 0.5 to 2
    kokoro_timeout: float = 120  # The first use also loads the model

    # /delta
    delta_path: str | None = "audio_files/delta.mp3"
    delta_duration_seconds: float = 36000  # 10 hours
    delta_ignores_quiet_hours: bool = True  # /delta may play during quiet hours

    # Amogus
    amogus_ban_id: int

    # Yt-dlp
    # TODO: Set type to save
    ydl_opts = {
        'format': 'm4a/bestaudio/best',
        # ℹ️ See help(yt_dlp.postprocessor) for a list of available Postprocessors and their arguments
        'postprocessors': [{  # Extract audio using ffmpeg
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'm4a',
        }]
    }

    telegram_time_out_buffer_time: float = 1
    max_telegram_time_out_retries: int = 4
