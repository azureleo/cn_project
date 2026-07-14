#!/usr/bin/env python3
"""Discord-style GUI client for multi_server.cc."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import math
import queue
import re
import socket
import ssl
import sys
import threading
import time
import tkinter as tk
import unicodedata
import uuid
import webbrowser
from io import BytesIO
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk
from typing import Callable

try:
    from PIL import Image, ImageTk
except ImportError:  # The client still works, but optimized GIFs use Tk's fallback.
    Image = None
    ImageTk = None


MAX_IMAGE_BYTES = 700 * 1024
MAX_MESSAGE_BYTES = 48 * 1024
MAX_STATUS_BYTES = 180
MAX_ACTIVE_GIFS = 8
MAX_GIF_CACHE_BYTES_PER_IMAGE = 32 * 1024 * 1024
MAX_GIF_CACHE_BYTES_TOTAL = 96 * 1024 * 1024
PROTOCOL_VERSION = 3
HANDSHAKE_TIMEOUT_SECONDS = 5.0
WEATHER_GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")
TOKYO_TIMEZONE = timezone(timedelta(hours=9), name="Asia/Tokyo")


def choose_korean_font(installed_families: tuple[str, ...] | list[str] | set[str],
                       platform: str | None = None) -> str | None:
    """Choose an installed Korean-capable font suitable for the platform."""
    platform = platform or sys.platform
    if platform.startswith("win"):
        candidates = (
            "Malgun Gothic", "Noto Sans CJK KR", "Noto Sans KR", "NanumGothic")
    elif platform == "darwin":
        candidates = (
            "Apple SD Gothic Neo", "Noto Sans CJK KR", "Noto Sans KR", "NanumGothic")
    else:
        candidates = (
            "Noto Sans CJK KR", "Noto Sans KR", "NanumGothic", "Nanum Gothic",
            "UnDotum", "Baekmuk Gulim")

    # Font family spelling/casing can differ slightly between Tk builds.
    available = {family.casefold(): family for family in installed_families}
    for candidate in candidates:
        if candidate.casefold() in available:
            return available[candidate.casefold()]
    return None


def configure_ui_fonts(root: tk.Tk) -> str:
    """Select a Korean UI font and apply it to Tk's standard named fonts."""
    selected = choose_korean_font(tkfont.families(root=root))
    if selected is None:
        selected = str(tkfont.nametofont("TkDefaultFont", root=root).actual("family"))
        print(
            "WARNING: No Korean-capable font was found. Korean text may appear "
            "as boxes.\nUbuntu/Debian: sudo apt install fonts-noto-cjk && "
            "fc-cache -fv",
            file=sys.stderr,
        )

    named_fonts = (
        "TkDefaultFont", "TkTextFont", "TkFixedFont", "TkMenuFont",
        "TkHeadingFont", "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont",
        "TkTooltipFont",
    )
    for name in named_fonts:
        try:
            tkfont.nametofont(name, root=root).configure(family=selected)
        except tk.TclError:
            # Some Tk versions do not define every optional named font.
            pass
    root._chat_font_family = selected  # type: ignore[attr-defined]
    return selected


def normalize_text(value: str) -> str:
    """Normalize user text so composed/decomposed Hangul behaves identically."""
    return unicodedata.normalize("NFC", value)


def encode_text(value: str) -> str:
    # UTF-8 supports every Hangul syllable. Base64 keeps the UTF-8 bytes safe in
    # the ASCII-only, tab-delimited wire protocol.
    return base64.b64encode(normalize_text(value).encode("utf-8")).decode("ascii")


def decode_text(value: str) -> str:
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
        return normalize_text(decoded)
    except (binascii.Error, UnicodeDecodeError):
        return "[잘못된 문자열]"


