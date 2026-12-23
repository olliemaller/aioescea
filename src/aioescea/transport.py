"""UDP transport shared by every fireplace on a host.

Fireplaces listen on UDP 3300 and always reply to port 3300, whatever port the
request came from. So one socket bound to 3300 receives every reply, and this
module routes each reply to whoever is waiting for it, keyed by the sender's
IP address and the response id. Sending from another port doesn't help: the
reply still goes to 3300.

On Linux and macOS the port is bound with SO_REUSEADDR and SO_REUSEPORT, so
other programs that set them too can run on the same host. The kernel still
hands each fire's unicast replies to only one of the sharing sockets (Linux
picks one per fire by hash; macOS gives them all to one socket), so a fire
answers only one of those programs and the others time out talking to it.
Broadcasts reach every socket. For two programs that both need the same
fire, bind each to its own IP address (``bind_address``) or use two hosts.

Rules this transport follows, learned from the hardware:

* One request per fireplace at a time. The controller is single threaded.
* Replies can take up to about 3 seconds (the spec says "in most cases under
  3 seconds") and UDP drops packets, so requests are retried.
* Commands that can light the fire are sent once and never retried here: if
  only the reply was lost, someone may have turned the fire off since, and a
  second copy would light it again.
* POWER_OFF goes first. It's sent as soon as the request in flight has its
  reply or times out, ahead of anything queued and of that request's own
  retries. Turning a gas fire off must not wait behind tens of seconds of
  retries.
* Nothing is ever sent on a timer. A command is only sent because a caller
  asked for it, so a missed reply can never cause an old command to be
  re-sent later.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import contextlib
import errno
import logging
import socket

from .exceptions import EsceaConnectionError, EsceaPortInUseError, EsceaProtocolError
from .protocol import (
    EXPECTED_RESPONSE,
    LIGHTING_COMMANDS,
    Command,
    encode,
    message_id,
)

_LOGGER = logging.getLogger(__name__)

UDP_PORT = 3300
DEFAULT_TIMEOUT = 3.5
DEFAULT_RETRIES = 2
BROADCAST_ADDRESS = "255.255.255.255"


def _allow_sharing(sock: socket.socket) -> None:
    """Let other programs that also allow it bind the same port.

    Only where SO_REUSEPORT exists (Linux, macOS, BSD). Windows has no
    SO_REUSEPORT and its SO_REUSEADDR lets a socket take over a port another
    program holds, so there the bind stays exclusive. A shared port still
    gets each fire's replies on one socket only: see the module docstring.
    """
    if not hasattr(socket, "SO_REUSEPORT"):
        return
    for option in (socket.SO_REUSEADDR, socket.SO_REUSEPORT):
        # Some kernels and sandboxes refuse one; bind then decides.
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, option, 1)


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, owner: EsceaTransport) -> None:
        self._owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str | object, ...]) -> None:
        self._owner._datagram_received(data, str(addr[0]))

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UDP error: %s", exc)

    def connection_lost(self, exc: Exception | None) -> None:
        self._owner._connection_lost()


class EsceaTransport:
    """A UDP socket on port 3300 that routes replies to waiting requests.

    Create one per process and share it between fireplaces::

        async with EsceaTransport() as transport:
            fire = EsceaFireplace("192.168.1.50", transport)
    """

    def __init__(self, *, port: int = UDP_PORT, bind_address: str = "0.0.0.0") -> None:
        self._port = port
        self._bind_address = bind_address
        self._transport: asyncio.DatagramTransport | None = None
        self._waiters: dict[tuple[str, int], asyncio.Future[bytes]] = {}
        self._collectors: list[asyncio.Queue[tuple[str, bytes]]] = []
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._urgent: dict[str, int] = {}
        self._start_lock = asyncio.Lock()
        self._closed = asyncio.Event()

    @property
    def is_open(self) -> bool:
        """Return True while the socket is open."""
        return self._transport is not None and not self._transport.is_closing()

    async def open(self) -> None:
        """Bind the socket. Safe to call more than once."""
        async with self._start_lock:
            if self.is_open:
                return
            loop = asyncio.get_running_loop()
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                _allow_sharing(sock)
                sock.setblocking(False)
                sock.bind((self._bind_address, self._port))
            except OSError as err:
                sock.close()
                if err.errno in (errno.EADDRINUSE, errno.EACCES):
                    raise EsceaPortInUseError(
                        f"UDP port {self._port} is already in use on this host"
                    ) from err
                raise EsceaConnectionError(f"cannot open UDP socket: {err}") from err
            self._closed.clear()
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(self), sock=sock
            )
            self._transport = transport
            _LOGGER.debug("Listening on UDP %s:%s", self._bind_address, self._port)

    async def close(self) -> None:
        """Close the socket, wait until it is released, fail pending requests."""
        transport = self._transport
        if transport is not None:
            transport.close()
            # The socket is released on a later loop iteration; wait for it so
            # the port can be bound again straight away.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await self._closed.wait()
        self._connection_lost()

    async def __aenter__(self) -> EsceaTransport:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    def _connection_lost(self) -> None:
        self._transport = None
        self._closed.set()
        for future in self._waiters.values():
            if not future.done():
                future.set_exception(EsceaConnectionError("UDP socket closed"))
        self._waiters.clear()

    def _datagram_received(self, data: bytes, host: str) -> None:
        try:
            response_id = message_id(data)
        except EsceaProtocolError as err:
            _LOGGER.debug("Ignoring bad datagram from %s: %s", host, err)
            return
        for queue in self._collectors:
            queue.put_nowait((host, data))
        future = self._waiters.get((host, response_id))
        if future is not None and not future.done():
            future.set_result(data)

    def _send(self, frame: bytes, host: str) -> None:
        if not self.is_open:
            raise EsceaConnectionError("UDP socket is not open")
        assert self._transport is not None
        try:
            self._transport.sendto(frame, (host, self._port))
        except OSError as err:
            raise EsceaConnectionError(f"cannot send to {host}: {err}") from err

    async def _acquire(self, host: str, *, urgent: bool) -> asyncio.Lock:
        """Take the host's lock. Urgent requests go ahead of everyone else."""
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        if urgent:
            self._urgent[host] = self._urgent.get(host, 0) + 1
            try:
                await lock.acquire()
            finally:
                self._urgent[host] -= 1
            return lock
        while True:
            await lock.acquire()
            if not self._urgent.get(host):
                return lock
            # An urgent request is waiting: let it go first, then queue again.
            lock.release()
            # If it was cancelled, it needs a turn to stop counting as waiting.
            await asyncio.sleep(0)

    async def request(
        self,
        host: str,
        command: Command,
        frame: bytes | None = None,
        *,
        timeout: float | None = None,
        retries: int = DEFAULT_RETRIES,
        urgent: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> bytes:
        """Send ``command`` to ``host`` and return the matching reply frame.

        ``frame`` overrides the encoded command (for commands that carry
        data). The request is sent up to ``retries + 1`` times, or once if
        it can light the fire.

        An ``urgent`` request is sent next: ahead of queued requests and of
        the retries of the one in flight, which carries on afterwards.
        ``guard``, if given, is called right before every send, retries
        included, and can raise to stop the request.
        """
        await self.open()
        timeout = DEFAULT_TIMEOUT if timeout is None else timeout
        if command in LIGHTING_COMMANDS:
            retries = 0
        frame = frame if frame is not None else encode(command)
        expected = EXPECTED_RESPONSE[command]
        key = (host, int(expected))
        loop = asyncio.get_running_loop()
        lock: asyncio.Lock | None = await self._acquire(host, urgent=urgent)
        try:
            for attempt in range(retries + 1):
                if attempt and not urgent and self._urgent.get(host):
                    assert lock is not None
                    lock.release()
                    lock = None
                    lock = await self._acquire(host, urgent=False)
                if guard is not None:
                    guard()
                future: asyncio.Future[bytes] = loop.create_future()
                self._waiters[key] = future
                try:
                    self._send(frame, host)
                    async with asyncio.timeout(timeout):
                        return await future
                except TimeoutError:
                    _LOGGER.debug(
                        "No %s from %s (attempt %s of %s)",
                        expected.name,
                        host,
                        attempt + 1,
                        retries + 1,
                    )
                finally:
                    if self._waiters.get(key) is future:
                        del self._waiters[key]
        finally:
            if lock is not None:
                lock.release()
        raise EsceaConnectionError(
            f"{host} did not answer {command.name} after {retries + 1} attempts"
        )

    async def broadcast(
        self,
        command: Command,
        addresses: Iterable[str] = (BROADCAST_ADDRESS,),
        *,
        timeout: float = 5.0,
    ) -> list[tuple[str, bytes]]:
        """Broadcast ``command`` and collect every matching reply for ``timeout``."""
        await self.open()
        expected = int(EXPECTED_RESPONSE[command])
        queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._collectors.append(queue)
        replies: list[tuple[str, bytes]] = []
        try:
            frame = encode(command)
            for address in dict.fromkeys(addresses):
                try:
                    self._send(frame, address)
                except EsceaConnectionError as err:
                    _LOGGER.debug("Broadcast to %s failed: %s", address, err)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    while True:
                        host, data = await queue.get()
                        if data[1] == expected:
                            replies.append((host, data))
        finally:
            self._collectors.remove(queue)
        return replies
