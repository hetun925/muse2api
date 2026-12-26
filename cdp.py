"""极简 Chrome DevTools Protocol 客户端（仅依赖 websocket-client / requests）。"""
from __future__ import annotations

import json
import time

import threading

import requests
import websocket


class CDPError(RuntimeError):
    pass


class CDPConnectionClosed(CDPError):
    """Raised immediately when the DevTools WebSocket is closed or broken."""


class CDP:
    def __init__(self, ws_url: str, timeout: float = 90.0, max_size: int = 256 << 20):
        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=max_size)
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()

    @staticmethod
    def _decode_frame(raw) -> dict | None:
        if raw is None or raw == "" or raw == b"":
            raise CDPConnectionClosed("CDP WebSocket closed by peer")
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            msg = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return None
        return msg if isinstance(msg, dict) else None

    def _recv_until(self, deadline: float, timeout: float):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        self.ws.settimeout(max(0.05, min(timeout, remaining)))
        try:
            raw = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            return None
        except websocket.WebSocketConnectionClosedException as exc:
            raise CDPConnectionClosed("CDP WebSocket connection closed") from exc
        except (ConnectionError, OSError) as exc:
            raise CDPConnectionClosed(f"CDP WebSocket transport error: {type(exc).__name__}") from exc
        return self._decode_frame(raw)

    def send(self, method: str, params: dict | None = None, timeout: float | None = None):
        with self._lock:
            budget = timeout if (timeout is not None and timeout > 0) else self.timeout
            deadline = time.monotonic() + budget
            self._id += 1
            mid = self._id
            try:
                self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            except websocket.WebSocketConnectionClosedException as exc:
                raise CDPConnectionClosed("CDP WebSocket connection closed") from exc
            except (ConnectionError, OSError) as exc:
                raise CDPConnectionClosed(f"CDP WebSocket transport error: {type(exc).__name__}") from exc
            while time.monotonic() < deadline:
                msg = self._recv_until(deadline, budget)
                if msg is None:
                    continue
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CDPError(f"{method}: {msg['error']}")
                    return msg
            raise TimeoutError(f"CDP {method} 超时")

    def js(self, expr: str, await_promise: bool = False, timeout: float | None = None):
        r = self.send("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": await_promise}, timeout)
        outer = r.get("result", {})
        exc_details = outer.get("exceptionDetails")
        if exc_details:
            desc = (exc_details.get("exception") or {}).get("description") or exc_details.get("text") or "JS evaluation failed"
            raise CDPError(f"Runtime.evaluate: {str(desc)[:300]}")
        res = outer.get("result", {})
        if "value" in res:
            return res["value"]
        return r.get("result")

    def pump(self, seconds: float, on_event=None, sock_timeout: float = 2.0):
        """在 seconds 秒内持续读取事件，交给回调处理。"""
        with self._lock:
            end = time.monotonic() + max(0.0, seconds)
            try:
                while time.monotonic() < end:
                    ev = self._recv_until(end, sock_timeout)
                    if ev is not None and on_event and "method" in ev:
                        on_event(ev)
            finally:
                try:
                    self.ws.settimeout(self.timeout)
                except Exception:
                    pass

    def close(self):
        with self._lock:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


def http_json(url: str, timeout: float = 5.0):
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()
