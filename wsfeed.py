"""Minimal WebSocket client (standard library only) for PumpPortal's free public data feed.

wss://pumpportal.fun/api/data  - read-only market data, no key, no wallet.
  {"method": "subscribeNewToken"}                       every new pump.fun coin
  {"method": "subscribeTokenTrade", "keys": [mint,...]}  every buy/sell on those coins
  {"method": "unsubscribeTokenTrade", "keys": [...]}
"""
import base64
import json
import os
import socket
import ssl
import struct
import threading
import time

HOST, PATH = "pumpportal.fun", "/api/data"


class Feed:
    def __init__(self, on_message, log=print):
        self.on_message, self.log = on_message, log
        self.sock = None
        self.lock = threading.Lock()
        self.subs_new = False
        self.subs_trades = set()
        self.connected = False
        self.last_msg = 0.0

    # ---------------------------------------------------------- connection
    def connect(self):
        raw = socket.create_connection((HOST, 443), timeout=20)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"User-Agent: Mozilla/5.0 (paper-trading research bot)\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1024)
            if not chunk:
                raise ConnectionError("closed during handshake")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(head.split(b"\r\n")[0].decode(errors="ignore"))
        self.buf = head.split(b"\r\n\r\n", 1)[1]
        s.settimeout(60)
        self.sock = s
        self.connected = True
        if self.subs_new:
            self._send({"method": "subscribeNewToken"})
        if self.subs_trades:
            keys = list(self.subs_trades)
            for i in range(0, len(keys), 100):
                self._send({"method": "subscribeTokenTrade", "keys": keys[i:i + 100]})

    def _send(self, obj, opcode=1):
        data = json.dumps(obj).encode() if opcode == 1 else obj
        mask = os.urandom(4)
        n = len(data)
        hdr = bytes([0x80 | opcode])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.lock:
            if self.sock:
                self.sock.sendall(hdr + mask + payload)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self):
        b1, b2 = self._read(2)
        op, n = b1 & 0x0F, b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        mask = self._read(4) if b2 & 0x80 else None
        data = self._read(n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return b1 & 0x80, op, data

    # ---------------------------------------------------------- public
    def subscribe_new(self):
        self.subs_new = True
        if self.connected:
            self._send({"method": "subscribeNewToken"})

    def subscribe_trades(self, mints):
        new = [m for m in mints if m not in self.subs_trades]
        self.subs_trades.update(new)
        if new and self.connected:
            for i in range(0, len(new), 100):
                self._send({"method": "subscribeTokenTrade", "keys": new[i:i + 100]})

    def unsubscribe_trades(self, mints):
        old = [m for m in mints if m in self.subs_trades]
        self.subs_trades.difference_update(old)
        if old and self.connected:
            for i in range(0, len(old), 100):
                self._send({"method": "unsubscribeTokenTrade", "keys": old[i:i + 100]})

    def run_forever(self):
        backoff = 2
        while True:
            try:
                self.connect()
                self.log("feed connected")
                backoff = 2
                parts = b""
                while True:
                    fin, op, data = self._frame()
                    if op == 9:
                        self._send(data, opcode=10)
                    elif op == 8:
                        raise ConnectionError("server closed")
                    elif op in (0, 1, 2):
                        parts += data
                        if fin:
                            self.last_msg = time.time()
                            try:
                                msg = json.loads(parts)
                            except ValueError:
                                msg = None
                            parts = b""
                            if isinstance(msg, dict):
                                try:
                                    self.on_message(msg)
                                except Exception as e:
                                    self.log(f"feed handler error: {e!r}")
            except Exception as e:
                self.connected = False
                try:
                    self.sock and self.sock.close()
                except Exception:
                    pass
                self.sock = None
                self.log(f"feed disconnected: {e}; retry in {backoff}s")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)

    def start(self):
        threading.Thread(target=self.run_forever, daemon=True).start()
        return self


if __name__ == "__main__":  # python wsfeed.py  -> prints 15 s of live messages
    seen = []

    def show(m):
        seen.append(m)
        if len(seen) <= 6:
            print(json.dumps(m)[:600])

    f = Feed(show).start()
    f.subscribe_new()
    time.sleep(15)
    print("messages in 15 s:", len(seen))
