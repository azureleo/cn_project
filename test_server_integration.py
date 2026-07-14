#!/usr/bin/env python3
"""End-to-end smoke test for a compiled protocol-3 server.

Run in Linux/WSL after ``make -B``:
    python3 test_server_integration.py ./multi_server
"""

from __future__ import annotations

import queue
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from chat_client import ProtocolClient, decode_text, encode_text


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class RunningServer:
    def __init__(self, executable: Path, port: int, database: Path) -> None:
        self.process = subprocess.Popen(
            [str(executable), str(port), "--db", str(database)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"server exited with code {self.process.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        self.stop()
        raise TimeoutError("server did not start within 5 seconds")

    def stop(self) -> None:
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)

    def __enter__(self) -> RunningServer:
        return self

    def __exit__(self, *_args: object) -> None:
        self.stop()


def events_until(client: ProtocolClient, final_command: str,
                 timeout: float = 5) -> list[tuple[str, list[str]]]:
    result: list[tuple[str, list[str]]] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = client.events.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            break
        result.append(event)
        if event[0] == final_command:
            return result
        if event[0] in {"ERROR", "DISCONNECTED"}:
            raise RuntimeError(f"unexpected server event: {event}")
    raise TimeoutError(f"did not receive {final_command}: {result}")


def main() -> int:
    executable = Path(sys.argv[1] if len(sys.argv) > 1 else "./multi_server").resolve()
    if not executable.is_file():
        print(f"server binary not found: {executable}", file=sys.stderr)
        return 2
    port = free_port()
    with tempfile.TemporaryDirectory(prefix="network-chat-") as directory:
        database = Path(directory) / "integration.db"
        with RunningServer(executable, port, database):
            client = ProtocolClient()
            client.connect(
                "127.0.0.1", port, "통합테스터", b"", "register",
                "integration-user", "integration-password")
            events_until(client, "HISTORY_END")
            client.send(
                "ROOM_CREATE", encode_text("영구 저장 시험방"), "", encode_text("room-pass"))
            created = events_until(client, "ROOM_CREATED")[-1]
            room_id = int(created[1][0])
            events_until(client, "HISTORY_END")
            client.send("CHAT", "integration1", "sticker", encode_text("🎉"))
            events_until(client, "CHAT_ACK")
            client.close()

        with RunningServer(executable, port, database):
            client = ProtocolClient()
            client.connect(
                "127.0.0.1", port, "ignored", b"", "login",
                "integration-user", "integration-password")
            initial = events_until(client, "HISTORY_END")
            room_ids = {
                int(fields[0]) for command, fields in initial
                if command == "ROOM_INFO" and decode_text(fields[1]) == "영구 저장 시험방"
            }
            if room_id not in room_ids:
                raise AssertionError("persisted room was not restored")
            client.send("ROOM_JOIN", str(room_id), encode_text("room-pass"))
            history = events_until(client, "HISTORY_END")
            if not any(
                    command == "CHAT_MESSAGE" and fields[6] == "sticker" and
                    decode_text(fields[7]) == "🎉"
                    for command, fields in history):
                raise AssertionError("persisted sticker history was not restored")
            client.close()

    print("Server integration smoke: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
