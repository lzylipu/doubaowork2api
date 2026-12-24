"""豆包电脑版一键凭据抓取（Windows，单文件、无第三方依赖优先）。

用法（在 Windows 上双击 capture-windows.cmd，或命令行运行）：
    python capture_windows.py                              交互式：粘贴安装目录 → 自动探测 → 导出
    python capture_windows.py "C:\\Program Files\\Doubao"     指定安装目录或数据目录
    python capture_windows.py --cdp                         强制通过调试口（CDP）抓取
    python capture_windows.py --relaunch                    需要时重启客户端并开调试口抓取
    python capture_windows.py --upload http://网关:18789 --password 管理员密码
    python capture_windows.py --out doubao-account.json    指定导出文件

抓取内容：豆包 Cookie（含 HttpOnly）、device_id、web_id、客户端版本、UA / Chromium 版本。
抓取到的凭证保存为 JSON 文件，可通过管理面板「导入账号」上传，或由本脚本直接上传到网关。
脚本不会打印 Cookie 原文。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_PORT = 30813
EXPORT_FORMAT = "doubaowork-account/export/v1"
EXE_NAMES = ("Doubao.exe", "DoubaoWork.exe", "doubao.exe")


class CaptureError(RuntimeError):
    pass


# ------------------------------------------------------------------ 探测

def _known_data_dirs() -> list[Path]:
    candidates: list[Path] = []
    local = os.getenv("LOCALAPPDATA", "")
    roaming = os.getenv("APPDATA", "")
    if local:
        for name in ("DoubaoWork", "Doubao", "DoubaoWorkHelper"):
            base = Path(local) / name
            candidates.extend([base / "User Data", base])
    if roaming:
        for name in ("DoubaoWork", "Doubao"):
            base = Path(roaming) / name
            candidates.extend([base / "User Data", base])
    return candidates


def _cookie_db(profile: Path) -> Path | None:
    """Return the Cookies sqlite file of a Chromium profile directory."""
    for relative in ("Network/Cookies", "Cookies"):
        candidate = profile / relative
        if candidate.is_file():
            return candidate
    return None


def _has_cookies(profile: Path) -> bool:
    return _cookie_db(profile) is not None


def _profile_dir(user_data_dir: Path) -> Path:
    default = user_data_dir / "Default"
    if _has_cookies(default):
        return default
    profiles = sorted(
        path for path in user_data_dir.iterdir()
        if path.is_dir() and _has_cookies(path)
    )
    if not profiles:
        raise CaptureError("没有在数据目录里找到 Cookie 数据库（请先登录豆包客户端）。")
    return profiles[0]


def _find_exe(root: Path) -> Path | None:
    if root.is_file() and root.suffix.lower() == ".exe":
        return root
    if not root.is_dir():
        return None
    exact = {name.lower() for name in EXE_NAMES}
    fuzzy: Path | None = None
    for depth in range(4):
        pattern = "*/" * depth + "*.exe"
        for path in sorted(root.glob(pattern)):
            if not path.is_file():
                continue
            name = path.name.lower()
            if name in exact:
                return path
            if fuzzy is None and "doubao" in name and "uninst" not in name:
                fuzzy = path
    return fuzzy


def _running_exe() -> Path | None:
    """Windows: ask the running client process where its exe lives."""
    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process -Name Doubao,DoubaoWork,doubao -ErrorAction SilentlyContinue "
             "| Where-Object { $_.Path } | Select-Object -First 1 -ExpandProperty Path"],
            capture_output=True, text=True, timeout=15,
        )
        candidate = result.stdout.strip().splitlines()
        if candidate:
            path = Path(candidate[0].strip())
            if path.is_file():
                return path
    except Exception:
        pass
    return None


def probe_location(raw: str | None) -> dict[str, object]:
    """从用户给的路径（安装目录/数据目录/exe）推断可用的数据目录和客户端程序。"""
    roots: list[Path] = []
    if raw:
        given = Path(raw.strip().strip('"').strip("'")).expanduser()
        if not given.exists():
            raise CaptureError(f"路径不存在：{given}")
        roots.append(given)
        if given.is_file():
            roots.append(given.parent)
        roots.append(given / "User Data")
        roots.extend(list(given.glob("*/User Data")))
        roots.extend(list(given.glob("*/*/User Data")))
        # 兼容 "C:\Program Files\Doubao\Application\<ver>" 这类安装布局
        roots.extend(list(given.glob("Application/*")))
        if given.is_file():
            roots.extend(list(given.parent.glob("*/User Data")))
    roots.extend(_known_data_dirs())
    exe = _running_exe()
    install_roots = list(roots)
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.getenv(env_name)
        if base:
            install_roots.extend([Path(base) / "Doubao", Path(base) / "DoubaoWork"])
    program_local = os.getenv("LOCALAPPDATA")
    if program_local:
        install_roots.append(Path(program_local) / "Programs" / "Doubao")
        install_roots.extend(sorted((Path(program_local) / "Doubao" / "Application").glob("*")))
    for candidate in install_roots:
        if candidate.is_file():
            continue
        if exe is None:
            exe = _find_exe(candidate)
    def has_profile(directory: Path) -> bool:
        try:
            return (directory / "Local State").is_file() and any(
                _has_cookies(child) for child in [directory / "Default"] + [
                    item for item in directory.iterdir() if item.is_dir()
                ]
            )
        except OSError:
            return False

    def has_profile_dir(directory: Path) -> bool:
        """用户直接粘贴了 Default/xxx 这类 profile 目录本身。"""
        return (directory.parent / "Local State").is_file() and _has_cookies(directory)

    if raw:
        given = Path(raw.strip().strip('"').strip("'")).expanduser()
        if given.is_dir() and has_profile_dir(given):
            return {"exe": _find_exe(given.parent), "data_dir": given.parent}

    data_dir = next((path for path in roots if has_profile(path)), None)
    if data_dir is None:
        raise CaptureError(
            "没有找到豆包客户端的数据目录（包含 Local State 与 Cookie 数据库）。\n"
            "请粘贴豆包电脑版的安装目录，例如 %LOCALAPPDATA%\\DoubaoWork 或 C:\\Program Files\\Doubao。"
        )
    return {"exe": exe, "data_dir": data_dir}


# ------------------------------------------------------------------ 离线解密

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        raise CaptureError("Cookie 离线解密仅支持 Windows。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise CaptureError("无法用当前 Windows 用户解密数据（需与原客户端同一账号登录）。")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _strip_app_prefix(plaintext: bytes) -> bytes:
    if len(plaintext) <= 32:
        return plaintext
    prefix, value = plaintext[:32], plaintext[32:]
    binary = any(byte < 32 or byte > 126 for byte in prefix)
    text = bool(value) and all(32 <= byte <= 126 for byte in value)
    return value if binary and text else plaintext


def _cookie_key(data_dir: Path) -> bytes:
    local_state = data_dir / "Local State"
    try:
        payload = json.loads(local_state.read_text(encoding="utf-8"))
        encrypted = base64.b64decode(payload["os_crypt"]["encrypted_key"])
    except (OSError, KeyError, ValueError):
        raise CaptureError("无法读取客户端 Cookie 加密密钥（Local State）。") from None
    if not encrypted.startswith(b"DPAPI"):
        raise CaptureError("不支持的 Cookie 加密格式（可能缺少 DPAPI 封装）。")
    key = _dpapi_unprotect(encrypted[5:])
    if len(key) != 32:
        raise CaptureError("Cookie 加密密钥长度异常。")
    return key


# ------------------------------------------------------------------ 纯 Python AES-256-GCM
# Windows 上不一定装了 cryptography 库，这里自带一份最小实现，零第三方依赖。

def _build_sbox() -> list[int]:
    sbox = [0] * 256
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        x ^= ((q << 1) | (q >> 7)) & 0xFF
        x ^= ((q << 2) | (q >> 6)) & 0xFF
        x ^= ((q << 3) | (q >> 5)) & 0xFF
        x ^= ((q << 4) | (q >> 4)) & 0xFF
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _build_sbox()


def _aes_xtime(value: int) -> int:
    value <<= 1
    if value & 0x100:
        value = (value ^ 0x1B) & 0xFF
    return value


def _aes_expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 32:
        raise ValueError("AES-256 key must be 32 bytes")
    nk = 8
    words = [list(key[index * 4:index * 4 + 4]) for index in range(nk)]
    rcon = 1
    for index in range(nk, 60):
        temp = words[index - 1][:]
        if index % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[byte] for byte in temp]
            temp[0] ^= rcon
            rcon = _aes_xtime(rcon)
        elif index % nk == 4:
            temp = [_SBOX[byte] for byte in temp]
        words.append([words[index - nk][column] ^ temp[column] for column in range(4)])
    return words


def _aes_add_key(state: list[int], words: list[list[int]]) -> None:
    flat = b"".join(bytes(word) for word in words)
    for index in range(16):
        state[index] ^= flat[index]


def _aes_block(round_keys: list[list[int]], block: bytes) -> bytes:
    state = list(block)
    _aes_add_key(state, round_keys[:4])
    for rnd in range(1, len(round_keys) // 4 - 1):
        state[:] = [_SBOX[byte] for byte in state]
        for row in range(1, 4):
            values = [state[row + 4 * column] for column in range(4)]
            for column in range(4):
                state[row + 4 * column] = values[(column + row) % 4]
        for column in range(4):
            a0, a1, a2, a3 = state[4 * column:4 * column + 4]
            x0, x1, x2, x3 = (_aes_xtime(value) for value in (a0, a1, a2, a3))
            state[4 * column:4 * column + 4] = [
                x0 ^ (x1 ^ a1) ^ a2 ^ a3,
                a0 ^ x1 ^ (x2 ^ a2) ^ a3,
                a0 ^ a1 ^ x2 ^ (x3 ^ a3),
                (x0 ^ a0) ^ a1 ^ a2 ^ x3,
            ]
        _aes_add_key(state, round_keys[rnd * 4:(rnd + 1) * 4])
    state[:] = [_SBOX[byte] for byte in state]
    for row in range(1, 4):
        values = [state[row + 4 * column] for column in range(4)]
        for column in range(4):
            state[row + 4 * column] = values[(column + row) % 4]
    _aes_add_key(state, round_keys[-4:])
    return bytes(state)


def _gf_mul(x: int, y: int) -> int:
    result = 0
    value = y
    for index in range(128):
        if (x >> (127 - index)) & 1:
            result ^= value
        if value & 1:
            value = (value >> 1) ^ 0xE1000000000000000000000000000000
        else:
            value >>= 1
    return result


def _aes_gcm_decrypt(key: bytes, nonce: bytes, data: bytes) -> bytes:
    if len(nonce) != 12 or len(data) < 16:
        raise ValueError("unsupported AES-GCM frame")
    ciphertext, tag = data[:-16], data[-16:]
    round_keys = _aes_expand_key(key)
    hash_key = int.from_bytes(_aes_block(round_keys, b"\x00" * 16), "big")
    counter = nonce + b"\x00\x00\x00\x01"
    stream = counter
    plaintext = bytearray()
    for offset in range(0, len(ciphertext), 16):
        low = (int.from_bytes(stream[12:], "big") + 1) & 0xFFFFFFFF
        stream = stream[:12] + low.to_bytes(4, "big")
        keystream = _aes_block(round_keys, stream)
        plaintext.extend(a ^ b for a, b in zip(ciphertext[offset:offset + 16], keystream))
    padded = ciphertext + b"\x00" * ((-len(ciphertext)) % 16)
    lengths = b"\x00" * 8 + (len(ciphertext) * 8).to_bytes(8, "big")
    digest = 0
    for offset in range(0, len(padded) + len(lengths), 16):
        block = (padded + lengths)[offset:offset + 16]
        digest = _gf_mul(digest ^ int.from_bytes(block, "big"), hash_key)
    expected = bytes(
        a ^ b for a, b in zip(_aes_block(round_keys, nonce + b"\x00\x00\x00\x01"),
                              digest.to_bytes(16, "big"))
    )
    if len(tag) != 16 or any(a != b for a, b in zip(expected, tag)):
        raise ValueError("AES-GCM authentication failed")
    return bytes(plaintext)


def _decrypt_cookie(encrypted: bytes, key: bytes) -> str:
    if not encrypted:
        return ""
    if encrypted[:3] in (b"v10", b"v11"):
        nonce, ciphertext = encrypted[3:15], encrypted[15:]
        plaintext = _strip_app_prefix(_aes_gcm_decrypt(key, nonce, ciphertext))
        return plaintext.decode("utf-8")
    return _dpapi_unprotect(encrypted).decode("utf-8")


def _read_shared(path: Path) -> bytes:
    """Read a file that Chromium may be holding with an exclusive lock (Windows)."""
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                         ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                         ctypes.c_void_p]
        kernel32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                      ctypes.c_void_p, ctypes.c_void_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateFileW(
            str(path), 0x80000000, 0x7,  # GENERIC_READ, share read/write/delete
            None, 3, 0x80, None,  # OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
        )
        if handle in (None, -1, 0xFFFFFFFFFFFFFFFF):
            raise OSError(ctypes.get_last_error(), "CreateFileW failed", str(path))
        try:
            chunks = []
            buffer = ctypes.create_string_buffer(1 << 20)
            read = ctypes.c_uint32(0)
            while kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
                if read.value == 0:
                    break
                chunks.append(buffer.raw[:read.value])
            return b"".join(chunks)
        finally:
            kernel32.CloseHandle(handle)
    return path.read_bytes()


def _read_cookies(profile: Path, key: bytes) -> dict[str, str]:
    source = _cookie_db(profile)
    if source is None:
        raise CaptureError("没有在数据目录里找到 Cookie 数据库（请先登录豆包客户端）。")
    temporary = tempfile.mkdtemp(prefix="doubao-cookies-")
    destination = Path(temporary) / "Cookies"
    try:
        try:
            destination.write_bytes(_read_shared(source))
        except OSError as exc:
            raise CaptureError(
                "豆包客户端正在运行并占用 Cookie 数据库，请完全退出客户端后重试，"
                "或加 --relaunch 让脚本重启客户端抓取。"
            ) from exc
        wal = source.with_name(source.name + "-wal")
        if wal.is_file():
            try:
                destination.with_name(destination.name + "-wal").write_bytes(_read_shared(wal))
            except OSError:
                pass
        connection = sqlite3.connect(str(destination))
        try:
            rows = connection.execute(
                "SELECT host_key, name, value, encrypted_value FROM cookies "
                "WHERE host_key = 'doubao.com' OR host_key LIKE '%.doubao.com'"
            ).fetchall()
        finally:
            connection.close()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    cookies: dict[str, str] = {}
    for _, name, value, encrypted in rows:
        if not name:
            continue
        if value:
            cookies[str(name)] = str(value)
            continue
        try:
            cookies[str(name)] = _decrypt_cookie(bytes(encrypted or b""), key)
        except Exception as exc:
            print(f"  [warn] Cookie {name} 解密失败：{exc}")
    if not cookies:
        raise CaptureError("没有读取到可用的豆包 Cookie。")
    return cookies


# ------------------------------------------------------------------ 本地存储身份

def _leveldb_bytes(profile: Path) -> bytes:
    storage = profile / "Local Storage" / "leveldb"
    if not storage.is_dir():
        return b""
    chunks = []
    for path in sorted(storage.iterdir()):
        if path.is_file() and path.suffix in (".ldb", ".log"):
            try:
                chunks.append(path.read_bytes())
            except OSError:
                continue
    return b"\n".join(chunks)


def _storage_values(data: bytes, key: str) -> list[dict]:
    marker = key.encode("utf-8")
    values, decoder, start = [], json.JSONDecoder(), 0
    while True:
        index = data.find(marker, start)
        if index < 0:
            break
        start = index + len(marker)
        brace = data.find(b"{", start, start + 64)
        if brace < 0:
            continue
        try:
            value, _ = decoder.raw_decode(data[brace:brace + 8192].decode("utf-8", "ignore"))
        except ValueError:
            continue
        if isinstance(value, dict):
            values.append(value)
    return values


def _storage_identity(profile: Path) -> dict[str, str]:
    data = _leveldb_bytes(profile)
    if not data:
        return {}
    result: dict[str, str] = {}

    def pick(key: str, *names: str) -> str:
        for value in reversed(_storage_values(data, key)):
            for name in names:
                item = value.get(name)
                if isinstance(item, (str, int)) and str(item).strip():
                    return str(item).strip()
        return ""

    result["device_id"] = pick("client_device_info", "deviceId", "deviceIdCustom")
    result["client_version"] = pick("client_device_info", "clientVersion", "appVersion")
    result["chromium_version"] = pick("client_device_info", "chromiumVersion")
    result["channel"] = pick("client_device_info", "appChannel", "channel")
    result["user_agent"] = pick("client_device_info", "userAgent")
    result["web_id"] = pick("samantha_web_web_id", "web_id")
    if not result["chromium_version"]:
        result["chromium_version"] = pick("client_brand_info", "chromiumVersion")
    if not result["client_version"]:
        result["client_version"] = pick("client_brand_info", "version")
    return {key: value for key, value in result.items() if value}


def _tea_identity(data: bytes) -> tuple[str, str]:
    """旧式 Tea SDK 记录里的 user_unique_id / web_id（localStorage 缺失时兜底）。"""
    if not data:
        return "", ""
    objects, decoder = [], json.JSONDecoder()
    text = data.decode("utf-8", "ignore")
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            break
        try:
            value, consumed = decoder.raw_decode(text, start)
            if isinstance(value, dict):
                objects.append(value)
            index = start + max(consumed, 1)
        except ValueError:
            index = start + 1
    preferred = [o for o in objects if o.get("user_unique_id") and o.get("web_id")]
    fallback = [o for o in objects if o.get("web_id") and o.get("timestamp")]
    candidates = preferred or fallback
    if not candidates:
        return "", ""
    latest = max(candidates, key=lambda item: int(item.get("timestamp") or 0))
    return str(latest.get("user_unique_id") or ""), str(latest.get("web_id") or "")


def offline_capture(data_dir: Path) -> dict[str, str]:
    profile = _profile_dir(data_dir)
    key = _cookie_key(data_dir)
    cookies = _read_cookies(profile, key)
    identity = _storage_identity(profile)
    tea_device, tea_web = _tea_identity(_leveldb_bytes(profile))
    device_id = identity.get("device_id") or tea_device
    web_id = identity.get("web_id") or tea_web
    if not device_id or not web_id:
        raise CaptureError("没拿到客户端设备标识（device_id / web_id），请先在客户端登录一次。")
    return {
        "source": "offline",
        "cookies": cookies,
        "device_id": device_id,
        "web_id": web_id,
        "client_version": identity.get("client_version", ""),
        "chromium_version": identity.get("chromium_version", ""),
        "channel": identity.get("channel", ""),
        "user_agent": identity.get("user_agent", ""),
    }


# ------------------------------------------------------------------ CDP（调试口）

class _WebSocket:
    """够用的最小 WebSocket 客户端（只发文本帧、收文本帧）。"""

    def __init__(self, url: str, timeout: float = 30.0):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        handshake = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(handshake.encode())
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CaptureError("调试口连接被关闭。")
            buffer += chunk
        head, _, rest = buffer.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n")[0]:
            raise CaptureError(f"调试口握手失败：{head[:120]!r}")
        self.buffer = rest

    def _read(self, count: int) -> bytes:
        while len(self.buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise CaptureError("调试口连接断开。")
            self.buffer += chunk
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def send(self, text: str) -> None:
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = secrets.token_bytes(4)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv(self) -> str:
        fragments: list[bytes] = []
        while True:
            first, second = self._read(2)
            opcode, length = first & 0x0F, second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            masked = bool(second & 0x80)
            mask = self._read(4) if masked else b""
            payload = self._read(length)
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x9:  # ping
                self.sock.sendall(bytes([0x8A, 0x80]) + secrets.token_bytes(4))
                continue
            if opcode == 0x8:
                raise CaptureError("调试口连接已关闭。")
            fragments.append(payload)
            if first & 0x80:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _http_json(url: str, timeout: float = 3.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def cdp_alive(port: int) -> bool:
    try:
        _http_json(f"http://127.0.0.1:{port}/json/version")
        return True
    except Exception:
        return False


def _pick_page(port: int, timeout: float = 40.0) -> dict:
    priorities = (
        lambda url: url.rstrip("/").endswith("doubao-chat/chat"),
        lambda url: "doubao.com/chat" in url,
        lambda url: "doubao.com" in url,
        lambda url: True,
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            tabs = _http_json(f"http://127.0.0.1:{port}/json/list")
        except Exception:
            time.sleep(1)
            continue
        pages = [tab for tab in tabs if tab.get("type") == "page"]
        for predicate in priorities:
            hits = [tab for tab in pages if predicate(tab.get("url", ""))]
            if hits:
                return hits[0]
        time.sleep(1)
    raise CaptureError(f"端口 {port} 上找不到豆包页面。")


def _cdp_call(ws: _WebSocket, method: str, params: dict | None = None, counter: list | None = None) -> dict:
    counter[0] += 1
    message_id = counter[0]
    ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
    deadline = time.time() + 60
    while time.time() < deadline:
        message = json.loads(ws.recv())
        if message.get("id") == message_id:
            if "error" in message:
                raise CaptureError(f"{method}: {message['error']}")
            return message.get("result", {})
    raise CaptureError(f"{method} 超时。")


def _relaunch_with_debug_port(exe: Path, port: int) -> None:
    stem = exe.stem + ".exe"
    subprocess.run(["taskkill", "/IM", stem, "/F"], capture_output=True, check=False)
    time.sleep(2)
    subprocess.Popen(
        [str(exe), f"--remote-debugging-port={port}", "--remote-allow-origins=*"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
    )
    deadline = time.time() + 40
    while time.time() < deadline:
        if cdp_alive(port):
            return
        time.sleep(1)
    raise CaptureError("已尝试重启豆包客户端，但调试口没有就绪。")


def cdp_capture(port: int, exe: Path | None, relaunch: bool) -> dict[str, str]:
    if not cdp_alive(port):
        if not relaunch or exe is None:
            raise CaptureError(
                f"调试口 {port} 未开启。可关闭客户端后重新运行并加 --relaunch。"
            )
        _relaunch_with_debug_port(exe, port)
    page = _pick_page(port)
    ws = _WebSocket(page["webSocketDebuggerUrl"])
    counter = [0]
    try:
        cookies: dict[str, str] = {}
        for url in ("https://www.doubao.com", "https://doubao.com"):
            try:
                result = _cdp_call(ws, "Network.getCookies", {"urls": [url]}, counter)
            except Exception:
                continue
            # Network.getAllCookies covers HttpOnly cookies for the whole profile;
            # getCookies by URL is kept as a fallback for older clients.
            for item in result.get("cookies", []):
                if item.get("name"):
                    cookies[item["name"]] = item.get("value", "")
        try:
            result = _cdp_call(ws, "Network.getAllCookies", {}, counter)
            for item in result.get("cookies", []):
                domain = str(item.get("domain", "")).lstrip(".")
                if (domain == "doubao.com" or domain.endswith(".doubao.com")) and item.get("name"):
                    cookies[item["name"]] = item.get("value", "")
        except Exception:
            pass
        if not (cookies.get("sessionid") or cookies.get("sessionid_ss")):
            raise CaptureError("没抓到登录 Cookie（sessionid 缺失），请先在客户端登录豆包。")
        script = """
        (() => {
          const out = {};
          const read = (key) => {
            try {
              const raw = localStorage.getItem(key);
              return raw ? JSON.parse(raw) : {};
            } catch (e) { return {}; }
          };
          const info = read('client_device_info');
          const web = read('samantha_web_web_id');
          const brand = read('client_brand_info');
          out.device_id = info.deviceId || info.deviceIdCustom || '';
          out.client_version = info.clientVersion || info.appVersion || brand.version || '';
          out.chromium_version = info.chromiumVersion || brand.chromiumVersion || '';
          out.channel = info.appChannel || info.channel || '';
          out.user_agent = info.userAgent || navigator.userAgent || '';
          out.web_id = web.web_id || '';
          return out;
        })()
        """
        evaluated = _cdp_call(ws, "Runtime.evaluate", {
            "expression": script, "returnByValue": True, "awaitPromise": True,
        }, counter)
        info = evaluated.get("result", {}).get("value") or {}
        device_id = str(info.get("device_id") or "").strip()
        web_id = str(info.get("web_id") or "").strip()
        if not device_id:
            fingerprint = cookies.get("s_v_web_id", "")
            device_id = fingerprint.split("_")[1] if "_" in fingerprint else ""
        if not device_id:
            raise CaptureError("没拿到 device_id（客户端本地存储为空）。")
        return {
            "source": "cdp",
            "cookies": cookies,
            "device_id": device_id,
            "web_id": web_id,
            "client_version": str(info.get("client_version") or ""),
            "chromium_version": str(info.get("chromium_version") or ""),
            "channel": str(info.get("channel") or ""),
            "user_agent": str(info.get("user_agent") or ""),
        }
    finally:
        ws.close()


# ------------------------------------------------------------------ 输出 / 上传

def build_bundle(captured: dict) -> dict:
    account = {
        "cookies": captured["cookies"],
        "device_id": captured["device_id"],
        "web_id": captured["web_id"],
        "client_profile": "desktop",
    }
    for key in ("client_version", "user_agent", "chromium_version", "channel"):
        if captured.get(key):
            account[key] = captured[key]
    if captured["cookies"].get("s_v_web_id"):
        account["fingerprint"] = captured["cookies"]["s_v_web_id"]
    return {
        "format": EXPORT_FORMAT,
        "exported_at": int(time.time()),
        "source": captured.get("source", ""),
        "account": account,
    }


def upload_bundle(bundle: dict, base_url: str, password: str, timeout: float = 30.0) -> dict:
    base = base_url.rstrip("/")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
    )

    def post(path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            base + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise CaptureError(f"上传失败（HTTP {exc.code}）：{detail}") from None
        except urllib.error.URLError as exc:
            raise CaptureError(f"无法连接网关 {base}：{exc.reason}") from None

    post("/admin/login", {"password": password})
    return post("/admin/accounts/import", {"account": bundle["account"]})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="豆包电脑版凭据一键抓取")
    parser.add_argument("path", nargs="?", help="豆包客户端安装目录或数据目录（可留空自动探测）")
    parser.add_argument("--out", default="doubao-account-export.json", help="导出文件路径")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="CDP 调试端口")
    parser.add_argument("--cdp", action="store_true", help="强制走调试口抓取")
    parser.add_argument("--relaunch", action="store_true", help="调试口未开启时重启客户端再抓")
    parser.add_argument("--upload", metavar="URL", help="抓取后直接上传到网关，例如 http://127.0.0.1:18789")
    parser.add_argument("--password", help="网关管理员密码（配合 --upload）")
    parser.add_argument("--no-prompt", action="store_true", help="非交互模式，失败时不询问")
    args = parser.parse_args(argv)

    if os.name != "nt":
        print("[i] 非 Windows 环境：仅离线解析部分可用（无法启动/解密本机客户端）。")

    raw_path = args.path
    print("== 1/3 探测客户端与数据目录 ==")
    captured = None
    location: dict[str, object] = {}
    if not raw_path:
        try:
            location = probe_location(None)
        except CaptureError:
            location = {}
        if not location and not args.no_prompt:
            print("未自动找到豆包电脑版的数据目录。")
            print("请粘贴豆包电脑版的安装目录（例如 C:\\Program Files\\Doubao），直接回车跳过：")
            raw_path = input("> ").strip() or None
    if not location:
        try:
            location = probe_location(raw_path)
        except CaptureError as exc:
            print(f"  [warn] 目录探测未完成：{exc}")
    if location:
        print(f"  数据目录: {location['data_dir']}")
        print(f"  客户端程序: {location['exe'] or '未找到（离线模式不需要）'}")

    print("== 2/3 抓取 Cookie 与设备身份 ==")
    errors: list[str] = []
    if args.cdp or cdp_alive(args.port):
        try:
            captured = cdp_capture(args.port, location.get("exe"), args.relaunch)
        except Exception as exc:
            errors.append(f"CDP: {exc}")
            if args.cdp and not location:
                print(f"[!] {exc}")
                return 1
    if captured is None and location.get("data_dir"):
        try:
            captured = offline_capture(location["data_dir"])
        except Exception as exc:
            errors.append(f"离线: {exc}")
    if captured is None and location.get("exe") and not args.no_prompt and not cdp_alive(args.port):
        try:
            print("  [i] 离线抓取失败，改用调试口（CDP）重启客户端抓取…")
            captured = cdp_capture(args.port, location["exe"], True)
        except Exception as exc:
            errors.append(f"CDP 自动重启: {exc}")
    if captured is None and args.relaunch and location.get("exe"):
        try:
            captured = cdp_capture(args.port, location["exe"], True)
        except Exception as exc:
            errors.append(f"CDP 重启: {exc}")
    if captured is None:
        print("[!] 抓取失败：")
        for error in errors:
            print(f"    - {error}")
        print("    提示：请先完全退出豆包电脑版；仍失败可加 --relaunch 由脚本重启客户端抓取。")
        return 1

    print(f"  来源: {captured['source']}")
    print(f"  device_id: {captured['device_id']}")
    print(f"  web_id: {captured['web_id']}")
    if captured.get("client_version"):
        print(f"  客户端版本: {captured['client_version']}")
    cookie_names = sorted(captured["cookies"])
    print(f"  Cookie: {len(cookie_names)} 个（含 sessionid={bool(captured['cookies'].get('sessionid'))}、"
          f"s_v_web_id={bool(captured['cookies'].get('s_v_web_id'))}、ttwid={bool(captured['cookies'].get('ttwid'))}）")

    print("== 3/3 导出 ==")
    bundle = build_bundle(captured)
    output = Path(args.out).expanduser().resolve()
    output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(output, 0o600)
    except OSError:
        pass
    print(f"  已保存: {output}")
    print("  该文件包含登录凭证，请勿发送给他人；用后建议删除。")

    upload_url = args.upload
    password = args.password
    if upload_url and not password and not args.no_prompt:
        password = input("请输入网关管理员密码: ").strip()
    if upload_url:
        try:
            result = upload_bundle(bundle, upload_url, password or "")
            imported = result.get("imported") or []
            print(f"  上传成功: 导入 {len(imported)} 个账号 {imported}")
            if result.get("errors"):
                print(f"  警告: {result['errors']}")
        except CaptureError as exc:
            print(f"  [!] {exc}")
            print("  可以把导出的 JSON 文件在管理面板「导入账号」中手动上传。")
            return 1
    else:
        print("  下一步：打开网关管理面板 → 账号 → 导入账号 → 上传该 JSON 文件，")
        print("          或重新运行并加 --upload http://网关地址:18789 直接上传。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
