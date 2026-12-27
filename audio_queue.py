import traceback
from asyncio import sleep, get_event_loop, Future, CancelledError, Task, TaskGroup, to_thread, Lock, create_task, wait
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass
from enum import Enum
from os import PathLike
from pathlib import Path
from sys import stderr
from time import monotonic

from vlc import Instance, MediaPlayer, Media
from vlc import State as VLCState

from async_queue import AsyncQueue
from audio_processing import AudioProcessingSettings, process_audio, VLCModificationSettings
from audio_sources import AudioSource, describe_error
from duration import Duration
from message_edit_status_callback import MessageEditStatusCallback
from quiet_hours import is_quiet_hours
from resource_handler import ResourceHandler
from settings import Settings


@dataclass
class AudioQueueElement:
    element_id: int
    resource: ResourceHandler.Resource
    audio_source: AudioSource
    processing: AudioProcessingSettings
    message_setter: MessageEditStatusCallback
    path: Future[PathLike | None]
    download_task: Future[Task]
    active: bool = False
    skipped: bool = False
    vlc_settings: VLCModificationSettings | None = None

    @property
    def freed(self) -> bool:
        return not self.resource.is_open

    async def set_message(self, message: str, skippable: bool = True) -> None:
        try:
            await self.message_setter(message, self.element_id if skippable else None, self.audio_source.url)
        except Exception as e:
            print("Caught exception in audio_queue/set_message")
            traceback.print_exception(type(e), e, e.__traceback__, file=stderr)

    async def download(self):
        try:
            await self.set_message("Downloading")
            path: Path = await self.audio_source.download(self.resource)
            # path: Path = await to_thread(self.audio_source.download, self.resource)
            if self.processing.requires_audio_processing:
                await self.set_message("Processing")  # Can be removed if Telegram throttling is too bad
                processed_path: Path = self.resource.path / "processed.mp3"
                self.vlc_settings = await process_audio(path, processed_path, self.processing)
                path = processed_path
            else:
                self.vlc_settings = VLCModificationSettings()
            await self.set_message("Queued", True)
            self.path.set_result(path)
        except CancelledError:
            assert self.skipped
            self.path.set_result(None)
            raise
        except Exception as e:
            self.path.set_exception(e)
            await self.set_message(f"An error occured during download: {describe_error(e)}", skippable=False)

    async def skip(self, username: str) -> bool:
        if self.skipped or self.freed:
            return False
        self.skipped = True
        self.active = False
        if not self.active:
            download_task = await self.download_task
            download_task.cancel()
        self.audio_source.cancel()
        self.resource.close()
        await self.set_message(f"Skipped by {username}", skippable=False)

    async def finish(self):
        if not self.freed:
            self.resource.close()
        self.active = False
        if not self.skipped:
            await self.set_message(f"Played", skippable=False)

    @property
    def duration(self) -> Duration:
        return self.audio_source.duration / self.processing.tempo_scale


