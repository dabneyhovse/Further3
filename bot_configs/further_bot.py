from __future__ import annotations

from asyncio import Future
from datetime import timedelta, datetime
from math import log
from pathlib import Path
import re
from sys import stderr
from tempfile import TemporaryDirectory
from typing import cast, Callable, Awaitable

from telegram import User, Message, CallbackQuery, ChatPermissions, Audio, Update, InlineKeyboardButton, \
    InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import filters, ApplicationHandlerStop, ContextTypes
from yt_dlp.utils import DownloadError

import debugging
import opinions
import tts
from audio_processing import AudioProcessingSettings
from audio_queue import AudioQueue, AudioQueueElement
from audio_sources import AudioSource, yt_dlp_audio_source, describe_error
from audio_sources.telegram_file_audio_source import TelegramAudioSource
from audio_sources.yt_dlp_audio_source import YtDLPAudioSource
from bot_communication import UpwardsCommunication
from bot_config import BotConfig
from duration import Duration
from handler_context import UpdateHandlerContext, ApplicationHandlerContext
from message_edit_status_callback import format_add_video_status
from message_edit_status_callback.standard import StandardMessageEditStatusCallback
from quiet_hours import is_quiet_hours
from settings import Settings
from tree_message import TreeMessage
from user_selector import UserSelector, ChatTypeFlag, MembershipStatusFlag

BOT_TOKEN_FILE = Settings.further_bot_token_path

bot_config = BotConfig(
    BOT_TOKEN_FILE,
    persistence_file="store/further_persistence_store",
    resource_dir="downloads"
)


@bot_config.add_post_init_handler
async def post_init(context: ApplicationHandlerContext):
    context.bot_data.defaults.digital_volume = 30.0
    context.run_data.queue = AudioQueue()
    context.run_data.queue.on_delta_change = report_delta_state
    await context.run_data.queue.set_clamped_digital_volume(context.bot_data.digital_volume)

    debugging.listen()
    await bot_config.start_connection_listener()


async def report_delta_state(active: bool) -> None:
    """Tell the supervisor bot whether /delta is running, so that it can lock its commands too."""
    if bot_config.connection_listener is not None:
        await bot_config.connection_listener.send(UpwardsCommunication.DeltaState(active))


# def format_add_playlist_status(playlist: Playlist, user: User, postprocessing: AudioProcessingSettings,
#                                status: str) -> TreeMessage:
#     return TreeMessage.Sequence([
#         TreeMessage.Named("Queued playlist", TreeMessage.InlineCode(playlist.title)),
#         TreeMessage.Named("Owner", TreeMessage.InlineCode(playlist.owner)),
#         TreeMessage.Named("Queued by", TreeMessage.Text(user.name)),
#         TreeMessage.Named("Songs", TreeMessage.Text(str(count_iterable(playlist.videos)))),
#         TreeMessage.Named("Post-processing", TreeMessage.Text(str(postprocessing)))
#         if postprocessing else TreeMessage.Skip,
#         TreeMessage.Named("Status", TreeMessage.Text(status))
#     ])


def format_get_queue(queue: AudioQueue) -> TreeMessage:
    songs: list[AudioQueueElement] = [element for element in queue if not element.freed]
    return TreeMessage.Sequence([
        TreeMessage.Sequence([
            TreeMessage.Named("State", TreeMessage.Text(str(queue.state))),
            TreeMessage.Named("Songs", TreeMessage.Text(str(len(songs)))),
            TreeMessage.Named(
                "Remaining play time",
                TreeMessage.Text(str(
                    sum((element.duration for element in songs), start=Duration.zero()) + (
                        (
                                queue.current.duration -
                                Duration.from_timedelta(
                                    timedelta(milliseconds=queue.player.get_time())
                                ) / queue.current.processing.tempo_scale
                        )
                        if queue.state in [AudioQueue.State.PLAYING, AudioQueue.State.PAUSED] else
                        Duration.zero()

                    )
                )
                )
            )
        ]),
        TreeMessage.Named(
            "Current",
            format_add_video_status(queue.current.audio_source, None, queue.current.processing, None)
            if queue.current is not None and not queue.current.skipped else
            TreeMessage.Text("&lt;None&gt;")
        ),
        TreeMessage.Named(
            "Queue",
            TreeMessage.Sequence([
                TreeMessage.Sequence([
                    format_add_video_status(element.audio_source, None, element.processing, None)
                ])
                for element in queue if not element.skipped
            ]) if queue.queue else TreeMessage.Text("&lt;Empty&gt;")
        )
    ])


