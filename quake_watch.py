"""Watches an Android phone (normally the virtual one from phone/) for earthquake alert notifications.

The phone receives the real alerts from Google (or an app such as MyShake). This module reads the phone's
notification list over adb and calls back once for every earthquake alert that newly appears.
"""
import re
from asyncio import create_subprocess_exec, sleep, wait_for
from asyncio.subprocess import DEVNULL, PIPE
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from sys import stderr
from traceback import print_exception

from settings import Settings

_RECORD_START = re.compile(r"^\s*NotificationRecord\(", re.MULTILINE)
_HEADER = re.compile(r"pkg=(?P<package>\S+) .*? key=(?P<key>.+?): Notification\(")
_TITLE = re.compile(r"^\s*android\.title=\w+ \((?P<value>.*)\)\s*$", re.MULTILINE)
_TEXT = re.compile(r"^\s*android\.(?:bigText|text)=\w+ \((?P<value>.*)\)\s*$", re.MULTILINE)
_ALERT_WORDS = re.compile(r"earthquake|quake|shaking", re.IGNORECASE)


class ADBError(Exception):
    pass


@dataclass(frozen=True)
class PhoneNotification:
    key: str  # Stable for as long as the notification is showing
    package: str
    title: str
    text: str

    @property
    def is_earthquake_alert(self) -> bool:
        return (self.package in Settings.quake_packages
                and _ALERT_WORDS.search(f"{self.title} {self.text}") is not None)


def parse_notifications(dump: str) -> list[PhoneNotification]:
    """Parse the output of ``adb shell dumpsys notification --noredact``."""
    notifications: dict[str, PhoneNotification] = {}
    for record in _RECORD_START.split(dump)[1:]:
        header = _HEADER.search(record)
        title = _TITLE.search(record)
        if header is None or title is None:
            continue  # Group summaries and the like have no title
        text = _TEXT.search(record)
        notifications[header["key"]] = PhoneNotification(
            key=header["key"],
            package=header["package"],
            title=title["value"],
            text=text["value"] if text and text["value"] != "null" else "",
        )
    return list(notifications.values())


async def fetch_notifications() -> list[PhoneNotification]:
    try:
        process = await create_subprocess_exec(
            Settings.quake_adb_path, "-s", Settings.quake_adb_serial, "shell", "dumpsys", "notification", "--noredact",
            stdin=DEVNULL, stdout=PIPE, stderr=PIPE,
        )
    except OSError as e:
        raise ADBError(f"Could not run adb: {e}") from e
    try:
        stdout, stderr_output = await wait_for(process.communicate(), timeout=20)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ADBError("adb timed out") from None
    if process.returncode != 0:
        raise ADBError(stderr_output.decode(errors="replace").strip() or f"adb exited with code {process.returncode}")
    return parse_notifications(stdout.decode(errors="replace"))


async def watch(on_alert: Callable[[PhoneNotification], Awaitable[None]],
                fetch: Callable[[], Awaitable[list[PhoneNotification]]] = fetch_notifications) -> None:
    """Call ``on_alert`` for each earthquake alert that appears on the phone. Runs until cancelled."""
    seen: set[str] | None = None  # None until the first successful poll
    last_error: str | None = None
    while True:
        try:
            current = {n.key: n for n in await fetch() if n.is_earthquake_alert}
        except ADBError as e:
            if str(e) != last_error:  # Don't flood the log while the phone is down
                print(f"Earthquake watch: cannot read the phone: {e}", file=stderr)
                last_error = str(e)
            await sleep(Settings.quake_poll_seconds)
            continue
        if last_error is not None:
            print("Earthquake watch: phone is reachable again", file=stderr)
            last_error = None

        if seen is not None:  # Alerts already showing when we started are old news
            for key, notification in current.items():
                if key not in seen:
                    try:
                        await on_alert(notification)
                    except Exception as e:
                        print("Earthquake watch: announcing an alert failed", file=stderr)
                        print_exception(type(e), e, e.__traceback__, file=stderr)
        seen = set(current)
        await sleep(Settings.quake_poll_seconds)
