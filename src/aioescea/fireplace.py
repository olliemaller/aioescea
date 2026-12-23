"""High-level control of one Escea fireplace over UDP."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import logging
import math
import time

from .exceptions import EsceaBusyError, EsceaConnectionError, EsceaStateError
from .protocol import (
    MAX_TEMPERATURE,
    MIN_TEMPERATURE,
    Command,
    Status,
    decode_status,
    encode_set_temperature,
)
from .transport import DEFAULT_RETRIES, EsceaTransport

_LOGGER = logging.getLogger(__name__)

#: After POWER_ON or POWER_OFF the fire ignores commands while it lights or
#: purges. Measured from the Escea remote by the pescea author.
POWER_CHANGE_BUSY_SECONDS = 66.0

#: How old an "off" reading can be for an Off not to start the busy window, so
#: the fire can be turned on again. One 30 s poll plus slack. It doesn't prove
#: the fire is off: someone may have lit it since the reading.
STATUS_FRESH_SECONDS = 35.0


class FireMode(StrEnum):
    """How the fire runs while it is on.

    The fire has two independent switches, flame effect and fan boost. Only
    three combinations are useful, so they are offered as one choice.
    """

    #: Normal heating: both switches off.
    NORMAL = "normal"
    #: Fan boost on: maximum heat output.
    BOOST = "boost"
    #: Flame effect on: flames for looks, very little heat.
    FLAME_EFFECT = "flame_effect"


def round_half_up(value: float) -> int:
    """Round to the nearest whole degree, halves up (22.5 -> 23, not 22)."""
    return math.floor(value + 0.5)


def mode_from_status(status: Status) -> FireMode:
    """Return the mode a status describes. Fan boost wins if both are on."""
    if status.fan_boost:
        return FireMode.BOOST
    if status.flame_effect:
        return FireMode.FLAME_EFFECT
    return FireMode.NORMAL


@dataclass(frozen=True, slots=True)
class FireplaceState:
    """A status reading plus what the library knows about the busy window."""

    status: Status
    busy_remaining: float

    @property
    def mode(self) -> FireMode:
        """Return the running mode."""
        return mode_from_status(self.status)


class EsceaFireplace:
    """One fireplace on the LAN.

    Every method sends exactly the commands it needs, when it is called, and
    nothing else. There is no background loop and no buffered state, so a
    missed reply can never cause an old command to be replayed later.

    Off always wins. Every Off bumps ``off_generation`` and is sent ahead of
    queued commands. A command that can light the fire (POWER_ON, and fan
    boost or flame effect on) is checked right before each send, retries
    included, and is dropped with EsceaStateError if an Off was asked for
    since the method that sends it was called. If its reply is lost, the
    status is read first, and it's sent again only if the fire is still on
    without it.
    """

    def __init__(
        self,
        host: str,
        transport: EsceaTransport,
        *,
        serial: int | None = None,
    ) -> None:
        self._host = host
        self._transport = transport
        self.serial = serial
        self._busy_until = 0.0
        self._last_status: Status | None = None
        self._last_status_at = 0.0
        self._off_generation = 0

    @property
    def host(self) -> str:
        """Return the fireplace's IP address."""
        return self._host

    @host.setter
    def host(self, host: str) -> None:
        self._host = host

    @property
    def transport(self) -> EsceaTransport:
        """Return the shared UDP transport."""
        return self._transport

    @property
    def last_status(self) -> Status | None:
        """Return the last status read, or None if a lighting command went since."""
        return self._last_status

    @property
    def off_generation(self) -> int:
        """Return how many times turning off was asked for.

        Compare it before and after a long operation to tell whether the
        fire was turned off meanwhile.
        """
        return self._off_generation

    @property
    def busy_remaining(self) -> float:
        """Seconds left before the fire accepts commands after a power change."""
        return max(0.0, self._busy_until - time.monotonic())

    @busy_remaining.setter
    def busy_remaining(self, seconds: float) -> None:
        """Carry the window over from before a restart."""
        self._busy_until = time.monotonic() + seconds

    async def async_get_status(self) -> Status:
        """Read the fire's live status."""
        frame = await self._transport.request(self._host, Command.STATUS_PLEASE)
        self._last_status = decode_status(frame)
        self._last_status_at = time.monotonic()
        return self._last_status

    async def async_get_state(self) -> FireplaceState:
        """Read the status and return it with the busy countdown."""
        status = await self.async_get_status()
        return FireplaceState(status=status, busy_remaining=self.busy_remaining)

    def _check_ready(self) -> None:
        remaining = self.busy_remaining
        if remaining > 0:
            raise EsceaBusyError(remaining)

    def _unless_turned_off(self, generation: int) -> Callable[[], None]:
        """Return a guard that fails if an Off was asked for since ``generation``."""

        def guard() -> None:
            if self._off_generation != generation:
                raise EsceaStateError(
                    "the fire was turned off meanwhile, so it was not lit"
                )

        return guard

    async def _send(
        self,
        command: Command,
        frame: bytes | None = None,
        *,
        urgent: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> None:
        _LOGGER.debug("Sending %s to %s", command.name, self._host)
        await self._transport.request(
            self._host, command, frame, urgent=urgent, guard=guard
        )

    async def _send_lighting(
        self,
        command: Command,
        guard: Callable[[], None],
        done: Callable[[Status], bool],
    ) -> None:
        """Send a command that can light the fire, checking before any resend.

        With no reply, the fire may have acted on it and been turned off since
        (say with the remote), which looks the same as the command being lost.
        So a fire that reads off is never sent it again.
        """

        def about_to_send() -> None:
            guard()
            # Older readings say nothing about the fire once this has gone.
            self._last_status = None

        for attempt in range(DEFAULT_RETRIES + 1):
            try:
                await self._send(command, guard=about_to_send)
                return
            except EsceaConnectionError:
                guard()
                status = await self.async_get_status()
                if done(status):
                    return
                if status.is_off:
                    raise EsceaStateError(
                        "the fire didn't confirm the command and reads off, so it"
                        " was not sent again; check the fire, then try again"
                    ) from None
                if attempt == DEFAULT_RETRIES:
                    raise

    async def async_turn_on(self) -> None:
        """Light the fire. Does nothing if it is already on.

        Raises EsceaStateError if the fire is turned off before POWER_ON is
        sent, or if it doesn't confirm POWER_ON and reads off.
        """
        guard = self._unless_turned_off(self._off_generation)
        self._check_ready()
        status = await self.async_get_status()
        if status.is_on:
            return
        await self._send_lighting(Command.POWER_ON, guard, lambda s: s.is_on)
        self._busy_until = time.monotonic() + POWER_CHANGE_BUSY_SECONDS

    async def async_turn_off(self) -> None:
        """Turn the fire off.

        Never refused, even while the fire is busy lighting: turning a gas
        fire off must always be possible. If the fire is mid-ignition it
        answers but may ignore this, so read the status again
        POWER_CHANGE_BUSY_SECONDS later, and send Off again if it's on. Do that
        even if ``busy_remaining`` is 0 or the fire reads off sooner: it may
        have been lit since the last reading.

        Sent ahead of anything else queued for this fire, and cancels any
        command already under way that could light it.
        """
        self._off_generation += 1
        was_off = (
            self._last_status is not None
            and self._last_status.is_off
            and time.monotonic() - self._last_status_at < STATUS_FRESH_SECONDS
        )
        await self._send(Command.POWER_OFF, urgent=True)
        # An already-off fire has nothing to shut down, so it isn't busy. Without
        # this, a routine "make sure it's off" would block turning it on for 66 s.
        if not was_off:
            self._busy_until = time.monotonic() + POWER_CHANGE_BUSY_SECONDS

    async def async_set_temperature(self, temperature: float) -> None:
        """Set the target room temperature (whole °C, 4 to 30)."""
        self._check_ready()
        degrees = round_half_up(temperature)
        if not MIN_TEMPERATURE <= degrees <= MAX_TEMPERATURE:
            raise EsceaStateError(
                f"{temperature} °C is outside {MIN_TEMPERATURE}-{MAX_TEMPERATURE} °C"
            )
        await self._send(Command.NEW_SET_TEMP, encode_set_temperature(degrees))

    async def async_set_mode(
        self, mode: FireMode, *, allow_ignite: bool = False
    ) -> None:
        """Set normal, boost or flame effect.

        On Escea fires, turning flame effect or fan boost on while the fire is
        off also lights it. That is refused unless ``allow_ignite`` is True.
        Only the switches that need to change are sent. Raises
        EsceaStateError if the fire is turned off before boost or flame
        effect is switched on, or if it doesn't confirm that and reads off.
        """
        guard = self._unless_turned_off(self._off_generation)
        self._check_ready()
        status = await self.async_get_status()
        want_boost = mode is FireMode.BOOST
        want_flame = mode is FireMode.FLAME_EFFECT
        if not status.is_on and (want_boost or want_flame) and not allow_ignite:
            raise EsceaStateError(
                "the fire is off; turning on boost or flame effect would light it"
            )
        # Turn the unwanted switch off first so both are never on at once.
        if status.fan_boost and not want_boost:
            await self._send(Command.FAN_BOOST_OFF)
        if status.flame_effect and not want_flame:
            await self._send(Command.FLAME_EFFECT_OFF)
        if want_boost and not status.fan_boost:
            await self._send_lighting(
                Command.FAN_BOOST_ON, guard, lambda s: s.is_on and s.fan_boost
            )
        if want_flame and not status.flame_effect:
            await self._send_lighting(
                Command.FLAME_EFFECT_ON, guard, lambda s: s.is_on and s.flame_effect
            )
        if not status.is_on and (want_boost or want_flame):
            self._busy_until = time.monotonic() + POWER_CHANGE_BUSY_SECONDS