@bot_config.add_command_handler(
    ["help", "further_help"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.Or(
        UserSelector.ChatTypeIsIn(ChatTypeFlag.DM),
        UserSelector.MembershipStatusIsIn(MembershipStatusFlag.ADMINISTRATOR | MembershipStatusFlag.OWNER)
    )
)
async def get_help(context: UpdateHandlerContext):
    """Show this help message
    (Only available in DMs to reduce clutter)"""
    query_message_id: int = context.message.message_id

    await context.send_message(
        str(await bot_config.get_help(context)),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id)


@bot_config.add_command_handler(
    ["q", "queue", "queued"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False
)
async def get_queue(context: UpdateHandlerContext):
    """Show the queue"""
    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    await context.send_message(
        str(format_get_queue(context.run_data.queue)),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id)


async def parse_float(s: str, context: UpdateHandlerContext, query_message_id: int) -> float | None:
    try:
        out: float = float(s)
    except ValueError:
        await context.send_message(
            f"Couldn't parse float: \"{s}\"",
            parse_mode=ParseMode.HTML,
            reply_to_message_id=query_message_id)
        return None
    return out


async def parse_query(context: UpdateHandlerContext, query_message_id: int) -> \
        tuple[list[AudioSource], AudioProcessingSettings] | None:
    postprocessing: AudioProcessingSettings = AudioProcessingSettings()

    query_text: str = ""
    arg_text: str = ""
    for arg in context.args if context.args is not None else (
            context.message.text or context.message.caption or "").split():
        if arg[-1] == '}':
            arg_text += arg[:-1].lstrip("{")
            match [sub_arg.strip().lower() for sub_arg in arg_text.split(":")]:
                case ["pitch" | "freq" | "frequency" | "pitch shift" | "pitch adjust" | "freq shift" | "freq adjust" |
                      "frequency shift" | "frequency adjust", shift_str]:
                    shift: float | None = await parse_float(shift_str, context, query_message_id)
                    if shift is None:
                        return
                    if not -24 <= shift <= 24:
                        await context.send_message(
                            f"Max freq shift is 2 octaves",
                            parse_mode=ParseMode.HTML,
                            reply_to_message_id=query_message_id)
                        return
                    postprocessing.pitch_shift = shift
                case ["contract" | "quicken" | "time contract" | "speed" | "time scale" | "scale time" |
                      "contract time" | "speed scale" | "tempo scale" | "tempo" | "scale tempo" | "tempo adjust" |
                      "speed adjust" | "speed up" | "playback speed" | "playback rate" | "playback tempo", scale_str]:
                    scale: float | None = await parse_float(scale_str, context, query_message_id)
                    if scale is None:
                        return
                    if not 1 / 4 <= abs(scale) <= 4:
                        await context.send_message(
                            f"Time scale (absolute value) should be in the range [{1 / 4}, 4]",
                            parse_mode=ParseMode.HTML,
                            reply_to_message_id=query_message_id)
                        return
                    postprocessing.tempo_scale = scale
                case ["stretch" | "elongate" | "time stretch" | "slow" | "time slow" | "slow time" | "stretch time" |
                      "tempo slow" | "tempo" | "slow tempo" | "slow down", inv_scale_str]:
                    inv_scale: float | None = await parse_float(inv_scale_str, context, query_message_id)
                    if inv_scale is None:
                        return
                    if not 1 / 4 <= abs(inv_scale) <= 4:
                        await context.send_message(
                            f"Time stretch (absolute value) should be in the range [{1 / 4}, 4]",
                            parse_mode=ParseMode.HTML,
                            reply_to_message_id=query_message_id)
                        return
                    postprocessing.tempo_scale = 1 / inv_scale
                case ["nightcore" | "night-core" | "sped up" | "sped-up"]:
                    postprocessing.pitch_shift = 12 * log(1.35) / log(2)
                    postprocessing.tempo_scale = 1.35
                case ["loop" | "repeat"] | ["loop", "forever"]:
                    postprocessing.loop = True
                case ["echo"]:
                    postprocessing.echo = True
                case ["metal"]:
                    postprocessing.metal = True
                case ["reverb"]:
                    postprocessing.reverb = True
                case _:
                    await context.send_message(
                        f"Unknown postprocessing command: {arg_text}",
                        parse_mode=ParseMode.HTML,
                        reply_to_message_id=query_message_id)
                    return

            arg_text = ""
        elif arg_text or arg[0] == '{':
            if arg_text:
                arg_text += " "
            arg_text += arg.lstrip("{")
        else:
            if query_text:
                query_text += " "
            query_text += arg

    query_message: Message = context.message
    query_audio: Audio | None = query_message.audio

    audio_sources: list[AudioSource]

    if query_audio is None:
        try:
            audio_sources = await YtDLPAudioSource.from_query(yt_dlp_audio_source.Query.from_query_text(query_text))
        except YtDLPAudioSource.NothingFound:
            await context.send_message(
                "Couldn't find anything for that search",
                parse_mode=ParseMode.HTML,
                reply_to_message_id=query_message_id)
            return None
        except DownloadError as e:
            await context.send_message(
                f"Couldn't look that up: {describe_error(e)}",
                parse_mode=ParseMode.HTML,
                reply_to_message_id=query_message_id)
            return None
    else:
        audio_sources = [TelegramAudioSource(query_audio)]

    return audio_sources, postprocessing


async def queue_video(context: UpdateHandlerContext, audio_source: AudioSource, user: User, query_message_id: int,
                      postprocessing: AudioProcessingSettings, chat_id: int | None = None):
    # TODO: Make audio_source a future so that the bot replies immediately/
    message: Message = await context.send_message(str(
        format_add_video_status(audio_source, user, postprocessing, "Searching")),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id,
        chat_id=chat_id
    )
    download_resource = bot_config.resource_handler.claim()

    # TODO: Option for if it's part of a playlist
    message_edit_status_callback = StandardMessageEditStatusCallback(message, audio_source, user, postprocessing)

    queue_element: AudioQueueElement = AudioQueueElement(
        element_id=context.run_data.queue.get_id(),
        resource=download_resource,
        audio_source=audio_source,
        processing=postprocessing,
        message_setter=message_edit_status_callback,
        path=Future(),
        download_task=Future()
    )
    await context.run_data.queue.add(queue_element)


# @protect_from_telegram_flood_control(bot_config.connection_listener)
# @protect_from_telegram_timeout
# async def queue_playlist(context: UpdateHandlerContext, playlist: Playlist, user: User, query_message_id: int,
#                          postprocessing: AudioProcessingSettings):
#     message: Message = await context.send_message(
#         str(format_add_playlist_status(playlist, user, postprocessing, "Loading")),
#         parse_mode=ParseMode.HTML,
#         reply_to_message_id=query_message_id
#     )
#     for video in playlist.videos:
#         await queue_video(context, video, user, message.message_id, postprocessing, part_of_playlist=True)
#     await message.edit_text(
#         str(format_add_playlist_status(playlist, user, postprocessing, "Done loading")),
#         parse_mode=ParseMode.HTML
#     )


# Multi-song queue requests waiting for a Yes / No, by the id of the message that asked for them
pending_queue_requests: dict[int, tuple[list[AudioSource], AudioProcessingSettings, User]] = {}


async def enqueue_impl(context: UpdateHandlerContext):
    user: User = context.update.effective_user
    query_message_id: int = context.message.message_id

    parsed_query: tuple[AudioSource, AudioProcessingSettings] | None = await parse_query(context, query_message_id)

    if parsed_query is None:
        return

    audio_sources, postprocessing = parsed_query

    if len(audio_sources) > 1:
        pending_queue_requests[query_message_id] = (audio_sources, postprocessing, user)
        await context.send_message(
            f"You are about to queue {len(audio_sources)} songs. Are you sure you want to do this?",
            parse_mode=ParseMode.HTML,
            reply_to_message_id=query_message_id,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Yes", callback_data=("confirm_queue", query_message_id, True)),
                InlineKeyboardButton("No", callback_data=("confirm_queue", query_message_id, False))
            ]]))
    else:
        await opinions.be_opinionated(audio_sources[0].title, context)
        await queue_video(context, audio_sources[0], user, query_message_id, postprocessing)


