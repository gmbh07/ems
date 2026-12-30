"""Modbus-TCP-Zugriff: gemeinsam genutzte Verbindungen, Kodierung und Dekodierung von Registern.

Mehrere Geräte hinter einem Gateway (gleicher Host:Port, unterschiedliche Unit-IDs)
teilen sich eine Verbindung. Viele Wechselrichter erlauben nur eine einzige
Modbus-Verbindung, und Anfragen müssen serialisiert werden.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import struct

from pymodbus.client import AsyncModbusTcpClient

log = logging.getLogger(__name__)

# Registeranzahl je Datentyp
REG_COUNT = {
    "u16": 1, "i16": 1,
    "u32": 2, "i32": 2, "f32": 2, "acc32": 2,
    "u64": 4, "i64": 4, "f64": 4,
}
_FMT = {
    "u16": ">H", "i16": ">h",
    "u32": ">I", "i32": ">i", "f32": ">f", "acc32": ">I",
    "u64": ">Q", "i64": ">q", "f64": ">d",
}
# Werte, die SunSpec/SMA/Huawei als "nicht implementiert / ungültig" markieren
_NAN = {
    "u16": {0xFFFF}, "i16": {-0x8000},
    "u32": {0xFFFFFFFF}, "i32": {-0x80000000}, "acc32": set(),
    "u64": {0xFFFFFFFFFFFFFFFF}, "i64": {-0x8000000000000000},
}


class ModbusError(Exception):
    code: int | None = None       # Modbus-Ausnahmecode, wenn das Gerät selbst mit einer Ausnahme geantwortet hat


class ModbusUnreachable(ModbusError):
    """Keine Verbindung oder keine Antwort (im Unterschied zu einer Fehlermeldung des Geräts)."""


def decode(regs: list[int], dtype: str, word_order: str = "big", nan_check: bool = True):
    """Dekodiert Register (16 Bit, Big-Endian je Wort) in einen Wert."""
    n = REG_COUNT[dtype]
    words = list(regs[:n])
    if len(words) < n:
        raise ValueError(f"zu wenige Register für {dtype}")
    if word_order == "little":
        words.reverse()
    raw = b"".join(int(w & 0xFFFF).to_bytes(2, "big") for w in words)
    value = struct.unpack(_FMT[dtype], raw)[0]
    if nan_check:
        if dtype.startswith("f"):
            if value != value:  # NaN
                return None
        elif value in _NAN.get(dtype, ()):
            return None
    return value


def decode_str(regs: list[int]) -> str:
    """ASCII-Zeichenkette aus Registern (2 Zeichen je Register, Big-Endian)."""
    b = b"".join(int(r & 0xFFFF).to_bytes(2, "big") for r in regs)
    return b.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()


def encode(value, dtype: str, word_order: str = "big") -> list[int]:
    """Kodiert einen Wert in Register. Ganzzahlen werden gerundet und auf den Wertebereich begrenzt."""
    if dtype.startswith("f"):
        raw = struct.pack(_FMT[dtype], float(value))
    else:
        v = int(round(float(value)))
        bits = REG_COUNT[dtype] * 16
        if dtype.startswith("i"):
            lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        else:
            lo, hi = 0, (1 << bits) - 1
        v = max(lo, min(hi, v))
        raw = struct.pack(_FMT[dtype], v)
    words = [int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw), 2)]
    if word_order == "little":
        words.reverse()
    return words


def _unit_kwarg() -> str:
    """pymodbus hat den Parameter mehrfach umbenannt (unit -> slave -> device_id)."""
    params = inspect.signature(AsyncModbusTcpClient.read_holding_registers).parameters
    for name in ("device_id", "slave", "unit"):
        if name in params:
            return name
    return "slave"


_UNIT_KW = _unit_kwarg()


class ModbusConnection:
    """Eine TCP-Verbindung zu Host:Port mit Lock, Reconnect und optionaler Pause zwischen Anfragen."""

    def __init__(self, host: str, port: int = 502, timeout: float = 3.0, request_delay: float = 0.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.request_delay = request_delay
        self._client: AsyncModbusTcpClient | None = None
        self._lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return f"{self.host}:{self.port}"

    async def _ensure(self) -> AsyncModbusTcpClient:
        if self._client is None:
            self._client = AsyncModbusTcpClient(self.host, port=self.port, timeout=self.timeout, retries=1)
        if not self._client.connected:
            ok = await self._client.connect()
            if not ok:
                raise ModbusUnreachable(f"Verbindung zu {self.name} fehlgeschlagen")
            log.info("Modbus verbunden: %s", self.name)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    async def _call(self, fn_name: str, *args, unit: int, **kwargs):
        async with self._lock:
            try:
                client = await self._ensure()
                fn = getattr(client, fn_name)
                rr = await asyncio.wait_for(fn(*args, **kwargs, **{_UNIT_KW: unit}), self.timeout + 1)
            except ModbusError:
                raise
            except Exception as exc:  # Verbindung zurücksetzen, nächster Versuch verbindet neu
                await self.close()
                raise ModbusUnreachable(f"{self.name} unit {unit}: {exc!r}") from exc
            except asyncio.CancelledError:      # offene Anfrage verwerfen, sonst bekäme die nächste deren Antwort
                await self.close()
                raise
            finally:
                if self.request_delay:
                    await asyncio.sleep(self.request_delay)
            if rr is None or rr.isError():
                err = ModbusError(f"{self.name} unit {unit} {fn_name}{args[:1]}: {rr}")
                err.code = getattr(rr, "exception_code", None)
                raise err
            return rr

    async def read(self, address: int, count: int, unit: int, fc: str = "holding") -> list[int]:
        fn = "read_input_registers" if fc == "input" else "read_holding_registers"
        rr = await self._call(fn, address, count=count, unit=unit)
        return list(rr.registers)

    async def read_bits(self, address: int, count: int, unit: int, fc: str = "coil") -> list[bool]:
        fn = "read_coils" if fc == "coil" else "read_discrete_inputs"
        rr = await self._call(fn, address, count=count, unit=unit)
        return [bool(b) for b in rr.bits[:count]]

    async def write_coil(self, address: int, value: bool, unit: int) -> None:
        await self._call("write_coil", address, bool(value), unit=unit)

    async def write(self, address: int, values: list[int], unit: int, fc: int = 16) -> None:
        if fc == 6:
            if len(values) != 1:
                raise ValueError("FC6 kann nur ein Register schreiben")
            await self._call("write_register", address, values[0], unit=unit)
        else:
            await self._call("write_registers", address, values, unit=unit)


class ConnectionPool:
    def __init__(self) -> None:
        self._conns: dict[tuple[str, int], ModbusConnection] = {}

    def get(self, host: str, port: int, timeout: float = 3.0, request_delay: float = 0.0) -> ModbusConnection:
        key = (host, port)
        conn = self._conns.get(key)
        if conn is None:
            conn = ModbusConnection(host, port, timeout, request_delay)
            self._conns[key] = conn
        else:
            conn.request_delay = max(conn.request_delay, request_delay)
        return conn

    async def close_all(self) -> None:
        for c in self._conns.values():
            await c.close()
