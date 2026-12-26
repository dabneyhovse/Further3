from __future__ import annotations

from asyncio import to_thread, Future
from datetime import timedelta
from pathlib import Path
from sys import stderr
from threading import Event

from typing import Callable, Any

import validators
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadCancelled

from async_queue import AsyncQueue
from audio_sources import AudioSource
from duration import Duration
from gadt import GADT
from resource_handler import ResourceHandler


class Query(metaclass=GADT):
    URL: Callable[[str], Query]
    YTSearch: Callable[[str], Query]

    @staticmethod
    def from_query_text(query_text: str) -> Query:
        return Query.URL(query_text) if validators.url(query_text) else Query.YTSearch(query_text)


class YtDLPAudioSource(AudioSource):
    _author_types: list[str] = ["composer", "artist", "uploader"]

    metadata: dict[str, Any]
    output_path: Future[str]

    class YTDLException(Exception):
        pass

    class NothingFound(Exception):
        pass

    def __init__(self, metadata: dict[str, Any]):
        self.output_path = Future()
        self._cancelled = Event()
        self.metadata = metadata

    @staticmethod
    async def from_query(query: Query) -> list[YtDLPAudioSource]:
        """One source for a video; one per video for a playlist or channel (which a search can also turn up)"""
        return [YtDLPAudioSource(metadata) for metadata in await to_thread(YtDLPAudioSource._look_up, query)]

    @staticmethod
    def _look_up(query: Query) -> list[dict[str, Any]]:
        ydl_opts = {
            "extract_flat": "in_playlist",  # List the videos in a playlist without opening each one
            # Clients that use PO tokens (from the bgutil provider); the default clients get "Sign in to confirm you're not a bot"
            "extractor_args": {"youtube": {"player_client": ["mweb", "web"]}},
            "cookiesfrombrowser": ("firefox",),
        }

        with YoutubeDL(ydl_opts) as ydl:
            match query:
                case Query.URL(url):
                    info = ydl.extract_info(url, download=False)
                case Query.YTSearch(search_query):
                    info = ydl.extract_info(f"ytsearch:{search_query}", download=False)
            videos = YtDLPAudioSource._videos_in(ydl, info)
            if not videos:
                raise YtDLPAudioSource.NothingFound()
            if len(videos) == 1 and videos[0].get("_type") == "url":
                videos = [ydl.extract_info(videos[0]["url"], download=False)]  # Full details for a lone video
        return videos

    @staticmethod
    def _videos_in(ydl: YoutubeDL, info: dict[str, Any], uploader: str | None = None) -> list[dict[str, Any]]:
        """The videos in an extract_info result, looking inside playlists, channels and their tabs"""
        if "entries" in info:
            return [
                video for entry in info["entries"] or [] if entry
                for video in YtDLPAudioSource._videos_in(ydl, entry, info.get("uploader") or uploader)
            ]
        if info.get("_type") == "url" and info.get("ie_key") != "Youtube":  # E.g. a channel found by a search
            return YtDLPAudioSource._videos_in(ydl, ydl.extract_info(info["url"], download=False), uploader)
        info["uploader"] = info.get("uploader") or uploader
        return [info]

    def cancel(self) -> None:
        # Cancelling the asyncio task does not stop the download thread, so ask it to stop itself
        self._cancelled.set()

    async def download(self, resource: ResourceHandler.Resource) -> Path:
        # download_queue: AsyncQueue =
        result = await to_thread(self._download_thread, self.metadata, self.url, resource, self._cancelled)
        return result

    @staticmethod
    def _download_progress_callback(update):
        # print(type(update))
        pass  # TODO

    @staticmethod
    def _download_thread(metadata: dict[str, Any], url: str, resource: ResourceHandler.Resource,
                         cancelled: Event) -> Path:
        def raise_if_cancelled(_update) -> None:
            if cancelled.is_set():
                raise DownloadCancelled("Download skipped")

        ydl_opts = {
            "format": "m4a/bestaudio/best",
            "outtmpl": str(resource.path / "%(uploader)s_%(title)s.%(ext)s"),
            "noplaylist": True,
            "extractor_args": {"youtube": {"player_client": ["mweb", "web"]}},
            "cookiesfrombrowser": ("firefox",),
            # ℹ️ See help(yt_dlp.postprocessor) for a list of available Postprocessors and their arguments
            "postprocessors": [{  # Extract audio using ffmpeg
                "key": "FFmpegExtractAudio",
                # "preferredcodec": "m4a",
            }],
            "progress_hooks": [YtDLPAudioSource._download_progress_callback, raise_if_cancelled],
            "postprocessor_hooks": [raise_if_cancelled]
        }

        with YoutubeDL(ydl_opts) as ydl:
            error_code: int = ydl.download([url])
            if error_code:
                raise YtDLPAudioSource.YTDLException(f"yt-dl error code: {error_code}")
            output_path_guess: Path = Path(ydl.prepare_filename(metadata))

        output_path_stem: str = output_path_guess.stem

        download_contents: list[Path] = [
            path for path in resource.path.iterdir()
            if path.is_file() and not (path.name.startswith('.') or path.stat().st_mode & 0x0400)
        ]
        correct_stem_contents: list[Path] = [path for path in download_contents if path.stem == output_path_stem]

        if correct_stem_contents:
            if len(correct_stem_contents) > 1:
                print(
                    "Warning: ambiguous download — found multiple matching files in resource folder:" +
                    "".join(f"\n\t- {path}" for path in correct_stem_contents),
                    file=stderr
                )
            return correct_stem_contents[0]
        elif download_contents:
            print(
                f"Warning: expected file stem ({output_path_stem}) not found. Defaulting to all non-hidden files."
            )
            if len(download_contents) > 1:
                print(
                    "Warning: ambiguous download — found multiple files in resource folder:" +
                    "".join(f"\n\t- {path}" for path in download_contents),
                    file=stderr
                )
            return download_contents[0]
        else:
            raise YtDLPAudioSource.YTDLException("Download failed: no downloaded file found")

    @property
    def title(self) -> str:
        return self.metadata["title"]

    @property
    def author_and_author_type(self) -> tuple[str, str]:
        for author_type in self._author_types:
            author: str = self.metadata.get(author_type, "")
            if author:
                return author_type, author
        return "uploader", "Unknown"

    @property
    def duration(self) -> Duration:
        return Duration.from_timedelta(timedelta(seconds=self.metadata.get("duration") or 0))

    @property
    def url(self) -> str:
        return self.metadata.get("webpage_url") or self.metadata.get("url") or "https://www.youtube.com/watch?v=dQw4w9WgXcQ"  # TODO
