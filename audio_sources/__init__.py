from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from datetime import timedelta
from pathlib import Path

from duration import Duration
from resource_handler import ResourceHandler


def describe_error(error: BaseException) -> str:
    """A short reason for an error, safe to put in an HTML message. yt-dlp's colour codes and "ERROR: " are removed."""
    reason = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).strip().removeprefix("ERROR: ") or type(error).__name__
    return html.escape(reason if len(reason) <= 300 else reason[:297] + "...")


class AudioSource(ABC):
    @abstractmethod
    async def download(self, resource: ResourceHandler.Resource) -> Path: ...

    def cancel(self) -> None:
        """Stop a download in progress, as far as possible. Called when the song is skipped."""

    @property
    @abstractmethod
    def title(self) -> str: ...

    @property
    @abstractmethod
    def duration(self) -> Duration: ...

    @property
    @abstractmethod
    def author_and_author_type(self) -> tuple[str, str]: ...

    @property
    @abstractmethod
    def url(self) -> str | None: ...