class AudioQueue(Iterable[AudioQueueElement]):
    class State(Enum):
        LOADING = 0
        EMPTY = 1
        PAUSED = 2
        PLAYING = 3
        UNKNOWN_ERROR = 4
        VLC_ERROR = 5

        def __str__(self):
            match self:
                case AudioQueue.State.LOADING:
                    return "Loading"
                case AudioQueue.State.EMPTY:
                    return "Empty"
                case AudioQueue.State.PAUSED:
                    return "Paused"
                case AudioQueue.State.PLAYING:
                    return "Playing"
                case AudioQueue.State.UNKNOWN_ERROR:
                    return "Unknown Error"
                case AudioQueue.State.VLC_ERROR:
                    return "VLC Error"

    queue: AsyncQueue[AudioQueueElement]
    instance: Instance
    player: MediaPlayer
    current: AudioQueueElement | None = None
    _next_id: int = 0

    def __init__(self):
        self.queue = AsyncQueue()
        self.instance = Instance()
        self.player = self.instance.media_player_new()
        self._clip_lock = Lock()
        self._delta_task: Task | None = None
        self.on_delta_change: Callable[[bool], Coroutine[None, None, None]] | None = None
        get_event_loop().create_task(self.play_queue())

    async def add(self, element: AudioQueueElement):
        await self.queue.append(element)
        download_task = get_event_loop().create_task(self._download_when_due(element))
        element.download_task.set_result(download_task)

    def _download_is_due(self, element: AudioQueueElement) -> bool:
        """True once the element is playing, or among the next Settings.download_lookahead songs waiting to play."""
        waiting: list[AudioQueueElement] = [e for e in self.queue if not e.skipped]
        return element not in waiting or waiting.index(element) < Settings.download_lookahead

    async def _download_when_due(self, element: AudioQueueElement) -> None:
        try:
            while not self._download_is_due(element):
                await sleep(Settings.async_sleep_refresh_rate)
        except CancelledError:
            if not element.path.done():
                element.path.set_result(None)
            raise
        await element.download()

    # TODO return this when there is a FileAudioSource
    # async def play_without_queue(self, element: AudioQueueElement) -> None:
    #     if element.skipped:
    #         return
    #     path: PathLike = await element.path
    #     if path is None:
    #         assert element.skipped
    #         return
    #
    #     if is_quiet_hours():
    #         return
    #
    #     instance: Instance = Instance()
    #     player: MediaPlayer = instance.media_player_new()
    #
    #     player.audio_set_volume(self.player.audio_get_volume())
    #
    #     if Settings.sound_starter_path is not None:
    #         starter_media: Media = instance.media_new_path(Settings.sound_starter_path)
    #         player.set_media(starter_media)
    #
    #         player.set_rate(1)
    #
    #         player.play()
    #         while player.get_state() not in (VLCState.Ended, VLCState.Stopped) and not element.skipped and \
    #                 not is_quiet_hours():
    #             await sleep(Settings.async_sleep_refresh_rate)
    #
    #         if player.get_state() not in (VLCState.Ended, VLCState.Stopped):
    #             player.stop()
    #
    #     media: Media = instance.media_new_path(path)
    #     player.set_media(media)
    #
    #     if element.processing.tempo_scale != 1:
    #         player.set_rate(element.processing.tempo_scale)
    #
    #     player.play()
    #     element.active = True
    #
    #     while player.get_state() not in (VLCState.Ended, VLCState.Stopped) and not element.skipped and \
    #             not is_quiet_hours():
    #         await sleep(Settings.async_sleep_refresh_rate)
    #
    #     if player.get_state() not in (VLCState.Ended, VLCState.Stopped):
    #         player.stop()
    #
    #     await element.finish()

    async def play_clip(self, path: PathLike | str, *, bypass_quiet_hours: bool = False) -> bool:
        """Play a short audio file on its own player, independently of the song queue.

        Clips are played one at a time, and never while /delta is running. Unless ``bypass_quiet_hours`` is set, a clip
        is not played during quiet hours (and is cut off if quiet hours begin). Returns False if it was not played.
        """
        def blocked_by_quiet_hours() -> bool:
            return is_quiet_hours() and not bypass_quiet_hours

        async with self._clip_lock:
            if blocked_by_quiet_hours() or self.delta_active:
                return False

            instance: Instance = Instance()
            player: MediaPlayer = instance.media_player_new()

            player.audio_set_volume(self.player.audio_get_volume())

            player.set_rate(1)

            media: Media = instance.media_new_path(str(path))
            player.set_media(media)

            player.play()

            try:
                while player.get_state() not in (VLCState.Ended, VLCState.Stopped, VLCState.Error) \
                        and not blocked_by_quiet_hours() and not self.delta_active:
                    await sleep(Settings.async_sleep_refresh_rate)
            finally:
                if player.get_state() not in (VLCState.Ended, VLCState.Stopped):
                    player.stop()
            return True

    async def hampter(self) -> None:
        await self.play_clip(Settings.hampter_path)

    async def play_queue(self) -> None:
        async with self.queue.async_iter() as async_iterator:
            async for element in async_iterator:
                if element.skipped:
                    continue
                self.current = element
                try:
                    path: Path | None = await element.path
                except Exception as e:
                    self.current.skipped = True
                    self.current.active = False
                    self.current.resource.close()
                    await self.current.set_message(f"An error occured during download: {describe_error(e)}", skippable=False)
                    print("Caught exception during audio download")
                    traceback.print_exception(type(e), e, e.__traceback__, file=stderr)
                    continue
                if path is None:
                    assert element.skipped
                    self.current = None
                    continue

                if is_quiet_hours():
                    await self.skip_all("@GoToBedFroshDitchDayIsTomorrow (quiet hours)")
                    continue

                while not element.skipped:
                    while self.delta_active and not element.skipped:
                        await sleep(Settings.async_sleep_refresh_rate)
                    if element.skipped:
                        break

                    media: Media = self.instance.media_new_path(path)
                    self.player.set_media(media)

                    self.player.set_rate(element.vlc_settings.tempo_scale)

                    await element.set_message("Playing")

                    self.player.play()
                    element.active = True

                    while self.player.get_state() not in (VLCState.Ended, VLCState.Stopped) and \
                            not element.skipped and not is_quiet_hours():
                        # TODO: Wait for the duration or skip or quiet hours (whichever first)
                        await sleep(Settings.async_sleep_refresh_rate)

                    if is_quiet_hours():
                        await self.skip_all("@GoToBedFroshDitchDayIsTomorrow (quiet hours)")

                    if self.player.get_state() not in (VLCState.Ended, VLCState.Stopped):
                        self.player.stop()

                    if not element.processing.loop:
                        break

                if element.skipped and self.player.get_state() not in (VLCState.Ended, VLCState.Stopped):
                    self.player.stop()

                # TODO: release() media if needed
                await element.finish()
                self.current = None

    async def skip(self, username: str) -> bool:
        if self.current is None:
            return False
        await self.current.skip(username)
        return True

    async def skip_all(self, username: str) -> bool:
        if self.state == AudioQueue.State.EMPTY:
            return False
        async with TaskGroup() as skip_tasks:
            for element in self.queue.reverse_destructive_iter:
                skip_tasks.create_task(element.skip(username))
            if self.current is not None:
                skip_tasks.create_task(self.current.skip(username))

    async def skip_specific(self, username: str, element_id: int) -> bool:
        if self.current is not None and self.current.element_id == element_id:
            return await self.skip(username)
        for element in self.queue:
            if element.element_id == element_id:
                await element.skip(username)
                return True
        return False

    async def pause(self) -> None:
        self.player.set_pause(True)

    async def resume(self) -> None:
        if self.delta_active:
            return  # The song queue stays frozen until /epsilon
        self.player.set_pause(False)

    @staticmethod
    def delta_blocked_by_quiet_hours() -> bool:
        return is_quiet_hours() and not Settings.delta_ignores_quiet_hours

    @property
    def delta_active(self) -> bool:
        return self._delta_task is not None and not self._delta_task.done()

    def _resume_main_player(self, was_playing: bool) -> None:
        if was_playing and self.player.get_state() == VLCState.Paused:
            self.player.set_pause(False)

    async def start_delta(self, path: PathLike | str) -> bool:
        """Freeze the song queue and loop one song in front of everything (see Settings.delta_duration_seconds).

        Returns False if /delta is already running, or if it is quiet hours and Settings.delta_ignores_quiet_hours is off.
        """
        if self.delta_active or self.delta_blocked_by_quiet_hours():
            return False
        was_playing: bool = self.player.get_state() in (VLCState.Playing, VLCState.Opening, VLCState.Buffering)
        if was_playing:
            self.player.set_pause(True)  # Stop the music immediately
        self._delta_task = create_task(self._run_delta(path, was_playing))
        await self._notify_delta_change(True)
        return True

    async def _notify_delta_change(self, active: bool) -> None:
        if self.on_delta_change is None:
            return
        try:
            await self.on_delta_change(active)
        except Exception as e:
            print("Caught exception while reporting a /delta change", file=stderr)
            traceback.print_exception(type(e), e, e.__traceback__, file=stderr)

    async def end_delta(self) -> bool:
        """Stop /delta and let the song queue carry on where it was. Returns False if /delta was not running."""
        task: Task | None = self._delta_task
        if task is None or task.done():
            return False
        task.cancel()
        await wait({task})
        return True

    async def _run_delta(self, path: PathLike, resume_main_afterwards: bool) -> None:
        instance: Instance = Instance()
        player: MediaPlayer = instance.media_player_new()
        deadline: float = monotonic() + Settings.delta_duration_seconds
        try:
            player.set_media(instance.media_new_path(str(path)))
            player.set_rate(1)
            player.audio_set_volume(self.player.audio_get_volume())
            player.play()
            while monotonic() < deadline and not self.delta_blocked_by_quiet_hours():
                state: VLCState = player.get_state()
                if state == VLCState.Error:
                    print("Caught VLC error during /delta", file=stderr)
                    break
                if state in (VLCState.Ended, VLCState.Stopped):
                    player.stop()
                    player.play()  # Loop
                player.audio_set_volume(self.player.audio_get_volume())  # Follow /volume
                await sleep(Settings.async_sleep_refresh_rate)
        finally:
            player.stop()
            player.release()
            instance.release()
            self._resume_main_player(resume_main_afterwards)
            await self._notify_delta_change(False)

    async def set_digital_volume(self, volume: float) -> bool:
        absolute_volume: float = volume * Settings.hundred_percent_volume_value
        if 0 <= absolute_volume <= Settings.max_absolute_volume * 100:
            return self.player.audio_set_volume(round(absolute_volume)) + 1
        else:
            return False

    async def set_clamped_digital_volume(self, volume: float) -> bool:
        absolute_volume: float = volume * Settings.hundred_percent_volume_value
        absolute_volume = min(max(absolute_volume, 0), Settings.max_absolute_volume * 100)
        return self.player.audio_set_volume(round(absolute_volume)) + 1

    async def get_digital_volume(self) -> float:
        scaled_volume = self.player.audio_get_volume()
        return scaled_volume / Settings.hundred_percent_volume_value

    @property
    def state(self) -> State:
        match (self.player.get_state(), bool(self.queue), self.current is not None and not self.current.skipped):
            case (VLCState.Playing, _, True):
                return AudioQueue.State.PLAYING
            case (VLCState.Paused, _, True):
                return AudioQueue.State.PAUSED
            case (VLCState.Ended | VLCState.Stopped | VLCState.NothingSpecial, False, False):
                return AudioQueue.State.EMPTY
            case (VLCState.Error, _, _):
                return AudioQueue.State.VLC_ERROR
            case (_, True, False):
                return AudioQueue.State.LOADING
            case (VLCState.Ended | VLCState.Stopped | VLCState.NothingSpecial, _, True):
                return AudioQueue.State.LOADING
            case (VLCState.Opening | VLCState.Buffering, _, True):
                return AudioQueue.State.LOADING
            case (player_state, queue_nonempty, current_set):
                print(f"Unknown audio queue state error:\n"
                      f"\tself.player.get_state(): {player_state}\n"
                      f"\tbool(self.queue): {queue_nonempty}\n"
                      f"\tself.current is not None: {current_set}"
                      f"\tself.queue: {self.queue}"
                      f"\tself.current: {self.current}"
                      f"\tself.current.skipped: {self.current.skipped}")
                return AudioQueue.State.UNKNOWN_ERROR

    def get_id(self) -> int:
        out: int = self._next_id
        self._next_id += 1
        return out

    def __iter__(self):
        return iter(self.queue)