def encode_bytes(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def decode_bytes(value: str) -> bytes:
    if not value:
        return b""
    try:
        return base64.b64decode(value, validate=True)
    except binascii.Error:
        return b""


def read_image(path: str) -> bytes:
    if not path:
        return b""
    data = Path(path).read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("이미지 크기는 700KB 이하여야 합니다.")
    return data


def make_photo(master: tk.Misc, data: bytes, size: int) -> tk.PhotoImage | None:
    """Return a proportional Tk thumbnail for PNG/GIF data."""
    if not data:
        return None
    try:
        source = tk.PhotoImage(master=master, data=encode_bytes(data))
        factor = max(1, math.ceil(max(source.width(), source.height()) / size))
        return source.subsample(factor, factor)
    except tk.TclError:
        return None


def gif_frame_delays(data: bytes) -> list[int]:
    """Return GIF frame delays in milliseconds without an external image library."""
    if len(data) < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return []
    position = 13
    packed = data[10]
    if packed & 0x80:
        position += 3 * (2 ** ((packed & 0x07) + 1))
    delays: list[int] = []
    pending_delay = 100

    def skip_sub_blocks(offset: int) -> int:
        while offset < len(data):
            block_size = data[offset]
            offset += 1
            if block_size == 0:
                return offset
            offset += block_size
            if offset > len(data):
                return len(data)
        return offset

    while position < len(data):
        marker = data[position]
        position += 1
        if marker == 0x3B:  # trailer
            break
        if marker == 0x21:  # extension
            if position >= len(data):
                break
            label = data[position]
            position += 1
            if label == 0xF9 and position + 6 <= len(data):
                block_size = data[position]
                position += 1
                if block_size == 4 and position + 4 <= len(data):
                    delay_cs = data[position + 1] | (data[position + 2] << 8)
                    pending_delay = max(20, min(delay_cs * 10 or 100, 2000))
                position += block_size
                if position < len(data) and data[position] == 0:
                    position += 1
            else:
                position = skip_sub_blocks(position)
            continue
        if marker == 0x2C:  # image descriptor
            if position + 9 > len(data):
                break
            local_packed = data[position + 8]
            position += 9
            if local_packed & 0x80:
                position += 3 * (2 ** ((local_packed & 0x07) + 1))
            if position >= len(data):
                break
            position += 1  # LZW minimum code size
            position = skip_sub_blocks(position)
            delays.append(pending_delay)
            pending_delay = 100
            continue
        break
    return delays


class AnimatedGif:
    """A precomposited GIF animation embedded in a Text widget."""

    def __init__(self, widget: tk.Text, data: bytes, size: int,
                 cache_budget_bytes: int) -> None:
        self.widget = widget
        self.delays = gif_frame_delays(data)
        if len(self.delays) < 2:
            raise ValueError("not an animated GIF")
        self.pillow_mode = Image is not None and ImageTk is not None
        if self.pillow_mode:
            self._prepare_composited_frames(data, size, cache_budget_bytes)
        else:
            self._prepare_tk_frames(data, size, cache_budget_bytes)
        self.cycle_seconds = sum(self.delays) / 1000
        self.frame_index = 0
        self.image_name = ""
        self.after_id: str | None = None
        self.next_deadline = 0.0
        self.paused = False
        self.active = False

    def _prepare_composited_frames(self, data: bytes, size: int,
                                   cache_budget_bytes: int) -> None:
        """Let Pillow apply GIF frame extents, transparency and disposal first."""
        assert Image is not None and ImageTk is not None
        with Image.open(BytesIO(data)) as source:
            frame_count = int(getattr(source, "n_frames", 1))
            if frame_count < 2:
                raise ValueError("not an animated GIF")
            width, height = source.size
            scale = min(1.0, size / max(width, height))
            target_size = (
                max(1, round(width * scale)), max(1, round(height * scale)))
            # RGBA frame cache plus the one persistent Tk display buffer.
            self.cache_bytes = target_size[0] * target_size[1] * 4 * (frame_count + 1)
            if self.cache_bytes > cache_budget_bytes:
                raise ValueError("animated GIF exceeds the decoded-frame cache budget")

            resampling = getattr(Image, "Resampling", Image).LANCZOS
            frames = []
            delays = []
            for index in range(frame_count):
                # Sequential seek makes Pillow composite optimized partial frames
                # according to the GIF disposal method before RGBA conversion.
                source.seek(index)
                delay = int(source.info.get("duration", 100) or 100)
                delays.append(max(20, min(delay, 2000)))
                frame = source.convert("RGBA")
                if frame.size != target_size:
                    frame = frame.resize(target_size, resampling)
                frames.append(frame.copy())

        self.frames = frames
        self.delays = delays
        # Keep one Tk image embedded in the Text widget. _show_frame() updates
        # its pixels in-place, avoiding a widget-level image replacement flash.
        self.photo = ImageTk.PhotoImage(self.frames[0], master=self.widget)

    def _prepare_tk_frames(self, data: bytes, size: int,
                           cache_budget_bytes: int) -> None:
        """Dependency-free fallback for environments without Pillow."""
        encoded = encode_bytes(data)
        first = tk.PhotoImage(master=self.widget, data=encoded, format="gif -index 0")
        factor = max(1, math.ceil(max(first.width(), first.height()) / size))
        first = first.subsample(factor, factor) if factor > 1 else first
        self.cache_bytes = first.width() * first.height() * 4 * len(self.delays)
        if self.cache_bytes > cache_budget_bytes:
            raise ValueError("animated GIF exceeds the decoded-frame cache budget")

        self.frames = [first]
        for index in range(1, len(self.delays)):
            frame = tk.PhotoImage(
                master=self.widget, data=encoded, format=f"gif -index {index}")
            if factor > 1:
                frame = frame.subsample(factor, factor)
            self.frames.append(frame)
        self.photo = self.frames[0]

    def _show_frame(self, index: int) -> None:
        if self.pillow_mode:
            # ImageTk.PhotoImage.paste changes the existing Tk pixel buffer, so
            # the Text widget never removes and reinserts its embedded image.
            self.photo.paste(self.frames[index])
        else:
            self.photo = self.frames[index]
            self.widget.image_configure(self.image_name, image=self.photo)

    @classmethod
    def create(cls, widget: tk.Text, data: bytes, size: int,
               cache_budget_bytes: int) -> AnimatedGif | None:
        try:
            return cls(widget, data, size, cache_budget_bytes)
        except (MemoryError, tk.TclError, ValueError):
            return None

    def start(self, image_name: str) -> None:
        self.image_name = image_name
        self.active = True
        self.paused = False
        self.next_deadline = time.monotonic() + self.delays[0] / 1000
        self.after_id = self.widget.after(self.delays[0], self._tick)

    def _tick(self) -> None:
        self.after_id = None
        if not self.active:
            return
        try:
            # Pause while the embedded image is outside the visible Text area.
            if self.widget.bbox(self.image_name) is None:
                self.paused = True
                self.after_id = self.widget.after(250, self._tick)
                return

            now = time.monotonic()
            if self.paused:
                # Resume from the current frame instead of trying to catch up
                # with time that elapsed while the image was off-screen.
                self.paused = False
                self.next_deadline = now + self.delays[self.frame_index] / 1000
            else:
                next_index = self.frame_index
                # Keep playback tied to an absolute deadline. If Tk was busy,
                # skip overdue frames instead of accumulating timer drift.
                if now - self.next_deadline >= self.cycle_seconds:
                    complete_cycles = int(
                        (now - self.next_deadline) // self.cycle_seconds)
                    self.next_deadline += complete_cycles * self.cycle_seconds
                while now >= self.next_deadline:
                    next_index = (next_index + 1) % len(self.frames)
                    self.next_deadline += self.delays[next_index] / 1000
                if next_index != self.frame_index:
                    self._show_frame(next_index)
                    self.frame_index = next_index

            remaining_ms = max(
                1, math.ceil((self.next_deadline - time.monotonic()) * 1000))
            self.after_id = self.widget.after(remaining_ms, self._tick)
        except (OSError, tk.TclError, ValueError):
            self.stop()

    def stop(self) -> None:
        self.active = False
        if self.after_id is not None:
            try:
                self.widget.after_cancel(self.after_id)
            except tk.TclError:
                pass
            self.after_id = None


@dataclass
class User:
    name: str
    avatar: bytes = b""
    status: str = ""


@dataclass
class RoomInfo:
    room_id: int
    name: str
    image: bytes = b""
    owner_id: int = 0
    locked: bool = False
    member_count: int = 0


class LocalStore:
    """Small local-only store for window geometry and the personal memo."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path.home() / ".network_chat" / "client_state.json"
        self.data: dict[str, object] = {"geometry": "1120x720", "memo": ""}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError, TypeError):
            pass

    def get_text(self, key: str, default: str = "") -> str:
        value = self.data.get(key, default)
        return value if isinstance(value, str) else default

    def set_text(self, key: str, value: str) -> None:
        self.data[key] = value
        self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        except OSError:
            pass


class ProtocolClient:
    """TCP transport. Network callbacks are delivered through ``events``."""

    def __init__(self) -> None:
        self.socket: socket.socket | None = None
        self.events: queue.Queue[tuple[str, list[str]]] = queue.Queue()
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._handshake_done = threading.Event()
        self._handshake_error = ""
        self.server_version = 0
        self.identity = "guest"
        self.tls_enabled = False
        self._reader: threading.Thread | None = None

    def connect(self, host: str, port: int, name: str, avatar: bytes,
                account_mode: str = "guest", username: str = "",
                password: str = "", use_tls: bool = False,
                insecure_tls: bool = False, ca_file: str = "") -> None:
        raw_socket = socket.create_connection((host, port), timeout=5)
        sock: socket.socket
        try:
            if use_tls:
                context = ssl.create_default_context(cafile=ca_file or None)
                if insecure_tls:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                sock = context.wrap_socket(
                    raw_socket, server_hostname=host if not insecure_tls else None)
            else:
                sock = raw_socket
        except OSError:
            raw_socket.close()
            raise
        sock.settimeout(None)
        self.socket = sock
        self.tls_enabled = use_tls
        try:
            if account_mode == "login":
                self.send("AUTH_LOGIN", encode_text(username), encode_text(password))
            elif account_mode == "register":
                self.send(
                    "AUTH_REGISTER", encode_text(username), encode_text(password),
                    encode_text(name), encode_bytes(avatar))
            else:
                self.send("HELLO", encode_text(name), encode_bytes(avatar))
        except OSError:
            sock.close()
            self.socket = None
            raise
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        if not self._handshake_done.wait(HANDSHAKE_TIMEOUT_SECONDS):
            self._abort()
            raise TimeoutError("서버가 사용자 등록에 응답하지 않았습니다.")
        if self._handshake_error:
            error = self._handshake_error
            self._abort()
            raise ConnectionError(f"서버가 사용자 등록을 거부했습니다: {error}")
        if self.server_version != PROTOCOL_VERSION:
            version = self.server_version or 1
            self._abort()
            raise ConnectionError(
                f"서버 프로토콜 버전이 맞지 않습니다. "
                f"서버={version}, 클라이언트={PROTOCOL_VERSION}. "
                "multi_server.cc를 다시 빌드한 뒤 서버를 재시작하세요.")

    def send(self, command: str, *fields: str) -> None:
        if self.socket is None or self._closed.is_set():
            raise ConnectionError("서버와 연결되어 있지 않습니다.")
        packet = "\t".join((command, *fields)) + "\n"
        with self._send_lock:
            self.socket.sendall(packet.encode("ascii"))

    def _read_loop(self) -> None:
        assert self.socket is not None
        pending = bytearray()
        disconnect_reason = "서버가 연결을 종료했습니다."
        try:
            while not self._closed.is_set():
                chunk = self.socket.recv(8192)
                if not chunk:
                    break
                pending.extend(chunk)
                while b"\n" in pending:
                    raw_line, _, remainder = pending.partition(b"\n")
                    pending = bytearray(remainder)
                    line = raw_line.rstrip(b"\r").decode("ascii")
                    fields = line.split("\t")
                    command, values = fields[0], fields[1:]
                    if not self._handshake_done.is_set():
                        if command == "WELCOME":
                            if not values:
                                self._handshake_error = "잘못된 WELCOME 패킷"
                            else:
                                try:
                                    self.server_version = (
                                        int(values[1]) if len(values) >= 2 else 1)
                                    self.identity = values[2] if len(values) >= 3 else "guest"
                                except ValueError:
                                    self._handshake_error = "잘못된 프로토콜 버전"
                            self._handshake_done.set()
                        elif command == "ERROR":
                            self._handshake_error = values[0] if values else "UNKNOWN"
                            self._handshake_done.set()
                    self.events.put((command, values))
        except (OSError, UnicodeDecodeError) as exc:
            if not self._closed.is_set():
                disconnect_reason = str(exc)
        finally:
            if not self._handshake_done.is_set():
                self._handshake_error = disconnect_reason
                self._handshake_done.set()
            if not self._closed.is_set():
                self.events.put(("DISCONNECTED", [disconnect_reason]))
            self._closed.set()
            try:
                self.socket.close()
            except OSError:
                pass

    def close(self) -> None:
        if self._closed.is_set():
            return
        try:
            self.send("QUIT")
        except OSError:
            pass
        self._abort()

    def _abort(self) -> None:
        """Close a connection without sending another protocol command."""
        self._closed.set()
        if self.socket is not None:
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.socket.close()
            except OSError:
                pass


class ConnectDialog(tk.Toplevel):
    def __init__(self, master: tk.Tk, host: str, port: int, name: str) -> None:
        super().__init__(master)
        self.font_family = getattr(master, "_chat_font_family", "TkDefaultFont")
        self.title("채팅 서버 연결")
        self.resizable(False, False)
        self.configure(bg="#202225")
        self.result: tuple[ProtocolClient, str, bytes, str, int] | None = None
        self.avatar = b""

        card = tk.Frame(self, bg="#2f3136", padx=28, pady=24)
        card.pack(padx=12, pady=12)
        tk.Label(card, text="채팅에 참여하기", bg="#2f3136", fg="white",
                 font=(self.font_family, 16, "bold")).grid(row=0, column=0,
                                                           columnspan=2, pady=(0, 18))

        self.host_var = tk.StringVar(value=host)
        self.port_var = tk.StringVar(value=str(port))
        self.name_var = tk.StringVar(value=name)
        self.mode_var = tk.StringVar(value="게스트 접속")
        self.username_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.tls_var = tk.BooleanVar(value=False)
        self.insecure_tls_var = tk.BooleanVar(value=False)
        entries = (("서버 주소", self.host_var), ("포트", self.port_var))
        for row, (label, variable) in enumerate(entries, start=1):
            tk.Label(card, text=label, bg="#2f3136", fg="#b9bbbe",
                     anchor="w").grid(row=row, column=0, sticky="w", pady=6)
            tk.Entry(card, textvariable=variable, width=28, bg="#202225", fg="white",
                     insertbackground="white", relief="flat").grid(row=row, column=1,
                                                                     padx=(14, 0), pady=6)

        tk.Label(card, text="접속 방식", bg="#2f3136", fg="#b9bbbe",
                 anchor="w").grid(row=3, column=0, sticky="w", pady=6)
        mode = ttk.Combobox(
            card, textvariable=self.mode_var, state="readonly", width=25,
            values=("게스트 접속", "계정 로그인", "새 계정 가입"))
        mode.grid(row=3, column=1, padx=(14, 0), pady=6)
        mode.bind("<<ComboboxSelected>>", lambda _event: self._refresh_account_fields())

        tk.Label(card, text="계정 아이디", bg="#2f3136", fg="#b9bbbe",
                 anchor="w").grid(row=4, column=0, sticky="w", pady=6)
        self.username_entry = tk.Entry(
            card, textvariable=self.username_var, width=28, bg="#202225", fg="white",
            insertbackground="white", relief="flat")
        self.username_entry.grid(row=4, column=1, padx=(14, 0), pady=6)
        tk.Label(card, text="계정 비밀번호", bg="#2f3136", fg="#b9bbbe",
                 anchor="w").grid(row=5, column=0, sticky="w", pady=6)
        self.password_entry = tk.Entry(
            card, textvariable=self.password_var, show="*", width=28,
            bg="#202225", fg="white", insertbackground="white", relief="flat")
        self.password_entry.grid(row=5, column=1, padx=(14, 0), pady=6)
        tk.Label(card, text="프로필 이름", bg="#2f3136", fg="#b9bbbe",
                 anchor="w").grid(row=6, column=0, sticky="w", pady=6)
        self.name_entry = tk.Entry(
            card, textvariable=self.name_var, width=28, bg="#202225", fg="white",
            insertbackground="white", relief="flat")
        self.name_entry.grid(row=6, column=1, padx=(14, 0), pady=6)

        self.avatar_label = tk.Label(card, text="선택 안 함", bg="#2f3136",
                                     fg="#b9bbbe")
        self.avatar_label.grid(row=7, column=1, sticky="w", padx=(14, 0), pady=6)
        tk.Button(card, text="프로필 이미지", command=self._select_avatar,
                  bg="#4f545c", fg="white", relief="flat").grid(row=7, column=0,
                                                                  sticky="w", pady=6)
        tls_options = tk.Frame(card, bg="#2f3136")
        tls_options.grid(row=8, column=0, columnspan=2, sticky="w", pady=(6, 0))
        tk.Checkbutton(
            tls_options, text="TLS 암호화", variable=self.tls_var,
            command=self._refresh_tls_fields, bg="#2f3136", fg="#b9bbbe",
            selectcolor="#202225", activebackground="#2f3136").pack(side="left")
        self.insecure_tls_check = tk.Checkbutton(
            tls_options, text="자체 서명 인증서 허용 (개발용)",
            variable=self.insecure_tls_var, bg="#2f3136", fg="#b9bbbe",
            selectcolor="#202225", activebackground="#2f3136")
        self.insecure_tls_check.pack(side="left", padx=(10, 0))
        self.status = tk.Label(card, text="", bg="#2f3136", fg="#ed4245")
        self.status.grid(row=9, column=0, columnspan=2, pady=(8, 0))
        self.connect_button = tk.Button(card, text="연결", command=self._connect,
                                        bg="#5865f2", fg="white", relief="flat",
                                        font=(self.font_family, 10, "bold"), padx=24)
        self.connect_button.grid(row=10, column=0, columnspan=2, pady=(16, 0))

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Return>", lambda _event: self._connect())
        self.grab_set()
        # The application root is withdrawn while this dialog is open. Making
        # this window transient to a withdrawn root can leave it hidden behind
        # PowerShell/VS Code on Windows, so only set an owner when it is mapped.
        if master.state() != "withdrawn":
            self.transient(master)
        self.after(20, self._center)
        self._refresh_account_fields()
        self._refresh_tls_fields()

    def _account_mode(self) -> str:
        return {
            "계정 로그인": "login", "새 계정 가입": "register",
        }.get(self.mode_var.get(), "guest")

    def _refresh_account_fields(self) -> None:
        mode = self._account_mode()
        account_state = "normal" if mode != "guest" else "disabled"
        profile_state = "disabled" if mode == "login" else "normal"
        self.username_entry.configure(state=account_state)
        self.password_entry.configure(state=account_state)
        self.name_entry.configure(state=profile_state)

    def _refresh_tls_fields(self) -> None:
        state = "normal" if self.tls_var.get() else "disabled"
        self.insecure_tls_check.configure(state=state)
        if state == "disabled":
            self.insecure_tls_var.set(False)

    def _center(self) -> None:
        self.update_idletasks()
        x = (self.winfo_screenwidth() - self.winfo_width()) // 2
        y = (self.winfo_screenheight() - self.winfo_height()) // 2
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        self.lift()
        self.focus_force()
        # Briefly request top-most placement, then return to normal behavior.
        try:
            self.attributes("-topmost", True)
            self.after(250, lambda: self.attributes("-topmost", False))
        except tk.TclError:
            pass

    def _select_avatar(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="프로필 이미지 선택",
            filetypes=[("PNG 또는 GIF", "*.png *.gif"), ("모든 파일", "*.*")])
        if not path:
            return
        try:
            data = read_image(path)
            if make_photo(self, data, 64) is None:
                raise ValueError("PNG 또는 GIF 이미지만 사용할 수 있습니다.")
            self.avatar = data
            self.avatar_label.configure(text=Path(path).name)
        except (OSError, ValueError) as exc:
            messagebox.showerror("이미지 오류", str(exc), parent=self)

    def _connect(self) -> None:
        name = self.name_var.get().strip()
        host = self.host_var.get().strip()
        mode = self._account_mode()
        username = self.username_var.get().strip()
        password = self.password_var.get()
        try:
            port = int(self.port_var.get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self.status.configure(text="포트는 1~65535 사이의 숫자여야 합니다.")
            return
        if not host or (mode != "login" and not name):
            self.status.configure(text="서버 주소와 프로필 이름을 입력하세요.")
            return
        if len(name.encode("utf-8")) > 120:
            self.status.configure(text="프로필 이름이 너무 깁니다.")
            return
        if mode != "guest":
            if not username or not password:
                self.status.configure(text="계정 아이디와 비밀번호를 입력하세요.")
                return
            if len(username.encode("utf-8")) > 120:
                self.status.configure(text="계정 아이디가 너무 깁니다.")
                return
            if not 8 <= len(password.encode("utf-8")) <= 120:
                self.status.configure(text="비밀번호는 8~120바이트로 입력하세요.")
                return

        self.connect_button.configure(state="disabled", text="연결 중…")
        self.update_idletasks()
        client = ProtocolClient()
        try:
            client.connect(
                host, port, name, self.avatar, mode, username, password,
                self.tls_var.get(), self.insecure_tls_var.get())
        except OSError as exc:
            self.status.configure(text=f"연결 실패: {exc}")
            self.connect_button.configure(state="normal", text="연결")
            return
        self.result = (client, name, self.avatar, host, port)
        self.destroy()


class ImageEditDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, title: str, label: str, current_name: str,
                 current_image: bytes, callback: Callable[..., None],
                 current_status: str | None = None) -> None:
        super().__init__(master)
        self.title(title)
        self.configure(bg="#2f3136")
        self.resizable(False, False)
        self.image_data = current_image
        self.callback = callback
        self.name_var = tk.StringVar(value=current_name)
        self.status_var = tk.StringVar(value=current_status or "")
        self.has_status = current_status is not None
        self.preview_photo: tk.PhotoImage | None = None

        frame = tk.Frame(self, bg="#2f3136", padx=24, pady=20)
        frame.pack()
        self.preview = tk.Label(frame, width=10, height=5, bg="#202225", fg="white",
                                text="이미지 없음")
        self.preview.grid(row=0, column=0, columnspan=2, pady=(0, 14))
        self._refresh_preview()
        tk.Label(frame, text=label, bg="#2f3136", fg="#b9bbbe").grid(
            row=1, column=0, sticky="w")
        entry = tk.Entry(frame, textvariable=self.name_var, width=28, bg="#202225",
                         fg="white", insertbackground="white", relief="flat")
        entry.grid(row=1, column=1, padx=(12, 0), pady=6)
        button_row = 2
        if self.has_status:
            tk.Label(frame, text="상태 메시지", bg="#2f3136", fg="#b9bbbe").grid(
                row=2, column=0, sticky="w")
            tk.Entry(frame, textvariable=self.status_var, width=28, bg="#202225",
                     fg="white", insertbackground="white", relief="flat").grid(
                row=2, column=1, padx=(12, 0), pady=6)
            button_row = 3
        tk.Button(frame, text="이미지 선택", command=self._choose, bg="#4f545c",
                  fg="white", relief="flat").grid(row=button_row, column=0, pady=10)
        tk.Button(frame, text="이미지 제거", command=self._clear, bg="#4f545c",
                  fg="white", relief="flat").grid(row=button_row, column=1, pady=10)
        tk.Button(frame, text="저장", command=self._save, bg="#5865f2", fg="white",
                  relief="flat", padx=22).grid(row=button_row + 1, column=0,
                                                columnspan=2, pady=(8, 0))
        self.transient(master.winfo_toplevel())
        self.grab_set()
        entry.focus_set()

    def _refresh_preview(self) -> None:
        self.preview_photo = make_photo(self, self.image_data, 80)
        if self.preview_photo:
            self.preview.configure(image=self.preview_photo, text="", width=0, height=0)
        else:
            self.preview.configure(image="", text="이미지 없음", width=10, height=5)

    def _choose(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="이미지 선택",
            filetypes=[("PNG 또는 GIF", "*.png *.gif"), ("모든 파일", "*.*")])
        if not path:
            return
        try:
            data = read_image(path)
            if make_photo(self, data, 80) is None:
                raise ValueError("PNG 또는 GIF 이미지만 사용할 수 있습니다.")
            self.image_data = data
            self._refresh_preview()
        except (OSError, ValueError) as exc:
            messagebox.showerror("이미지 오류", str(exc), parent=self)

    def _clear(self) -> None:
        self.image_data = b""
        self._refresh_preview()

    def _save(self) -> None:
        name = self.name_var.get().strip()
        if not name:
            messagebox.showwarning("입력 확인", "이름을 입력하세요.", parent=self)
            return
        if len(name.encode("utf-8")) > 120:
            messagebox.showwarning("입력 확인", "이름이 너무 깁니다.", parent=self)
            return
        status = self.status_var.get().strip()
        if len(status.encode("utf-8")) > MAX_STATUS_BYTES:
            messagebox.showwarning("입력 확인", "상태 메시지가 너무 깁니다.", parent=self)
            return
        if self.has_status:
            self.callback(name, self.image_data, status)
        else:
            self.callback(name, self.image_data)
        self.destroy()


class RoomCreateDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc,
                 callback: Callable[[str, bytes, str], None]) -> None:
        super().__init__(master)
        self.title("새 채팅방")
        self.configure(bg="#2f3136")
        self.resizable(False, False)
        self.callback = callback
        self.image_data = b""
        self.name_var = tk.StringVar()
        self.password_var = tk.StringVar()

        frame = tk.Frame(self, bg="#2f3136", padx=24, pady=20)
        frame.pack()
        for row, (label, variable, show) in enumerate((
                ("채팅방 이름", self.name_var, ""),
                ("비밀번호 (선택)", self.password_var, "*"))):
            tk.Label(frame, text=label, bg="#2f3136", fg="#b9bbbe").grid(
                row=row, column=0, sticky="w", pady=6)
            tk.Entry(frame, textvariable=variable, show=show, width=28,
                     bg="#202225", fg="white", insertbackground="white",
                     relief="flat").grid(row=row, column=1, padx=(12, 0), pady=6)
        self.image_label = tk.Label(frame, text="이미지 없음", bg="#2f3136",
                                    fg="#b9bbbe")
        self.image_label.grid(row=2, column=1, sticky="w", padx=(12, 0), pady=6)
        tk.Button(frame, text="방 이미지", command=self._choose_image, bg="#4f545c",
                  fg="white", relief="flat").grid(row=2, column=0, sticky="w")
        tk.Button(frame, text="생성", command=self._create, bg="#5865f2", fg="white",
                  relief="flat", padx=24).grid(row=3, column=0, columnspan=2,
                                                pady=(16, 0))
        self.transient(master.winfo_toplevel())
        self.grab_set()

    def _choose_image(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="채팅방 이미지",
            filetypes=[("PNG 또는 GIF", "*.png *.gif"), ("모든 파일", "*.*")])
        if not path:
            return
        try:
            data = read_image(path)
            if make_photo(self, data, 80) is None:
                raise ValueError("PNG 또는 GIF 이미지만 사용할 수 있습니다.")
            self.image_data = data
            self.image_label.configure(text=Path(path).name)
        except (OSError, ValueError) as exc:
            messagebox.showerror("이미지 오류", str(exc), parent=self)

    def _create(self) -> None:
        name = self.name_var.get().strip()
        password = self.password_var.get()
        if not name or len(name.encode("utf-8")) > 120:
            messagebox.showwarning("입력 확인", "1~120바이트의 방 이름이 필요합니다.",
                                   parent=self)
            return
        if len(password.encode("utf-8")) > 120:
            messagebox.showwarning("입력 확인", "비밀번호가 너무 깁니다.", parent=self)
            return
        self.callback(name, self.image_data, password)
        self.destroy()


class MemoDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, content: str,
                 callback: Callable[[str], None]) -> None:
        super().__init__(master)
        self.title("내 메모")
        self.geometry("520x420")
        self.configure(bg="#2f3136")
        self.callback = callback
        self.pending_save: str | None = None
        self.text = tk.Text(self, bg="#36393f", fg="white", insertbackground="white",
                            relief="flat", wrap="word", padx=14, pady=14)
        self.text.pack(fill="both", expand=True, padx=12, pady=(12, 4))
        self.text.insert("1.0", content)
        self.text.edit_modified(False)
        self.status = tk.Label(self, text="저장됨", bg="#2f3136", fg="#b9bbbe")
        self.status.pack(anchor="e", padx=14, pady=(0, 10))
        self.text.bind("<<Modified>>", self._changed)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.transient(master.winfo_toplevel())
        self.text.focus_set()

    def _changed(self, _event: tk.Event) -> None:
        if not self.text.edit_modified():
            return
        self.text.edit_modified(False)
        self.status.configure(text="저장 중…")
        if self.pending_save is not None:
            self.after_cancel(self.pending_save)
        self.pending_save = self.after(700, self._save)

    def _save(self) -> None:
        self.pending_save = None
        self.callback(self.text.get("1.0", "end-1c"))
        self.status.configure(text="저장됨")

    def _close(self) -> None:
        if self.pending_save is not None:
            self.after_cancel(self.pending_save)
        self._save()
        self.destroy()


class ChatApp:
    BG = "#36393f"
    SIDEBAR = "#2f3136"
    DEEP = "#202225"
    TEXT = "#dcddde"
    MUTED = "#b9bbbe"
    BRAND = "#5865f2"

    ERROR_MESSAGES = {
        "HELLO_REQUIRED": "서버 사용자 등록이 완료되지 않았습니다. 서버를 다시 빌드하세요.",
        "INVALID_PROFILE": "프로필 정보 형식이 올바르지 않습니다.",
        "ALREADY_CONNECTED": "이미 등록된 연결입니다.",
        "AUTH_INVALID_REQUEST": "계정 요청 형식이 올바르지 않습니다.",
        "AUTH_INVALID": "계정 아이디 또는 비밀번호가 올바르지 않습니다.",
        "AUTH_DATA_INVALID": "저장된 계정 인증 정보를 확인할 수 없습니다.",
        "ACCOUNT_EXISTS": "이미 사용 중인 계정 아이디입니다.",
        "ACCOUNT_ALREADY_ONLINE": "이 계정은 이미 접속 중입니다.",
        "PASSWORD_HASH_FAILED": "비밀번호 보안 처리에 실패했습니다.",
        "STORAGE_ERROR": "서버 저장소 처리 중 오류가 발생했습니다.",
        "ROOM_NOT_FOUND": "채팅방을 찾을 수 없습니다.",
        "ROOM_PASSWORD_INVALID": "채팅방 비밀번호가 올바르지 않습니다.",
        "ROOM_PERMISSION_DENIED": "방장만 채팅방 정보를 변경할 수 있습니다.",
        "ROOM_LIMIT_REACHED": "더 이상 채팅방을 만들 수 없습니다.",
        "INVALID_ROOM": "채팅방 요청이 올바르지 않습니다.",
        "INVALID_MESSAGE": "메시지가 비어 있거나 너무 깁니다.",
    }

    def __init__(self, root: tk.Tk, client: ProtocolClient, name: str,
                 avatar: bytes, endpoint: str) -> None:
        self.root = root
        self.font_family = getattr(root, "_chat_font_family", "TkDefaultFont")
        self.client = client
        self.store = LocalStore()
        self.my_name = name
        self.my_avatar = avatar
        self.my_status = ""
        self.my_id: int | None = None
        self.users: dict[int, User] = {}
        self.rooms: dict[int, RoomInfo] = {}
        self.current_room_id = 1
        self.room_name = "기본 채팅방"
        self.room_image = b""
        self.room_owner_id = 0
        self.endpoint = endpoint
        self.photos: list[tk.PhotoImage] = []
        self.gif_animations: list[AnimatedGif] = []
        self.pending_messages: dict[str, str] = {}
        self.weather_results: queue.Queue[tuple[bool, str, str]] = queue.Queue()
        self.last_message_date: str | None = None
        self.loading_history = False
        self.closed = False

        root.title(f"Network Chat — {endpoint}")
        root.geometry(self._safe_geometry(self.store.get_text("geometry", "1120x720")))
        root.minsize(850, 560)
        root.configure(bg=self.BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_ui()
        self._refresh_room()
        self._refresh_profile()
        self._poll_events()

    def _safe_geometry(self, value: str) -> str:
        match = re.fullmatch(r"(\d+)x(\d+)(?:([+-]\d+)([+-]\d+))?", value)
        if not match:
            return "1120x720"
        width = max(850, min(int(match.group(1)), self.root.winfo_screenwidth()))
        height = max(560, min(int(match.group(2)), self.root.winfo_screenheight()))
        if match.group(3) is None:
            return f"{width}x{height}"
        x, y = int(match.group(3)), int(match.group(4))
        if x < 0 or y < 0 or x >= self.root.winfo_screenwidth() or y >= self.root.winfo_screenheight():
            return f"{width}x{height}"
        return f"{width}x{height}+{x}+{y}"

    def _build_ui(self) -> None:
        left = tk.Frame(self.root, bg=self.SIDEBAR, width=245)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.room_photo_label = tk.Label(
            left, bg=self.SIDEBAR, fg="white", text="#",
            font=(self.font_family, 26, "bold"))
        self.room_photo_label.pack(pady=(18, 6))
        self.room_name_label = tk.Label(
            left, bg=self.SIDEBAR, fg="white", wraplength=205,
            font=(self.font_family, 12, "bold"))
        self.room_name_label.pack(padx=12)
        self.room_edit_button = tk.Button(
            left, text="채팅방 설정", command=self._edit_room, bg="#4f545c",
            fg="white", activebackground="#686d73", relief="flat")
        self.room_edit_button.pack(pady=8, ipadx=8)
        tk.Label(left, text=f"서버  {self.endpoint}", bg=self.SIDEBAR,
                 fg="#72767d", wraplength=210).pack(padx=12, pady=(0, 8))
        tk.Button(left, text="⌂  내 메모", command=self._open_memo, bg=self.SIDEBAR,
                  fg=self.MUTED, activebackground="#40444b", relief="flat",
                  anchor="w", padx=16).pack(fill="x", pady=(0, 6), ipady=5)
        tk.Label(left, text="채팅방", bg=self.SIDEBAR, fg=self.MUTED, anchor="w",
                 font=(self.font_family, 9, "bold")).pack(fill="x", padx=16, pady=(8, 4))

        room_area = tk.Frame(left, bg=self.SIDEBAR)
        room_area.pack(fill="both", expand=True)
        self.room_canvas = tk.Canvas(room_area, bg=self.SIDEBAR, highlightthickness=0)
        room_scroll = ttk.Scrollbar(room_area, command=self.room_canvas.yview)
        self.room_canvas.configure(yscrollcommand=room_scroll.set)
        room_scroll.pack(side="right", fill="y")
        self.room_canvas.pack(side="left", fill="both", expand=True)
        self.room_list = tk.Frame(self.room_canvas, bg=self.SIDEBAR)
        self._room_window = self.room_canvas.create_window(
            (0, 0), window=self.room_list, anchor="nw")
        self.room_list.bind("<Configure>", lambda _e: self.room_canvas.configure(
            scrollregion=self.room_canvas.bbox("all")))
        self.room_canvas.bind("<Configure>", lambda e: self.room_canvas.itemconfigure(
            self._room_window, width=e.width))

        profile = tk.Frame(left, bg=self.DEEP, height=72)
        profile.pack(side="bottom", fill="x")
        profile.pack_propagate(False)
        self.profile_photo_label = tk.Label(
            profile, bg=self.DEEP, fg="white",
            font=(self.font_family, 12, "bold"), width=4)
        self.profile_photo_label.pack(side="left", padx=(10, 4), pady=10)
        profile_text = tk.Frame(profile, bg=self.DEEP)
        profile_text.pack(side="left", fill="both", expand=True, pady=9)
        self.profile_name_label = tk.Label(
            profile_text, bg=self.DEEP, fg="white", anchor="w",
            font=(self.font_family, 10, "bold"))
        self.profile_name_label.pack(fill="x")
        self.profile_status_label = tk.Label(
            profile_text, bg=self.DEEP, fg="#72767d", anchor="w",
            font=(self.font_family, 8))
        self.profile_status_label.pack(fill="x")
        tk.Button(profile, text="✎", command=self._edit_profile, bg=self.DEEP,
                  fg=self.MUTED, activebackground=self.SIDEBAR, relief="flat",
                  font=(self.font_family, 13)).pack(side="right", padx=8)
        tk.Button(left, text="＋ 새 채팅방", command=self._create_room, bg=self.BRAND,
                  fg="white", relief="flat").pack(side="bottom", fill="x",
                                                   padx=10, pady=8, ipady=6)

        right = tk.Frame(self.root, bg=self.SIDEBAR, width=230)
        right.pack(side="right", fill="y")
        right.pack_propagate(False)
        self.member_title = tk.Label(
            right, text="접속자 — 0", bg=self.SIDEBAR, fg=self.MUTED, anchor="w",
            font=(self.font_family, 10, "bold"))
        self.member_title.pack(fill="x", padx=16, pady=(22, 10))
        member_area = tk.Frame(right, bg=self.SIDEBAR)
        member_area.pack(fill="both", expand=True)
        self.member_canvas = tk.Canvas(
            member_area, bg=self.SIDEBAR, relief="flat", highlightthickness=0)
        member_scroll = ttk.Scrollbar(member_area, command=self.member_canvas.yview)
        self.member_canvas.configure(yscrollcommand=member_scroll.set)
        member_scroll.pack(side="right", fill="y")
        self.member_canvas.pack(side="left", fill="both", expand=True)
        self.member_list = tk.Frame(self.member_canvas, bg=self.SIDEBAR)
        self._member_window = self.member_canvas.create_window(
            (0, 0), window=self.member_list, anchor="nw")
        self.member_list.bind("<Configure>", lambda _e: self.member_canvas.configure(
            scrollregion=self.member_canvas.bbox("all")))
        self.member_canvas.bind("<Configure>", lambda e: self.member_canvas.itemconfigure(
            self._member_window, width=e.width))

        center = tk.Frame(self.root, bg=self.BG)
        center.pack(side="left", fill="both", expand=True)
        header = tk.Frame(center, bg=self.BG, height=55,
                          highlightthickness=1, highlightbackground="#2b2d31")
        header.pack(fill="x")
        header.pack_propagate(False)
        self.header_label = tk.Label(
            header, bg=self.BG, fg="white", anchor="w",
            font=(self.font_family, 13, "bold"))
        self.header_label.pack(side="left", fill="both", expand=True, padx=18)
        self.delivery_label = tk.Label(
            header, text="연결됨", bg=self.BG, fg="#57f287",
            font=(self.font_family, 8))
        self.delivery_label.pack(side="right", padx=16)

        self.chat_text = tk.Text(
            center, bg=self.BG, fg=self.TEXT, relief="flat", state="disabled",
            wrap="word", padx=18, pady=14, font=(self.font_family, 10),
            insertbackground="white", cursor="arrow")
        scrollbar = ttk.Scrollbar(center, command=self.chat_text.yview)
        self.chat_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.chat_text.pack(fill="both", expand=True)
        self.chat_text.tag_configure("name", foreground="white",
                                     font=(self.font_family, 10, "bold"))
        self.chat_text.tag_configure("time", foreground="#72767d",
                                     font=(self.font_family, 8))
        self.chat_text.tag_configure("system", foreground="#a3a6aa",
                                     font=(self.font_family, 9, "italic"))
        self.chat_text.tag_configure("date", foreground="#b9bbbe", justify="center",
                                     spacing1=10, spacing3=10)
        self.chat_text.tag_configure("message", spacing3=8)
        self.chat_text.tag_configure(
            "sticker", foreground="white", font=(self.font_family, 34), spacing3=10)
        self.chat_text.tag_configure(
            "weather", foreground="#d6e8ff", background="#2b4a6f",
            font=(self.font_family, 10, "bold"), lmargin1=18, lmargin2=18,
            rmargin=18, spacing1=7, spacing3=10)

        composer = tk.Frame(center, bg=self.BG, padx=16, pady=14)
        composer.pack(fill="x")
        tk.Button(composer, text="＋", command=self._show_plus_menu, bg="#4f545c",
                  fg="white", relief="flat", width=3,
                  font=(self.font_family, 12, "bold")).pack(side="left", padx=(0, 8), ipady=7)
        self.message_entry = tk.Entry(
            composer, bg="#40444b", fg="white", insertbackground="white",
            relief="flat", font=(self.font_family, 11))
        self.message_entry.pack(side="left", fill="x", expand=True, ipady=10)
        self.message_entry.bind("<Return>", self._send_message)
        tk.Button(composer, text="전송", command=self._send_message, bg=self.BRAND,
                  fg="white", relief="flat", padx=18, pady=9,
                  font=(self.font_family, 10, "bold")).pack(side="right", padx=(10, 0))
        self.message_entry.focus_set()

    def _poll_events(self) -> None:
        if self.closed:
            return
        for _ in range(150):
            try:
                command, fields = self.client.events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(command, fields)
        for _ in range(10):
            try:
                success, value, description = self.weather_results.get_nowait()
            except queue.Empty:
                break
            if success:
                self._send_payload("weather", value, description)
            else:
                self._weather_error(value)
        self.root.after(50, self._poll_events)

    def _handle_event(self, command: str, fields: list[str]) -> None:
        try:
            if command == "WELCOME" and len(fields) >= 1:
                self.my_id = int(fields[0])
            elif command == "ROOM_LIST_BEGIN":
                self.rooms.clear()
            elif command == "ROOM_INFO" and len(fields) == 6:
                room_id = int(fields[0])
                self.rooms[room_id] = RoomInfo(
                    room_id, decode_text(fields[1]), decode_bytes(fields[2]),
                    int(fields[3]), fields[4] == "1", int(fields[5]))
                if room_id == self.current_room_id:
                    self.room_owner_id = self.rooms[room_id].owner_id
                    self._refresh_room()
                self._refresh_rooms()
            elif command == "ROOM_LIST_END":
                self._refresh_rooms()
            elif command == "ROOM_RESET" and len(fields) == 1:
                self.current_room_id = int(fields[0])
                # ROOM_STATE/USER_JOIN/HISTORY packets form one room snapshot.
                # Suppress misleading "joined" messages until it is complete.
                self.loading_history = True
                self.users.clear()
                self._stop_gif_animations()
                self.photos.clear()
                self.last_message_date = None
                self.chat_text.configure(state="normal")
                self.chat_text.delete("1.0", "end")
                self.chat_text.configure(state="disabled")
                self._refresh_members()
            elif command == "ROOM_STATE" and len(fields) == 4:
                room_id = int(fields[0])
                self.current_room_id = room_id
                self.room_name = decode_text(fields[1])
                self.room_image = decode_bytes(fields[2])
                self.room_owner_id = int(fields[3])
                current = self.rooms.get(room_id, RoomInfo(room_id, self.room_name))
                current.name = self.room_name
                current.image = self.room_image
                current.owner_id = self.room_owner_id
                self.rooms[room_id] = current
                self._refresh_room()
                self._refresh_rooms()
            elif command in {"USER_JOIN", "USER_UPDATE"} and len(fields) == 4:
                user_id = int(fields[0])
                is_new = user_id not in self.users
                self.users[user_id] = User(
                    decode_text(fields[1]), decode_bytes(fields[2]), decode_text(fields[3]))
                self._refresh_members()
                if command == "USER_JOIN" and is_new and user_id != self.my_id and not self.loading_history:
                    self._system_message(f"{self.users[user_id].name} 님이 입장했습니다.")
                if user_id == self.my_id:
                    me = self.users[user_id]
                    self.my_name, self.my_avatar, self.my_status = me.name, me.avatar, me.status
                    self._refresh_profile()
            elif command == "USER_LEAVE" and len(fields) == 1:
                user = self.users.pop(int(fields[0]), None)
                self._refresh_members()
                if user and not self.loading_history:
                    self._system_message(f"{user.name} 님이 퇴장했습니다.")
            elif command == "HISTORY_BEGIN":
                self.loading_history = True
            elif command == "HISTORY_END":
                self.loading_history = False
            elif command == "CHAT_MESSAGE" and len(fields) == 8:
                message_id, room_id, user_id = int(fields[0]), int(fields[1]), int(fields[2])
                if room_id == self.current_room_id:
                    self.users.setdefault(
                        user_id, User(decode_text(fields[3]), decode_bytes(fields[4])))
                    kind = fields[6]
                    payload: str | bytes
                    if kind == "image":
                        payload = decode_bytes(fields[7])
                    else:
                        payload = decode_text(fields[7])
                    self._append_chat(user_id, fields[5], payload, message_id, kind)
            elif command == "CHAT_ACK" and len(fields) == 3:
                self.pending_messages.pop(fields[0], None)
                self.delivery_label.configure(text="✓ 전송됨", fg="#57f287")
            elif command == "CHAT" and len(fields) == 3:
                self._append_chat(int(fields[0]), fields[1], decode_text(fields[2]), 0)
            elif command == "ERROR" and fields:
                self.pending_messages.clear()
                self.delivery_label.configure(text="전송 실패", fg="#ed4245")
                messagebox.showerror(
                    "서버 오류", self.ERROR_MESSAGES.get(fields[0], fields[0]), parent=self.root)
            elif command == "DISCONNECTED":
                self.pending_messages.clear()
                self._system_message("서버와 연결이 끊어졌습니다.")
                self.delivery_label.configure(text="오프라인", fg="#ed4245")
                self.message_entry.configure(state="disabled")
        except (ValueError, IndexError, tk.TclError):
            self._system_message("해석할 수 없는 서버 패킷을 받았습니다.")

    def _append_chat(self, user_id: int, timestamp: str, message: str | bytes,
                     message_id: int, kind: str = "text") -> None:
        user = self.users.get(user_id, User(f"사용자 {user_id}"))
        try:
            display_time = datetime.fromisoformat(
                timestamp.replace("Z", "+00:00")).astimezone(TOKYO_TIMEZONE)
            date_key = display_time.strftime("%Y-%m-%d")
            time_text = display_time.strftime("%H:%M")
        except ValueError:
            display_time = None
            date_key = ""
            time_text = timestamp

        self.chat_text.configure(state="normal")
        if date_key and date_key != self.last_message_date and display_time is not None:
            self.chat_text.insert(
                "end", display_time.strftime("──────── %Y년 %m월 %d일 ────────\n"), "date")
            self.last_message_date = date_key
        photo = make_photo(self.chat_text, user.avatar, 34)
        if photo:
            self.photos.append(photo)
            self.chat_text.image_create("end", image=photo, padx=4, pady=4)
            self.chat_text.insert("end", "  ")
        else:
            self.chat_text.insert("end", f"[{user.name[:1].upper() if user.name else '?'}]  ", "name")
        self.chat_text.insert("end", user.name, "name")
        self.chat_text.insert("end", f"  {time_text} JST\n", "time")
        self.chat_text.insert("end", "     ")
        if kind == "image" and isinstance(message, bytes):
            animation = None
            if len(self.gif_animations) < MAX_ACTIVE_GIFS:
                used_cache = sum(item.cache_bytes for item in self.gif_animations)
                remaining_cache = MAX_GIF_CACHE_BYTES_TOTAL - used_cache
                if remaining_cache > 0:
                    animation = AnimatedGif.create(
                        self.chat_text, message, 420,
                        min(MAX_GIF_CACHE_BYTES_PER_IMAGE, remaining_cache))
            if animation is not None:
                image_name = self.chat_text.image_create(
                    "end", image=animation.photo, padx=8, pady=6)
                animation.start(image_name)
                self.gif_animations.append(animation)
                self.chat_text.insert("end", "\n", "message")
            else:
                photo = make_photo(self.chat_text, message, 420)
                if photo:
                    self.photos.append(photo)
                    self.chat_text.image_create("end", image=photo, padx=8, pady=6)
                    self.chat_text.insert("end", "\n", "message")
                else:
                    self.chat_text.insert("end", "[표시할 수 없는 이미지]\n", "system")
        elif kind == "sticker" and isinstance(message, str):
            self.chat_text.insert("end", message + "\n", "sticker")
        elif kind == "weather" and isinstance(message, str):
            self.chat_text.insert("end", self._format_weather(message) + "\n", "weather")
        elif isinstance(message, str):
            cursor = 0
            for index, match in enumerate(URL_PATTERN.finditer(message)):
                self.chat_text.insert("end", message[cursor:match.start()], "message")
                url = match.group(0)
                tag = f"link_{message_id}_{index}_{len(self.photos)}"
                self.chat_text.insert("end", url, ("message", tag))
                self.chat_text.tag_configure(tag, foreground="#00a8fc", underline=True)
                self.chat_text.tag_bind(
                    tag, "<Enter>", lambda _e: self.chat_text.configure(cursor="hand2"))
                self.chat_text.tag_bind(
                    tag, "<Leave>", lambda _e: self.chat_text.configure(cursor="arrow"))
                self.chat_text.tag_bind(
                    tag, "<Button-1>", lambda _e, value=url: self._open_url(value))
                cursor = match.end()
            self.chat_text.insert("end", message[cursor:] + "\n", "message")
        else:
            self.chat_text.insert("end", "[지원하지 않는 메시지]\n", "system")
        self.chat_text.configure(state="disabled")
        self.chat_text.see("end")

    def _open_url(self, url: str) -> None:
        if messagebox.askyesno("링크 열기", f"기본 브라우저에서 열까요?\n\n{url}",
                               parent=self.root):
            webbrowser.open(url)

    def _system_message(self, message: str) -> None:
        self.chat_text.configure(state="normal")
        self.chat_text.insert("end", f"• {message}\n", "system")
        self.chat_text.configure(state="disabled")
        self.chat_text.see("end")

    def _stop_gif_animations(self) -> None:
        for animation in self.gif_animations:
            animation.stop()
        self.gif_animations.clear()

    def _send_message(self, _event: tk.Event | None = None) -> str:
        message = self.message_entry.get().strip()
        if not message:
            return "break"
        if len(message.encode("utf-8")) > MAX_MESSAGE_BYTES:
            messagebox.showwarning("메시지 오류", "메시지가 너무 깁니다.", parent=self.root)
            return "break"
        if self._send_payload("text", encode_text(message), message):
            self.message_entry.delete(0, "end")
        return "break"

    def _send_payload(self, kind: str, payload_base64: str, description: str) -> bool:
        request_id = uuid.uuid4().hex[:12]
        try:
            self.pending_messages[request_id] = description
            self.client.send("CHAT", request_id, kind, payload_base64)
            self.delivery_label.configure(text="전송 중…", fg="#fee75c")
            return True
        except OSError as exc:
            self.pending_messages.pop(request_id, None)
            messagebox.showerror("전송 실패", str(exc), parent=self.root)
            return False

    def _send_image(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, title="사진 보내기",
            filetypes=[("PNG 또는 GIF", "*.png *.gif"), ("모든 파일", "*.*")])
        if not path:
            return
        try:
            data = read_image(path)
            if make_photo(self.root, data, 80) is None:
                raise ValueError("PNG 또는 GIF 이미지만 보낼 수 있습니다.")
            self._send_payload("image", encode_bytes(data), f"사진: {Path(path).name}")
        except (OSError, ValueError) as exc:
            messagebox.showerror("사진 오류", str(exc), parent=self.root)

    def _show_stickers(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("스티커 선택")
        dialog.configure(bg=self.SIDEBAR)
        dialog.resizable(False, False)
        stickers = ("😀", "😂", "😍", "🥳", "😎", "😭", "😡", "👍", "👏", "❤️", "🔥", "🎉")
        for index, sticker in enumerate(stickers):
            tk.Button(
                dialog, text=sticker, width=3, relief="flat", bg=self.BG, fg="white",
                activebackground="#4f545c", font=(self.font_family, 22),
                command=lambda value=sticker: self._send_sticker(value, dialog)).grid(
                    row=index // 4, column=index % 4, padx=4, pady=4, ipadx=4, ipady=4)
        dialog.transient(self.root)
        dialog.grab_set()

    def _send_sticker(self, sticker: str, dialog: tk.Toplevel) -> None:
        if self._send_payload("sticker", encode_text(sticker), f"스티커 {sticker}"):
            dialog.destroy()

    def _share_weather(self) -> None:
        city = simpledialog.askstring(
            "날씨 공유", "도시 또는 지역 이름을 입력하세요.", parent=self.root)
        if not city or not city.strip():
            return
        self.delivery_label.configure(text="날씨 조회 중…", fg="#fee75c")
        threading.Thread(
            target=self._weather_worker, args=(city.strip(),), daemon=True).start()

    def _weather_worker(self, city: str) -> None:
        try:
            geocoding_query = urlparse.urlencode({
                "name": city, "count": 1, "language": "ko", "format": "json"})
            geocoding = self._read_json(f"{WEATHER_GEOCODING_URL}?{geocoding_query}")
            results = geocoding.get("results", [])
            if not results:
                raise ValueError("검색된 지역이 없습니다.")
            place = results[0]
            weather_query = urlparse.urlencode({
                "latitude": place["latitude"], "longitude": place["longitude"],
                "current": (
                    "temperature_2m,relative_humidity_2m,apparent_temperature,"
                    "precipitation,weather_code,wind_speed_10m"),
                "timezone": "auto"})
            forecast = self._read_json(f"{WEATHER_FORECAST_URL}?{weather_query}")
            current = forecast.get("current", {})
            card = {
                "location": place.get("name", city),
                "region": place.get("admin1", ""),
                "country": place.get("country", ""),
                "temperature": current.get("temperature_2m"),
                "apparent": current.get("apparent_temperature"),
                "humidity": current.get("relative_humidity_2m"),
                "precipitation": current.get("precipitation"),
                "wind": current.get("wind_speed_10m"),
                "weather_code": current.get("weather_code"),
                "observed_at": current.get("time", ""),
            }
            payload = encode_text(json.dumps(card, ensure_ascii=False, separators=(",", ":")))
            self.weather_results.put((True, payload, f"{city} 날씨"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError,
                urlerror.URLError) as exc:
            self.weather_results.put((False, str(exc), city))

    @staticmethod
    def _read_json(url: str) -> dict[str, object]:
        request = urlrequest.Request(url, headers={"User-Agent": "NetworkChat/3"})
        with urlrequest.urlopen(request, timeout=8) as response:
            value = json.loads(response.read().decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("날씨 서버 응답 형식이 올바르지 않습니다.")
        return value

    def _weather_error(self, message: str) -> None:
        self.delivery_label.configure(text="날씨 조회 실패", fg="#ed4245")
        messagebox.showerror("날씨 조회 실패", message, parent=self.root)

    @staticmethod
    def _format_weather(payload: str) -> str:
        try:
            data = json.loads(payload)
            code = int(data.get("weather_code", -1))
            descriptions = {
                0: "맑음", 1: "대체로 맑음", 2: "부분적으로 흐림", 3: "흐림",
                45: "안개", 48: "서리 안개", 51: "약한 이슬비", 53: "이슬비",
                55: "강한 이슬비", 61: "약한 비", 63: "비", 65: "강한 비",
                71: "약한 눈", 73: "눈", 75: "강한 눈", 80: "소나기",
                81: "소나기", 82: "강한 소나기", 95: "뇌우",
            }
            location = " ".join(filter(None, (
                str(data.get("location", "")), str(data.get("region", "")),
                str(data.get("country", "")))))
            return (
                f"🌦  {location} · {descriptions.get(code, '현재 날씨')}\n"
                f"온도 {data.get('temperature', '-')}°C  ·  "
                f"체감 {data.get('apparent', '-')}°C  ·  "
                f"습도 {data.get('humidity', '-')}%\n"
                f"강수 {data.get('precipitation', '-')} mm  ·  "
                f"풍속 {data.get('wind', '-')} km/h  ·  "
                f"관측 {data.get('observed_at', '-')}")
        except (ValueError, TypeError, AttributeError):
            return "[표시할 수 없는 날씨 정보]"

    def _edit_profile(self) -> None:
        ImageEditDialog(
            self.root, "프로필 설정", "프로필 이름", self.my_name,
            self.my_avatar, self._save_profile, self.my_status)

    def _save_profile(self, name: str, image: bytes, status: str) -> None:
        try:
            self.client.send(
                "PROFILE", encode_text(name), encode_bytes(image), encode_text(status))
        except OSError as exc:
            messagebox.showerror("변경 실패", str(exc), parent=self.root)

    def _edit_room(self) -> None:
        if self.room_owner_id not in (0, self.my_id):
            messagebox.showwarning("권한 없음", "방장만 채팅방 정보를 변경할 수 있습니다.",
                                   parent=self.root)
            return
        ImageEditDialog(
            self.root, "채팅방 설정", "채팅방 이름", self.room_name,
            self.room_image, self._save_room)

    def _save_room(self, name: str, image: bytes) -> None:
        try:
            self.client.send(
                "ROOM_UPDATE", str(self.current_room_id), encode_text(name), encode_bytes(image))
        except OSError as exc:
            messagebox.showerror("변경 실패", str(exc), parent=self.root)

    def _create_room(self) -> None:
        RoomCreateDialog(self.root, self._save_new_room)

    def _save_new_room(self, name: str, image: bytes, password: str) -> None:
        try:
            self.client.send(
                "ROOM_CREATE", encode_text(name), encode_bytes(image), encode_text(password))
        except OSError as exc:
            messagebox.showerror("생성 실패", str(exc), parent=self.root)

    def _join_room(self, room_id: int) -> None:
        if room_id == self.current_room_id:
            return
        room = self.rooms.get(room_id)
        if room is None:
            return
        password = ""
        if room.locked:
            value = simpledialog.askstring(
                "비밀번호방", f"'{room.name}' 방의 비밀번호를 입력하세요.",
                show="*", parent=self.root)
            if value is None:
                return
            password = value
        try:
            self.client.send("ROOM_JOIN", str(room_id), encode_text(password))
        except OSError as exc:
            messagebox.showerror("입장 실패", str(exc), parent=self.root)

    def _open_memo(self) -> None:
        MemoDialog(self.root, self.store.get_text("memo"), self._save_memo)

    def _save_memo(self, content: str) -> None:
        self.store.set_text("memo", content)

    def _show_plus_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label="새 채팅방", command=self._create_room)
        menu.add_command(label="내 메모", command=self._open_memo)
        menu.add_separator()
        menu.add_command(label="사진 보내기", command=self._send_image)
        menu.add_command(label="스티커 보내기", command=self._show_stickers)
        menu.add_command(label="날씨 공유", command=self._share_weather)
        try:
            menu.tk_popup(self.root.winfo_pointerx(), self.root.winfo_pointery())
        finally:
            menu.grab_release()

    def _refresh_room(self) -> None:
        self.room_name_label.configure(text=self.room_name)
        self.header_label.configure(text=f"#  {self.room_name}")
        can_edit = self.room_owner_id in (0, self.my_id)
        self.room_edit_button.configure(state="normal" if can_edit else "disabled")
        photo = make_photo(self.room_photo_label, self.room_image, 74)
        self._room_photo = photo
        if photo:
            self.room_photo_label.configure(image=photo, text="")
        else:
            self.room_photo_label.configure(image="", text="#")

    def _refresh_rooms(self) -> None:
        for child in self.room_list.winfo_children():
            child.destroy()
        for room_id, room in sorted(self.rooms.items()):
            selected = room_id == self.current_room_id
            lock_text = "[잠금] " if room.locked else ""
            button = tk.Button(
                self.room_list, text=f"{lock_text}# {room.name}  ({room.member_count})",
                command=lambda value=room_id: self._join_room(value),
                bg=self.BRAND if selected else self.SIDEBAR,
                fg="white" if selected else self.MUTED,
                activebackground="#40444b", relief="flat", anchor="w", padx=12)
            button.pack(fill="x", padx=6, pady=1, ipady=5)

    def _refresh_profile(self) -> None:
        self.profile_name_label.configure(text=self.my_name)
        identity = "계정" if self.client.identity == "account" else "게스트"
        self.profile_status_label.configure(
            text=f"{self.my_status or '상태 메시지 없음'} · {identity}")
        photo = make_photo(self.profile_photo_label, self.my_avatar, 42)
        self._profile_photo = photo
        if photo:
            self.profile_photo_label.configure(image=photo, text="", width=0)
        else:
            self.profile_photo_label.configure(
                image="", text=self.my_name[:1].upper() if self.my_name else "?", width=4)

    def _show_user_profile(self, user_id: int) -> None:
        user = self.users.get(user_id)
        if user:
            messagebox.showinfo(
                "사용자 프로필",
                f"이름: {user.name}\n상태: {user.status or '상태 메시지 없음'}\n"
                f"사용자 ID: {user_id}", parent=self.root)

    def _refresh_members(self) -> None:
        for child in self.member_list.winfo_children():
            child.destroy()
        self.member_title.configure(text=f"접속자 — {len(self.users)}")
        self._member_photos: list[tk.PhotoImage] = []
        for user_id, user in sorted(self.users.items(), key=lambda item: item[1].name.casefold()):
            row = tk.Frame(self.member_list, bg=self.SIDEBAR, cursor="hand2")
            row.pack(fill="x", padx=10, pady=2)
            photo = make_photo(row, user.avatar, 34)
            if photo:
                self._member_photos.append(photo)
                icon = tk.Label(row, image=photo, bg=self.SIDEBAR)
            else:
                icon = tk.Label(
                    row, text=user.name[:1].upper() if user.name else "?",
                    bg=self.BRAND, fg="white", width=3,
                    font=(self.font_family, 10, "bold"))
            icon.pack(side="left", padx=(3, 8), pady=6)
            labels = tk.Frame(row, bg=self.SIDEBAR)
            labels.pack(side="left", fill="x", expand=True)
            suffix = " (나)" if user_id == self.my_id else ""
            tk.Label(labels, text=user.name + suffix, bg=self.SIDEBAR, fg=self.MUTED,
                     anchor="w").pack(fill="x")
            tk.Label(labels, text=user.status or "온라인", bg=self.SIDEBAR, fg="#72767d",
                     anchor="w", font=(self.font_family, 8)).pack(fill="x")
            for widget in (row, icon, labels, *labels.winfo_children()):
                widget.bind("<Button-1>", lambda _e, value=user_id: self._show_user_profile(value))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._stop_gif_animations()
        self.store.set_text("geometry", self.root.winfo_geometry())
        self.client.close()
        self.root.destroy()


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="multi_server.cc GUI chat client")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--name", default=socket.gethostname())
    parser.add_argument("--username", default="",
                        help="account username; omit for guest mode")
    parser.add_argument("--password", default="",
                        help="account password (visible to local process tools)")
    parser.add_argument("--register", action="store_true",
                        help="register --username instead of logging in")
    parser.add_argument("--tls", action="store_true",
                        help="connect using TLS")
    parser.add_argument("--insecure", action="store_true",
                        help="allow a self-signed TLS certificate (development only)")
    parser.add_argument("--ca-file", default="",
                        help="CA certificate used to verify the TLS server")
    parser.add_argument("--no-dialog", action="store_true",
                        help="connect immediately using command-line values")
    return parser.parse_args()


def main() -> None:
    args = parse_arguments()
    root = tk.Tk()
    configure_ui_fonts(root)
    root.withdraw()
    client: ProtocolClient
    name = args.name
    avatar = b""

    if args.no_dialog:
        mode = "register" if args.register else ("login" if args.username else "guest")
        if mode != "guest" and (not args.username or not args.password):
            messagebox.showerror(
                "연결 실패", "계정 접속에는 --username과 --password가 모두 필요합니다.",
                parent=root)
            root.destroy()
            return
        client = ProtocolClient()
        try:
            client.connect(
                args.host, args.port, name, avatar, mode, args.username, args.password,
                args.tls, args.insecure, args.ca_file)
        except OSError as exc:
            messagebox.showerror("연결 실패", str(exc), parent=root)
            root.destroy()
            return
        host, port = args.host, args.port
    else:
        dialog = ConnectDialog(root, args.host, args.port, args.name)
        root.wait_window(dialog)
        if dialog.result is None:
            root.destroy()
            return
        client, name, avatar, host, port = dialog.result

    root.deiconify()
    endpoint = f"{'tls://' if client.tls_enabled else ''}{host}:{port}"
    ChatApp(root, client, name, avatar, endpoint)
    root.mainloop()


if __name__ == "__main__":
    main()
