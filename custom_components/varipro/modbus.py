"""Modbus TCP access for the VariPro room controller.

The only module that touches pymodbus, so changes in its API stay here.
Reads and writes share one connection and one lock, with at least
MIN_GAP seconds between requests (manual: polling delay >= 200 ms).
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import time

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException, ModbusIOException

_LOGGER = logging.getLogger(__name__)

MIN_GAP = 0.2
# One attempt with a long wait instead of 5 s + a retry: over TCP a repeated
# request is not needed for delivery, and when the gateway is merely slow
# (e.g. a weak WiFi link) the repeat is answered too, as a stray frame that
# disturbs the next request.
DEFAULT_TIMEOUT = 10.0

# True while a request of this integration runs. A connection's receive
# callbacks inherit the context in which it was opened, so it also covers them.
_OWN_REQUEST: ContextVar[bool] = ContextVar("varipro_own_request", default=False)


class _OwnRequestFilter(logging.Filter):
    """Pass pymodbus warnings and errors caused by this integration on at debug level.

    pymodbus reports every failed attempt, with a frame dump, on one logger
    shared by all its users. An outage is reported once by the coordinator
    (and once more when the device is back); a line per attempt only floods
    the log. Records of other pymodbus users are not touched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING or not _OWN_REQUEST.get():
            return True
        _LOGGER.debug("pymodbus: %s", record.getMessage())
        return False


_FILTER = _OwnRequestFilter()
logging.getLogger("pymodbus.logging").addFilter(_FILTER)


class VariProModbus:
    """Async Modbus TCP bus; errors are returned as None/False, not raised."""

    def __init__(
        self,
        host: str,
        port: int,
        device_id: int,
        timeout: float = DEFAULT_TIMEOUT,
        min_gap: float = MIN_GAP,
    ) -> None:
        # reconnect_delay=0: no pymodbus background reconnect. _request reconnects
        # itself; both together left a second TCP connection open on the gateway
        # after an outage (gateways such as the EW11 accept only a few).
        self._client = AsyncModbusTcpClient(host, port=port, timeout=timeout, retries=0, reconnect_delay=0)
        self._device_id = device_id
        self._min_gap = min_gap
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self.last_error: str | None = None

    async def _request(self, func, *args, **kwargs):
        own = _OWN_REQUEST.set(True)
        try:
            return await self._locked_request(func, *args, **kwargs)
        finally:
            _OWN_REQUEST.reset(own)

    async def _locked_request(self, func, *args, **kwargs):
        async with self._lock:
            delay = self._last_request + self._min_gap - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                if not self._client.connected:
                    if not await self._client.connect():
                        self.last_error = "connection failed"
                        return None
                    if not self._client.connected:
                        # Accepted and closed at once: typically a gateway whose
                        # connection slots are taken (e.g. by dead sessions)
                        self.last_error = "connection closed by the gateway right after connecting"
                        return None
                result = await func(*args, device_id=self._device_id, **kwargs)
            except ModbusIOException as err:
                # No response: keep the TCP connection. It survives a short WiFi
                # drop, whereas closing it here would leave a dead session on a
                # gateway that never saw the close. pymodbus drops the connection
                # itself after repeated missing responses (the fifth in a row).
                self.last_error = str(err) or type(err).__name__
                return None
            except (ModbusException, OSError, TimeoutError) as err:
                self.last_error = str(err) or type(err).__name__
                self._client.close()  # the next request reconnects
                return None
            finally:
                self._last_request = time.monotonic()
        if result.isError():
            self.last_error = str(result)
            return None
        self.last_error = None
        return result

    async def read(self, kind: str, start: int, count: int) -> list[int] | None:
        func = self._client.read_holding_registers if kind == "holding" else self._client.read_input_registers
        result = await self._request(func, start, count=count)
        return None if result is None else list(result.registers)

    async def write(self, addr: int, value: int) -> bool:
        return await self._request(self._client.write_register, addr, value) is not None

    def close(self) -> None:
        self._client.close()
