"""Headless checks for the Python client's framing and Base64 transport."""

from __future__ import annotations

import queue
import socket
import tempfile
import threading
import unittest
import unicodedata
from pathlib import Path

from chat_client import (
    ChatApp,
    LocalStore,
    ProtocolClient,
    choose_korean_font,
    decode_text,
    encode_text,
    normalize_text,
)


class OneShotServer:
    def __init__(self) -> None:
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.received: list[str] = []
        self.pending = bytearray()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _readline(self, connection: socket.socket) -> str:
        while b"\n" not in self.pending:
            chunk = connection.recv(512)
            if not chunk:
                break
            self.pending.extend(chunk)
        raw_line, separator, remainder = self.pending.partition(b"\n")
        self.pending = bytearray(remainder) if separator else bytearray()
        return raw_line.rstrip(b"\r").decode("ascii")

    def _run(self) -> None:
        try:
            connection, _address = self.listener.accept()
            with connection:
                self.received.append(self._readline(connection))
                # Deliberately split packets across recv() boundaries and combine
                # multiple packets in one send to exercise TCP stream framing.
                connection.sendall(b"WELCOME\t7\t3\tguest\nROOM_")
                connection.sendall(
                    ("LIST_BEGIN\t1\n" +
                     "ROOM_INFO\t1\t" + encode_text("테스트방") +
                     "\t\t7\t0\t1\n" +
                     "ROOM_LIST_END\n" +
                     "ROOM_RESET\t1\n" +
                     "ROOM_STATE\t1\t" + encode_text("테스트방") + "\t\t7\n" +
                     "USER_JOIN\t7\t" + encode_text("홍길동") + "\t\t" +
                     encode_text("과제 중") + "\n" +
                     "HISTORY_BEGIN\t1\t0\nHISTORY_END\t1\n").encode("ascii"))
                for _ in range(5):
                    self.received.append(self._readline(connection))
        finally:
            self.done.set()
            self.listener.close()


class LegacyHandshakeServer:
    """Pretend to be a pre-v2 server so version rejection can be tested."""

    def __init__(self, response: bytes = b"WELCOME\t9\n") -> None:
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.response = response
        self.received = ""
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        try:
            connection, _address = self.listener.accept()
            with connection:
                pending = bytearray()
                while b"\n" not in pending:
                    chunk = connection.recv(512)
                    if not chunk:
                        break
                    pending.extend(chunk)
                self.received = bytes(pending).partition(b"\n")[0].decode("ascii")
                connection.sendall(self.response)
                connection.settimeout(2)
                try:
                    connection.recv(512)
                except (OSError, socket.timeout):
                    pass
        finally:
            self.done.set()
            self.listener.close()