@bot_config.add_command_handler(
    ["q", "queue", "add", "enqueue"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=True,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def enqueue(context: UpdateHandlerContext):
    """Add a song to the queue
    At present, you can pass this command a:
    - YouTube video link
    - YouTube Music song link
    - YouTube or YouTube Music playlist link (wip — may break because of Telegram api issues)
    - Search term for a YouTube video
    Optionally, you can also pass some audio pre-processing instructions:
    - "pitch shift" / "pitch adjust" / "freq shift" / etc.: shift the play-back pitch by a number of semitones
    - "speed" / "time contract" / "tempo" / etc.: scale the play-back tempo
    - "nightcore" ≈ (pitch shift: 5.12, speed: 1.35)
    - "echo"
    - "metal"
    - "reverb"
    Pass the post-processing instructions individually, surrounded by braces, before the link / search term.
    For example: <code>/q {speed: 1.5} {pitch shift: 2} microchip song</code>
    """
    await enqueue_impl(context)


@bot_config.add_command_handler(
    ["hampter"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def hampter(context: UpdateHandlerContext):
    """Hampter"""
    query_message: Message = context.message

    await context.run_data.queue.hampter()
    await query_message.set_reaction("👍")


@bot_config.add_command_handler(
    ["tts"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=True,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def speak(context: UpdateHandlerContext):
    """Speak the given text aloud in a robotic voice
    Usage: <code>/tts text to say</code>
    The language is detected automatically. To choose one yourself, start with its code in braces:
    <code>/tts {fr} Bonjour tout le monde</code> (<code>{en-gb+f3}</code> picks a variant).
    See /tts_languages for the codes. For a natural voice, see /kokoro.
    """
    async def synthesize(text: str, clip: Path, voice: str | None) -> None:
        await tts.synthesize(text, clip, voice or await tts.detect_voice(text))

    await speak_aloud(context, tts.check_voice, synthesize, "Unknown language. See /tts_languages for the codes.")


@bot_config.add_command_handler(
    ["kokoro"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=True,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def kokoro(context: UpdateHandlerContext):
    """Speak the given text aloud in a natural voice
    Usage: <code>/kokoro text to say</code>
    The language is detected automatically. To choose one yourself, start with its code in braces:
    <code>/kokoro {fr} Bonjour tout le monde</code>
    Languages: en, en-gb, ja, zh, es, fr, hi, it, pt. For others, see /tts.
    """
    async def check_language(language: str) -> str:
        return tts.check_kokoro_language(language)

    await speak_aloud(
        context, check_language, tts.synthesize_kokoro,
        "Kokoro can't speak that language. It knows: " + ", ".join(tts.KOKORO_VOICES) + ". For others, try /tts.")


async def speak_aloud(context: UpdateHandlerContext,
                      check_language: Callable[[str], Awaitable[str]],
                      synthesize: Callable[[str, Path, str | None], Awaitable[None]],
                      unknown_language_message: str):
    """Speak the command's text. A leading ``{code}`` picks the language; ``check_language`` validates it, and
    ``synthesize(text, wav_path, language_or_None)`` makes the audio."""
    query_message: Message = context.message
    text: str = " ".join(context.args).strip()

    async def say_unknown_language() -> None:
        await context.send_message(unknown_language_message, reply_to_message_id=query_message.message_id)

    language: str | None = None
    if language_match := re.fullmatch(r"\{([^{}\s]+)}\s*(.*)", text, re.DOTALL):
        try:
            language = await check_language(language_match.group(1))
        except tts.UnknownVoiceError:
            await say_unknown_language()
            return
        except tts.TTSError as e:
            print(f"TTS failed: {e}", file=stderr)
            await query_message.set_reaction("🙉")
            return
        text = language_match.group(2)

    if not text:
        await query_message.set_reaction(opinions.lol_emoji())
        return
    if len(text) > Settings.tts_max_characters:
        await context.send_message(
            f"Text is too long ({len(text)} characters, max. {Settings.tts_max_characters})",
            reply_to_message_id=query_message.message_id)
        return
    if is_quiet_hours() and not Settings.tts_ignores_quiet_hours:
        await query_message.set_reaction("🙊")
        return

    try:
        with TemporaryDirectory() as directory:
            clip: Path = Path(directory) / "speech.wav"
            await synthesize(text, clip, language)
            await query_message.set_reaction("👍")
            await context.run_data.queue.play_clip(clip, bypass_quiet_hours=Settings.tts_ignores_quiet_hours)
    except tts.UnknownVoiceError:  # The detected language isn't one the engine speaks
        await say_unknown_language()
    except tts.TTSError as e:
        print(f"TTS failed: {e}", file=stderr)
        await query_message.set_reaction("🙉")


@bot_config.add_command_handler(
    ["tts_languages"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def tts_languages(context: UpdateHandlerContext):
    """List the language codes that /tts understands"""
    try:
        voices: dict[str, str] = await tts.list_voices()
    except tts.TTSError as e:
        print(f"TTS failed: {e}", file=stderr)
        await context.message.set_reaction("🙉")
        return
    await context.send_message(
        "Use one in braces, e.g. <code>/tts {fr} Bonjour</code>\n" +
        "\n".join(f"<code>{code}</code> {name}" for code, name in sorted(voices.items())),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=context.message.message_id)


_EPSILON_COMMAND = re.compile(r"^/epsilon(@\w+)?(\s|$)", re.IGNORECASE)


@bot_config.add_update_gate
async def delta_gate(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Wouldn't you like to know?"""
    try:
        delta_active: bool = bot_config.run_data.queue.delta_active
    except (AttributeError, KeyError):  # Not started yet
        return
    if not delta_active:
        return
    message: Message | None = update.effective_message
    if message is not None and _EPSILON_COMMAND.match(message.text or message.caption or ""):
        return
    if update.callback_query is not None:
        await update.callback_query.answer()  # Only stops the button's loading spinner
    raise ApplicationHandlerStop


@bot_config.add_command_handler(
    ["delta"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def delta(context: UpdateHandlerContext):
    """Wouldn't you like to know?
    """
    query_message: Message = context.message
    if context.run_data.queue.delta_blocked_by_quiet_hours():
        await query_message.set_reaction("🙊")
        return
    if not Path(Settings.delta_path).is_file():
        print(f"/delta: {Settings.delta_path} does not exist", file=stderr)
        await query_message.set_reaction("🙉")
        return
    started: bool = await context.run_data.queue.start_delta(Settings.delta_path)
    await query_message.set_reaction("👍" if started else "🤷")


@bot_config.add_command_handler(
    ["epsilon"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.And(
        UserSelector.MembershipStatusIsIn(MembershipStatusFlag.OWNER | MembershipStatusFlag.ADMINISTRATOR),
        UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
    )
)
async def epsilon(context: UpdateHandlerContext):
    query_message: Message = context.message
    stopped: bool = await context.run_data.queue.end_delta()
    await query_message.set_reaction("👍" if stopped else "🤷")


@bot_config.add_callback_query_handler(...)
async def callback_query_handler(context: UpdateHandlerContext):
    query: CallbackQuery = context.update.callback_query
    button_name, *button_args = cast(tuple, query.data)
    match button_name:
        case "skip_button":
            await query.answer()
            user: User = context.update.effective_user
            await context.run_data.queue.skip_specific(user.name, button_args[0])
        case "confirm_queue":
            await answer_queue_confirmation(context, query, *button_args)
        case _:
            await query.answer()


async def answer_queue_confirmation(context: UpdateHandlerContext, query: CallbackQuery, request_id: int,
                                    confirmed: bool):
    request = pending_queue_requests.get(request_id)
    if request is None:
        await query.answer("This question has expired. Ask again.", show_alert=True)
        return
    audio_sources, postprocessing, user = request
    if context.update.effective_user.id != user.id:
        await query.answer(f"Only {user.name} can answer this", show_alert=True)
        return
    del pending_queue_requests[request_id]
    await query.answer()

    if not confirmed:
        await query.edit_message_text("Cancelled")
        return
    await query.edit_message_text(f"Queuing {len(audio_sources)} songs")

    async def queue_all() -> None:
        for audio_source in audio_sources:
            await queue_video(context, audio_source, user, request_id, postprocessing,
                              chat_id=query.message.chat_id)

    # In the background: this many messages take a while, and the bot should keep answering meanwhile
    context.application.create_task(queue_all())


@bot_config.add_command_handler(
    ["pause", "stop"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def pause(context: UpdateHandlerContext):
    """Pause playback"""
    query_message: Message = context.message
    await context.run_data.queue.pause()
    await query_message.set_reaction("👍")


@bot_config.add_command_handler(
    ["play", "resume", "unpause"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def resume(context: UpdateHandlerContext):
    """Resume (unpause) playback"""
    query_message: Message = context.message
    await context.run_data.queue.resume()
    await query_message.set_reaction("👍")


@bot_config.add_command_handler(
    "skip",
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def skip(context: UpdateHandlerContext):
    """Skip the currently playing (or paused) song"""
    query_message: Message = context.message
    user: User = context.update.effective_user
    result: bool = await context.run_data.queue.skip(user.name)
    await query_message.set_reaction("👍" if result else "🤷")


@bot_config.add_command_handler(
    ["skip_all", "clear", "skipall"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def skip_all(context: UpdateHandlerContext):
    """Skip all songs currently playing or in the queue"""
    query_message: Message = context.message
    user: User = context.update.effective_user
    await context.run_data.queue.skip_all(user.name)
    await query_message.set_reaction("👍")


@bot_config.add_command_handler(
    ["volume", "vol", "v"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=1,
    permissions=UserSelector.ChatIDIsIn([Settings.registered_primary_chat_id])
)
async def set_volume(context: UpdateHandlerContext):
    """Set the (digital) output volume (in percent)
    The volume should normally remain between 0 (silent) and 100 (the maximum "reasonable" volume).
    In some cases, depending on the current configuration, the volume can be set above 100%.
    Please do not set the volume above 100% without <i>very</i> good reason.
    """

    query_message: Message = context.message
    try:
        new_volume: float = float(context.args[0])
    except ValueError:
        await query_message.set_reaction(opinions.lol_emoji())
        return
    if new_volume < 0.0:
        await query_message.set_reaction(opinions.lol_emoji())
    else:
        result = await context.run_data.queue.set_digital_volume(new_volume)
        if result:
            await query_message.set_reaction("👍")
            context.bot_data.digital_volume = new_volume
        else:
            await query_message.set_reaction("🙉")


@bot_config.add_command_handler(
    ["volume", "vol", "v"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False
)
async def get_volume(context: UpdateHandlerContext):
    """Get the current (digital) output volume (in percent)"""

    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    await context.send_message(
        f"Current volume: {round(await context.run_data.queue.get_digital_volume())}",
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id)


# @bot_config.add_command_handler(
#     ["sys_volume", "sys_vol", "sys_v"],
#     filters=~filters.UpdateType.EDITED_MESSAGE,
#     has_args=1,
#     permissions=UserSelector.ChatIDIsIn(Settings.registered_chat_ids)
# )
# async def set_sys_volume(context: UpdateHandlerContext):
#     query_message: Message = context.message
#     try:
#         new_volume: float = float(context.args[0])
#     except ValueError:
#         await query_message.set_reaction(opinions.lol_emoji())
#         return
#     context.run_data.queue.set_sys_volume(new_volume)
#     await query_message.set_reaction("👍")
#
#
# @bot_config.add_command_handler(
#     ["sys_volume", "sys_vol", "sys_v"],
#     filters=~filters.UpdateType.EDITED_MESSAGE,
#     has_args=False
# )
# async def sys_volume(context: UpdateHandlerContext):
#     query_message: Message = context.message
#     query_message_id: int = query_message.message_id
#     await context.send_message(
#         f"Current volume: {context.run_data.queue.get_sys_volume()}",
#         parse_mode=ParseMode.HTML,
#         reply_to_message_id=query_message_id)

@bot_config.add_command_handler(
    ["quiet_hours", "get_quiet_hours", "qh"],
    filters=~filters.UpdateType.EDITED_MESSAGE,
    has_args=False
)
async def get_quiet_hours(context: UpdateHandlerContext):
    """Get the currently configured quiet hours times"""
    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    await context.send_message(
        str(
            TreeMessage.Sequence([
                TreeMessage.Named("Start", TreeMessage.Sequence([
                    TreeMessage.Named("Week-nights", TreeMessage.Text(
                        str(timedelta(hours=Settings.normal_quiet_hours_start_time))
                    )),
                    TreeMessage.Named("Weekend-nights", TreeMessage.Text(
                        str(timedelta(hours=Settings.weekend_quiet_hours_start_time))
                    ))
                ])),
                TreeMessage.Named("End", TreeMessage.Text(
                    str(timedelta(hours=Settings.quiet_hours_end_time))
                ))
            ])
        ),
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id
    )


@bot_config.add_command_handler(
    "wee",
    filters=~filters.UpdateType.EDITED_MESSAGE
)
async def wee(context: UpdateHandlerContext):
    """HOO"""
    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    await context.send_message(
        f"/hoo",
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id
    )


@bot_config.add_command_handler(
    "hoo",
    filters=~filters.UpdateType.EDITED_MESSAGE
)
async def hoo(context: UpdateHandlerContext):
    """WEE"""
    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    await context.send_message(
        f"/wee",
        parse_mode=ParseMode.HTML,
        reply_to_message_id=query_message_id
    )


@bot_config.add_command_handler(
    "send_registration_information",
    filters=~filters.UpdateType.EDITED_MESSAGE,
    user_selector_filter=UserSelector.ChatIDIsIn(
        [Settings.registered_primary_chat_id]
    ),
    hide_from_help=True
)
async def send_registration_information(context: UpdateHandlerContext):
    query_message: Message = context.message
    query_message_id: int = query_message.message_id
    user: User = context.update.effective_user
    print(
        f"Registration request received:\n"
        f"\tMessage ID: {query_message_id}\n"
        f"\tUsername: {user.username}\n"
        f"\tUser ID: {user.id}\n"
        f"\tChat name: {context.chat.effective_name}\n"
        f"\tChat ID: {context.chat.id}\n\n"
    )
    await query_message.delete()


@bot_config.add_command_handler(
    "amogus",
    filters=~filters.UpdateType.EDITED_MESSAGE,
    user_selector_filter=UserSelector.ChatIDIsIn(
        [Settings.registered_primary_chat_id]
    ),
    has_args=False
)
async def amogus(context: UpdateHandlerContext):
    """Instantly mutes @AlanTheTable for 6.9 minutes"""
    query_message: Message = context.message
    query_message_id: int = query_message.message_id

    result: bool = await context.chat.restrict_member(
        Settings.amogus_ban_id,
        ChatPermissions.no_permissions(),
        until_date=(datetime.now() + timedelta(minutes=6.9))
    )
    if result:
        await context.send_message(
            f"@AlanTheTable has been banned for 6.9 minutes",
            parse_mode=ParseMode.HTML,
            reply_to_message_id=query_message_id
        )
    else:
        await query_message.delete()


@bot_config.add_command_handler(
    "sus",
    filters=~filters.UpdateType.EDITED_MESSAGE,
    user_selector_filter=UserSelector.ChatIDIsIn(
        [Settings.registered_primary_chat_id]
    ),
    has_args=False
)
async def sus(context: UpdateHandlerContext):
    """End @AlanTheTable's ban/mute :("""
    query_message: Message = context.message

    result: bool = await context.chat.unban_member(Settings.amogus_ban_id, only_if_banned=True)
    result |= await context.chat.restrict_member(
        Settings.amogus_ban_id,
        ChatPermissions.all_permissions()
    )
    if result:
        await query_message.set_reaction("👍")
    else:
        await query_message.delete()


@bot_config.add_message_handler(
    message_filter=filters.AUDIO
)
async def queue_audio_message(context: UpdateHandlerContext):
    """Enqueue telegram audio"""
    await enqueue_impl(context)
