"""Tests for EsceaFireplace and the transport against a fake fire."""

from __future__ import annotations

import asyncio
import socket
import time

import pytest

from aioescea import (
    EsceaBusyError,
    EsceaConnectionError,
    EsceaFireplace,
    EsceaPortInUseError,
    EsceaStateError,
    EsceaTransport,
    FireMode,
    async_discover,
    async_find,
)
from aioescea.protocol import Command
import aioescea.transport as transport_module

from .conftest import FIRE_HOST
from .fake_fire import FakeFire


@pytest.fixture(autouse=True)
def fast_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep retry tests quick."""
    monkeypatch.setattr(transport_module, "DEFAULT_TIMEOUT", 0.2)


async def test_status(fireplace: EsceaFireplace, fake_fire: FakeFire) -> None:
    """A status read decodes the fake fire's state."""
    fake_fire.state.room = 19
    status = await fireplace.async_get_status()
    assert status.is_on is False
    assert status.target_temperature == 21
    assert status.room_temperature == 19
    assert fireplace.last_status == status


async def test_turn_on_then_busy(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Lighting starts the 66 s busy window; other commands are refused."""
    await fireplace.async_turn_on()
    assert fake_fire.state.is_on
    assert fireplace.busy_remaining > 60
    with pytest.raises(EsceaBusyError):
        await fireplace.async_set_temperature(22)
    with pytest.raises(EsceaBusyError):
        await fireplace.async_turn_on()


async def test_turn_off_never_refused(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Turning off works even inside the busy window."""
    await fireplace.async_turn_on()
    await fireplace.async_turn_off()
    assert fake_fire.state.is_on is False


async def test_turn_on_when_already_on(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """No POWER_ON (and no busy window) if the fire is already burning."""
    fake_fire.state.is_on = True
    await fireplace.async_turn_on()
    assert Command.POWER_ON not in fake_fire.received
    assert fireplace.busy_remaining == 0


async def test_set_temperature(fireplace: EsceaFireplace, fake_fire: FakeFire) -> None:
    """Target temperature is rounded and range checked."""
    await fireplace.async_set_temperature(23.4)
    assert fake_fire.state.target == 23
    with pytest.raises(EsceaStateError):
        await fireplace.async_set_temperature(31)


@pytest.mark.parametrize(
    ("start", "mode", "boost", "flame"),
    [
        ((False, False), FireMode.BOOST, True, False),
        ((False, False), FireMode.FLAME_EFFECT, False, True),
        ((True, False), FireMode.FLAME_EFFECT, False, True),
        ((False, True), FireMode.BOOST, True, False),
        ((True, False), FireMode.NORMAL, False, False),
    ],
)
async def test_set_mode(
    fireplace: EsceaFireplace,
    fake_fire: FakeFire,
    start: tuple[bool, bool],
    mode: FireMode,
    boost: bool,
    flame: bool,
) -> None:
    """Modes switch the right flags and never leave both on."""
    fake_fire.state.is_on = True
    fake_fire.state.fan_boost, fake_fire.state.flame_effect = start
    await fireplace.async_set_mode(mode)
    assert (fake_fire.state.fan_boost, fake_fire.state.flame_effect) == (boost, flame)


async def test_set_mode_refuses_to_light(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Boost while off would light the fire, so it is refused by default."""
    with pytest.raises(EsceaStateError):
        await fireplace.async_set_mode(FireMode.BOOST)
    assert fake_fire.state.is_on is False
    assert Command.FAN_BOOST_ON not in fake_fire.received
    await fireplace.async_set_mode(FireMode.BOOST, allow_ignite=True)
    assert fake_fire.state.is_on is True
    assert fireplace.busy_remaining > 60


async def test_normal_mode_while_off_is_safe(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Choosing normal while off sends nothing that could light the fire."""
    await fireplace.async_set_mode(FireMode.NORMAL)
    assert fake_fire.state.is_on is False


async def test_retry_after_dropped_packet(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """One lost reply is retried."""
    fake_fire.drop = 1
    await fireplace.async_get_status()
    assert fake_fire.received.count(Command.STATUS_PLEASE) == 2


async def test_unreachable(fireplace: EsceaFireplace, fake_fire: FakeFire) -> None:
    """After every retry fails, EsceaConnectionError."""
    fake_fire.drop = 10
    with pytest.raises(EsceaConnectionError):
        await fireplace.async_get_status()
    assert fake_fire.received.count(Command.STATUS_PLEASE) == 3


async def test_missed_status_never_replays_commands(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """The pescea #8 scenario: nothing is re-sent after a missed status.

    The fire is on, someone turns it off with the Escea app, and a status
    poll is lost. The next poll must only read, never send POWER_ON.
    """
    fake_fire.state.is_on = True
    await fireplace.async_get_status()
    fake_fire.state.is_on = False  # turned off with the app
    fake_fire.drop = 10
    with pytest.raises(EsceaConnectionError):
        await fireplace.async_get_status()
    fake_fire.drop = 0
    fake_fire.received.clear()
    status = await fireplace.async_get_status()
    assert status.is_on is False
    assert fake_fire.received == [Command.STATUS_PLEASE]


async def test_discover(transport: EsceaTransport, fake_fire: FakeFire) -> None:
    """Discovery returns serial and PIN."""
    fires = await async_discover(transport, [FIRE_HOST], timeout=0.3)
    assert len(fires) == 1
    assert fires[0].host == FIRE_HOST
    assert fires[0].serial == 123456
    assert fires[0].pin == 1234
    assert await async_find(transport, 123456, [FIRE_HOST], timeout=0.3)
    assert await async_find(transport, 1, [FIRE_HOST], timeout=0.3) is None


@pytest.mark.skipif(not hasattr(socket, "SO_REUSEPORT"), reason="no SO_REUSEPORT")
async def test_two_transports_share_the_port(
    port: int, transport: EsceaTransport
) -> None:
    """A second transport on the same host and port starts too."""
    async with EsceaTransport(port=port, bind_address="127.0.0.1") as second:
        assert transport.is_open
        assert second.is_open


async def test_port_held_by_program_that_wont_share(port: int) -> None:
    """A port bound without the sharing options still fails loudly."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("127.0.0.1", port))
        with pytest.raises(EsceaPortInUseError):
            await EsceaTransport(port=port, bind_address="127.0.0.1").open()


async def test_port_not_shared_without_reuseport(
    port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without SO_REUSEPORT (Windows) the bind stays exclusive."""
    monkeypatch.delattr(socket, "SO_REUSEPORT", raising=False)
    async with EsceaTransport(port=port, bind_address="127.0.0.1"):
        with pytest.raises(EsceaPortInUseError):
            await EsceaTransport(port=port, bind_address="127.0.0.1").open()


async def test_closed_transport_reopens(
    transport: EsceaTransport, fireplace: EsceaFireplace
) -> None:
    """A request on a closed transport opens it again."""
    await transport.close()
    assert not transport.is_open
    await fireplace.async_get_status()
    assert transport.is_open


async def test_turn_off_when_already_off_is_not_busy(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Turning off a fire that's already off doesn't block turning it on."""
    await fireplace.async_get_status()
    await fireplace.async_turn_off()
    assert fireplace.busy_remaining == 0
    await fireplace.async_turn_on()
    assert fake_fire.state.is_on


async def test_turn_off_unknown_state_is_busy(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """With no status read yet, assume the fire may be shutting down."""
    await fireplace.async_turn_off()
    assert fireplace.busy_remaining > 60


async def test_half_degrees_round_up(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """22.5 °C becomes 23, not 22 (Python's round() would give 22)."""
    await fireplace.async_set_temperature(22.5)
    assert fake_fire.state.target == 23


# Off must win every race: nothing sent after an Off may light the fire.


async def test_off_during_turn_on_wins(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """On then Off straight away: turn_on's status read is in flight when
    Off is pressed. POWER_ON must not follow the POWER_OFF."""
    results = await asyncio.gather(
        fireplace.async_turn_on(), fireplace.async_turn_off(), return_exceptions=True
    )
    assert isinstance(results[0], EsceaStateError)
    assert results[1] is None
    assert fake_fire.state.is_on is False
    assert Command.POWER_ON not in fake_fire.received


@pytest.mark.parametrize("mode", [FireMode.BOOST, FireMode.FLAME_EFFECT])
async def test_off_during_set_mode_wins(
    fireplace: EsceaFireplace, fake_fire: FakeFire, mode: FireMode
) -> None:
    """Boost or flame effect chosen as Off is sent: neither may relight."""
    fake_fire.state.is_on = True
    results = await asyncio.gather(
        fireplace.async_set_mode(mode),
        fireplace.async_turn_off(),
        return_exceptions=True,
    )
    assert isinstance(results[0], EsceaStateError)
    assert results[1] is None
    assert fake_fire.state.is_on is False
    assert Command.FAN_BOOST_ON not in fake_fire.received
    assert Command.FLAME_EFFECT_ON not in fake_fire.received


async def test_off_stops_power_on_retry(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """A POWER_ON that's being retried is not resent after an Off."""
    fake_fire.drop_commands = [Command.POWER_ON]
    turn_on = asyncio.create_task(fireplace.async_turn_on())
    while Command.POWER_ON not in fake_fire.received:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await fireplace.async_turn_off()
    with pytest.raises(EsceaStateError):
        await turn_on
    assert fake_fire.received == [
        Command.STATUS_PLEASE,
        Command.POWER_ON,
        Command.POWER_OFF,
    ]
    assert fake_fire.state.is_on is False


async def test_off_jumps_the_queue(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """Off goes next, ahead of queued commands and other commands' retries."""
    fake_fire.state.is_on = True
    fake_fire.drop = 1
    reads = [asyncio.create_task(fireplace.async_get_status()) for _ in range(2)]
    while not fake_fire.received:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await fireplace.async_turn_off()
    assert fake_fire.received == [Command.STATUS_PLEASE, Command.POWER_OFF]
    await asyncio.gather(*reads)
    assert fake_fire.state.is_on is False


async def test_fresh_turn_on_after_off_works(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """An Off only cancels commands that started before it."""
    await fireplace.async_get_status()
    await fireplace.async_turn_off()
    await fireplace.async_turn_on()
    assert fake_fire.state.is_on is True


# A lost reply to a command that lights the fire: never resent blindly.


async def test_lost_power_on_ack_is_checked_not_resent(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """The fire lit but its reply was lost: a status read settles it."""
    fake_fire.drop_acks = [Command.POWER_ON]
    await fireplace.async_turn_on()
    assert fake_fire.received.count(Command.POWER_ON) == 1
    assert fireplace.busy_remaining > 60


async def _turned_off_at_the_remote(fake_fire: FakeFire, command: Command) -> None:
    while command not in fake_fire.received:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    fake_fire.state.is_on = False


async def test_power_on_not_resent_after_remote_off(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    fake_fire.drop_acks = [Command.POWER_ON]
    results = await asyncio.gather(
        fireplace.async_turn_on(),
        _turned_off_at_the_remote(fake_fire, Command.POWER_ON),
        return_exceptions=True,
    )
    assert isinstance(results[0], EsceaStateError)
    assert fake_fire.received.count(Command.POWER_ON) == 1
    assert fake_fire.state.is_on is False


@pytest.mark.parametrize(
    ("mode", "command"),
    [
        (FireMode.BOOST, Command.FAN_BOOST_ON),
        (FireMode.FLAME_EFFECT, Command.FLAME_EFFECT_ON),
    ],
)
async def test_mode_not_resent_after_remote_off(
    fireplace: EsceaFireplace, fake_fire: FakeFire, mode: FireMode, command: Command
) -> None:
    fake_fire.state.is_on = True
    fake_fire.drop_acks = [command]
    results = await asyncio.gather(
        fireplace.async_set_mode(mode),
        _turned_off_at_the_remote(fake_fire, command),
        return_exceptions=True,
    )
    assert isinstance(results[0], EsceaStateError)
    assert fake_fire.received.count(command) == 1
    assert fake_fire.state.is_on is False


async def test_mode_resent_only_if_still_needed(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """A lost command goes again if the fire is still on without it."""
    fake_fire.state.is_on = True
    fake_fire.drop_commands = [Command.FAN_BOOST_ON]
    await fireplace.async_set_mode(FireMode.BOOST)
    assert fake_fire.received == [
        Command.STATUS_PLEASE,
        Command.FAN_BOOST_ON,
        Command.STATUS_PLEASE,
        Command.FAN_BOOST_ON,
    ]
    fake_fire.received.clear()
    fake_fire.drop_acks = [Command.FLAME_EFFECT_ON]
    await fireplace.async_set_mode(FireMode.FLAME_EFFECT)
    assert fake_fire.received.count(Command.FLAME_EFFECT_ON) == 1


async def test_mode_gives_up_after_the_usual_tries(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    fake_fire.state.is_on = True
    fake_fire.drop_commands = [Command.FAN_BOOST_ON] * 5
    with pytest.raises(EsceaConnectionError):
        await fireplace.async_set_mode(FireMode.BOOST)
    assert fake_fire.received.count(Command.FAN_BOOST_ON) == 3


async def test_off_is_still_retried(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    fake_fire.state.is_on = True
    fake_fire.drop_commands = [Command.POWER_OFF, Command.POWER_OFF]
    await fireplace.async_turn_off()
    assert fake_fire.received.count(Command.POWER_OFF) == 3
    assert fake_fire.state.is_on is False


async def test_turn_off_after_stale_off_reading_is_busy(
    fireplace: EsceaFireplace, fake_fire: FakeFire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fire read off a while ago, but was lit at the remote since."""
    await fireplace.async_get_status()
    fake_fire.state.is_on = True
    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + 40)
    await fireplace.async_turn_off()
    assert fireplace.busy_remaining > 60


async def test_turn_off_after_the_last_poll_read_off_isnt_busy(
    fireplace: EsceaFireplace, fake_fire: FakeFire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off to a fire that a 30 s poll says is off doesn't block turning it on."""
    await fireplace.async_get_status()
    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + 30)
    await fireplace.async_turn_off()
    assert fireplace.busy_remaining == 0
    await fireplace.async_turn_on()
    assert fake_fire.state.is_on


@pytest.mark.parametrize("light", ["turn_on", "boost"])
async def test_off_after_lighting_ignores_the_older_off_reading(
    fireplace: EsceaFireplace,
    fake_fire: FakeFire,
    monkeypatch: pytest.MonkeyPatch,
    light: str,
) -> None:
    """The fire read off just before it was lit, not since."""
    if light == "turn_on":
        await fireplace.async_turn_on()
    else:
        await fireplace.async_set_mode(FireMode.BOOST, allow_ignite=True)
    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + 20)
    await fireplace.async_turn_off()
    assert fireplace.busy_remaining > 60


async def test_status_read_queued_before_lighting_is_forgotten(
    fireplace: EsceaFireplace, fake_fire: FakeFire
) -> None:
    """A poll answered "off" just ahead of POWER_ON doesn't count either."""
    await asyncio.gather(fireplace.async_turn_on(), fireplace.async_get_status())
    status = Command.STATUS_PLEASE
    assert fake_fire.received == [status, status, Command.POWER_ON]
    assert fireplace.last_status is None


async def test_cancelled_off_doesnt_freeze_the_queue(
    transport: EsceaTransport,
) -> None:
    """A command queued as an Off is cancelled goes ahead."""
    lock = await transport._acquire(FIRE_HOST, urgent=False)
    off = asyncio.create_task(transport._acquire(FIRE_HOST, urgent=True))
    await asyncio.sleep(0)
    off.cancel()
    lock.release()
    await transport._acquire(FIRE_HOST, urgent=False)
    assert off.cancelled()


async def test_busy_window_carried_over(fireplace: EsceaFireplace) -> None:
    fireplace.busy_remaining = 30
    assert 29 < fireplace.busy_remaining <= 30
    with pytest.raises(EsceaBusyError):
        await fireplace.async_turn_on()
