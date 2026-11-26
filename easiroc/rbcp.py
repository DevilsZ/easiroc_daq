"""SiTCP の RBCP (UDP 上のレジスタ読み書きプロトコル) クライアント。

1 パケットで送れるのは最大 255 byte なので、長いデータは自動で分割する。
複数スレッドから同じモジュールを触っても壊れないよう、通信はロックで直列化する。
"""

from __future__ import annotations

import logging
import select
import socket
import struct
import threading

log = logging.getLogger(__name__)

VER_TYPE = 0xFF
CMD_READ = 0xC0
CMD_WRITE = 0x80
FLAG_ACK = 0x08
FLAG_BUS_ERROR = 0x01
HEADER = struct.Struct("!BBBBI")  # ver/type, cmd/flag, id, length, address
MAX_PAYLOAD = 255


class RBCPError(IOError):
    """RBCP 通信に失敗したときに送出する。"""


class RBCP:
    def __init__(self, host: str, port: int = 4660, timeout: float = 1.0, retries: int = 3):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self._packet_id = 0
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("0.0.0.0", 0))

    def close(self) -> None:
        self._sock.close()

    # ---- 公開 API --------------------------------------------------------------

    def read(self, address: int, length: int) -> bytes:
        data = bytearray()
        while length > 0:
            n = min(length, MAX_PAYLOAD)
            data += self._transaction(CMD_READ, address, bytes(n))
            address += n
            length -= n
        return bytes(data)

    def write(self, address: int, data: int | list[int] | bytes) -> None:
        if isinstance(data, int):
            data = [data]
        payload = bytes(data)
        for offset in range(0, len(payload), MAX_PAYLOAD):
            chunk = payload[offset:offset + MAX_PAYLOAD]
            self._transaction(CMD_WRITE, address + offset, chunk)

    def write16(self, address: int, values: list[int]) -> None:
        self.write(address, struct.pack(f"!{len(values)}H", *values))

    def write32(self, address: int, values: int | list[int]) -> None:
        if isinstance(values, int):
            values = [values]
        self.write(address, struct.pack(f"!{len(values)}I", *values))

    # ---- 内部処理 --------------------------------------------------------------

    def _transaction(self, command: int, address: int, payload: bytes) -> bytes:
        with self._lock:
            last_error: Exception | None = None
            for attempt in range(1, self.retries + 1):
                try:
                    return self._send_and_receive(command, address, payload)
                except (RBCPError, OSError) as error:
                    last_error = error
                    log.warning("RBCP %s addr=0x%08X attempt %d/%d failed: %s",
                                self.host, address, attempt, self.retries, error)
            raise RBCPError(f"RBCP to {self.host} failed at 0x{address:08X}: {last_error}")

    def _send_and_receive(self, command: int, address: int, payload: bytes) -> bytes:
        self._discard_stale_replies()
        packet_id = self._packet_id
        header = HEADER.pack(VER_TYPE, command, packet_id, len(payload), address)
        self._sock.sendto(header + payload, (self.host, self.port))

        self._sock.settimeout(self.timeout)
        try:
            reply, _ = self._sock.recvfrom(HEADER.size + MAX_PAYLOAD)
        except socket.timeout as error:
            raise RBCPError("timeout") from error

        self._check_reply(reply, command, packet_id, len(payload), address)
        self._packet_id = (packet_id + 1) & 0xFF
        return reply[HEADER.size:]

    def _discard_stale_replies(self) -> None:
        """前回タイムアウトした問い合わせへの遅れた返事を捨てる。"""
        while select.select([self._sock], [], [], 0)[0]:
            self._sock.recvfrom(HEADER.size + MAX_PAYLOAD)

    @staticmethod
    def _check_reply(reply: bytes, command: int, packet_id: int, length: int, address: int) -> None:
        if len(reply) < HEADER.size:
            raise RBCPError("reply too short")
        ver, flag, rid, rlen, raddr = HEADER.unpack_from(reply)
        if ver != VER_TYPE:
            raise RBCPError("invalid ver/type")
        if flag & FLAG_BUS_ERROR:
            raise RBCPError("bus error")
        if flag != command | FLAG_ACK:
            raise RBCPError(f"invalid cmd flag 0x{flag:02X}")
        if rid != packet_id:
            raise RBCPError("packet id mismatch")
        if rlen != length or raddr != address:
            raise RBCPError("length/address mismatch")
        if len(reply) - HEADER.size != length:
            raise RBCPError("frame error")