class ProtocolTests(unittest.TestCase):
    def test_platform_font_selection(self) -> None:
        installed = {"DejaVu Sans", "Noto Sans CJK KR", "Malgun Gothic"}
        self.assertEqual(choose_korean_font(installed, "linux"), "Noto Sans CJK KR")
        self.assertEqual(choose_korean_font(installed, "win32"), "Malgun Gothic")
        self.assertIsNone(choose_korean_font({"DejaVu Sans"}, "linux"))

    def test_text_base64_round_trip(self) -> None:
        original = "한글, tab\t, newline\n, emoji 😀"
        self.assertEqual(decode_text(encode_text(original)), original)

    def test_decomposed_hangul_is_normalized(self) -> None:
        decomposed = unicodedata.normalize("NFD", "한글")
        self.assertNotEqual(decomposed, "한글")
        self.assertEqual(normalize_text(decomposed), "한글")
        self.assertEqual(decode_text(encode_text(decomposed)), "한글")

    def test_local_store_preserves_korean_memo(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client_state.json"
            store = LocalStore(path)
            store.set_text("memo", "네트워크 과제 확인")
            store.set_text("geometry", "1000x650+20+30")
            loaded = LocalStore(path)
            self.assertEqual(loaded.get_text("memo"), "네트워크 과제 확인")
            self.assertEqual(loaded.get_text("geometry"), "1000x650+20+30")

    def test_client_framing_and_commands(self) -> None:
        server = OneShotServer()
        server.start()
        client = ProtocolClient()
        client.connect("127.0.0.1", server.port, "홍길동", b"")

        events: list[tuple[str, list[str]]] = []
        for _ in range(9):
            try:
                events.append(client.events.get(timeout=2))
            except queue.Empty as exc:
                self.fail(f"서버 이벤트를 받지 못했습니다: {exc}")

        client.send("CHAT", "request-1", "text", encode_text("안녕하세요. 반갑습니다!"))
        client.send("PROFILE", encode_text("김사용자"), "", encode_text("온라인"))
        client.send("ROOM_UPDATE", "1", encode_text("네트워크 과제방"), "")
        client.send("ROOM_CREATE", encode_text("새 방"), "", encode_text("암호"))
        client.send("ROOM_JOIN", "2", encode_text("암호"))
        self.assertTrue(server.done.wait(2), "mock server did not finish")
        client.close()

        self.assertEqual(events[0], ("WELCOME", ["7", "3", "guest"]))
        self.assertEqual(events[1], ("ROOM_LIST_BEGIN", ["1"]))
        self.assertEqual(events[2][0], "ROOM_INFO")
        self.assertEqual(decode_text(events[2][1][1]), "테스트방")
        self.assertEqual(events[6][0], "USER_JOIN")
        self.assertEqual(decode_text(events[6][1][3]), "과제 중")
        self.assertTrue(server.received[0].startswith("HELLO\t"))
        self.assertEqual(len(server.received[0].split("\t")), 3)
        self.assertEqual(server.received[0].split("\t")[1], encode_text("홍길동"))
        self.assertEqual(
            decode_text(server.received[1].split("\t")[3]), "안녕하세요. 반갑습니다!")
        self.assertEqual(server.received[2].split("\t")[0], "PROFILE")
        self.assertEqual(decode_text(server.received[2].split("\t")[1]), "김사용자")
        self.assertEqual(decode_text(server.received[2].split("\t")[3]), "온라인")
        self.assertEqual(server.received[3].split("\t")[0], "ROOM_UPDATE")
        self.assertEqual(decode_text(server.received[3].split("\t")[2]), "네트워크 과제방")
        self.assertEqual(server.received[4].split("\t")[0], "ROOM_CREATE")
        self.assertEqual(server.received[5].split("\t")[0], "ROOM_JOIN")

    def test_legacy_server_is_rejected_before_gui_starts(self) -> None:
        server = LegacyHandshakeServer()
        server.start()
        client = ProtocolClient()
        with self.assertRaisesRegex(ConnectionError, "프로토콜 버전"):
            client.connect("127.0.0.1", server.port, "사용자1", b"")
        self.assertTrue(server.done.wait(2), "legacy mock server did not finish")
        self.assertTrue(server.received.startswith("HELLO\t"))
        self.assertEqual(len(server.received.split("\t")), 3)

    def test_rejected_hello_is_reported_before_gui_starts(self) -> None:
        server = LegacyHandshakeServer(b"ERROR\tINVALID_PROFILE\n")
        server.start()
        client = ProtocolClient()
        with self.assertRaisesRegex(ConnectionError, "INVALID_PROFILE"):
            client.connect("127.0.0.1", server.port, "사용자1", b"")
        self.assertTrue(server.done.wait(2), "rejecting mock server did not finish")

    def test_account_registration_handshake(self) -> None:
        server = LegacyHandshakeServer(b"WELCOME\t42\t3\taccount\n")
        server.start()
        client = ProtocolClient()
        client.connect(
            "127.0.0.1", server.port, "홍길동", b"", "register",
            "network-user", "correct horse battery staple")
        client.close()
        self.assertTrue(server.done.wait(2), "account mock server did not finish")
        fields = server.received.split("\t")
        self.assertEqual(fields[0], "AUTH_REGISTER")
        self.assertEqual(decode_text(fields[1]), "network-user")
        self.assertEqual(decode_text(fields[2]), "correct horse battery staple")
        self.assertEqual(decode_text(fields[3]), "홍길동")
        self.assertEqual(client.identity, "account")

    def test_weather_card_format(self) -> None:
        payload = (
            '{"location":"서울","region":"서울특별시","country":"대한민국",'
            '"temperature":27.5,"apparent":29.1,"humidity":70,'
            '"precipitation":0,"wind":6.2,"weather_code":1,'
            '"observed_at":"2026-07-14T16:00"}')
        rendered = ChatApp._format_weather(payload)
        self.assertIn("서울", rendered)
        self.assertIn("27.5°C", rendered)
        self.assertIn("대체로 맑음", rendered)


if __name__ == "__main__":
    unittest.main()
