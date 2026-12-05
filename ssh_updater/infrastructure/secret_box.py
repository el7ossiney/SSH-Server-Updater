"""Cross-platform secret storage using Windows DPAPI, macOS Keychain, or Linux Secret Service."""

import secrets
import subprocess
import sys


KEYCHAIN_PREFIX = b"KEYCHAIN:v1:"
LIBSECRET_PREFIX = b"LIBSECRET:v1:"
SERVICE_NAME = "ssh-server-updater"


if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes as wt

    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wt.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wt.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wt.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wt.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wt.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _win_protect(plaintext: str) -> bytes:
        raw = plaintext.encode("utf-8")
        buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        in_blob = _DATA_BLOB(len(raw), buf)
        out_blob = _DATA_BLOB()

        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise RuntimeError("DPAPI CryptProtectData failed.")

        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                _kernel32.LocalFree(out_blob.pbData)

    def _win_unprotect(blob: bytes) -> str:
        raw = bytes(blob)
        buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        in_blob = _DATA_BLOB(len(raw), buf)
        out_blob = _DATA_BLOB()

        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise RuntimeError("DPAPI CryptUnprotectData failed.")

        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
        finally:
            if out_blob.pbData:
                _kernel32.LocalFree(out_blob.pbData)


def _macos_protect(plaintext: str) -> bytes:
    ref = secrets.token_hex(16)
    proc = subprocess.run(
        [
            "security",
            "add-generic-password",
            "-U",
            "-a",
            ref,
            "-s",
            SERVICE_NAME,
            "-w",
            plaintext,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"macOS Keychain store failed: {proc.stderr.strip()}")
    return KEYCHAIN_PREFIX + ref.encode("ascii")


def _macos_unprotect(ref: str) -> str:
    proc = subprocess.run(
        [
            "security",
            "find-generic-password",
            "-a",
            ref,
            "-s",
            SERVICE_NAME,
            "-w",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError("Failed to read secret from macOS Keychain.")
    return proc.stdout.rstrip("\r\n")


def _linux_protect(plaintext: str) -> bytes:
    ref = secrets.token_hex(16)
    try:
        proc = subprocess.run(
            [
                "secret-tool",
                "store",
                "--label=SSH Server Updater",
                "service",
                SERVICE_NAME,
                "key",
                ref,
            ],
            input=plaintext,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "secret-tool is required on Linux to store secrets securely "
            "(install with: sudo apt install libsecret-tools)."
        ) from exc
    if proc.returncode != 0:
        raise RuntimeError(f"Linux Secret Service store failed: {proc.stderr.strip()}")
    return LIBSECRET_PREFIX + ref.encode("ascii")


def _linux_unprotect(ref: str) -> str:
    try:
        proc = subprocess.run(
            ["secret-tool", "lookup", "service", SERVICE_NAME, "key", ref],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "secret-tool is required on Linux to read stored secrets "
            "(install with: sudo apt install libsecret-tools)."
        ) from exc
    if proc.returncode != 0:
        raise RuntimeError("Failed to read secret from Linux Secret Service.")
    return proc.stdout.rstrip("\r\n")


def protect_secret(plaintext: str) -> bytes:
    """Encrypt or store a UTF-8 secret securely using the OS native keyring/DPAPI."""
    if plaintext == "":
        return b""

    if sys.platform == "win32":
        return _win_protect(plaintext)
    if sys.platform == "darwin":
        return _macos_protect(plaintext)
    return _linux_protect(plaintext)


def unprotect_secret(blob: bytes) -> str:
    """Decrypt or retrieve a stored secret from the OS native keyring/DPAPI."""
    if not blob:
        return ""

    raw = bytes(blob)
    if raw.startswith(KEYCHAIN_PREFIX):
        if sys.platform != "darwin":
            raise RuntimeError("macOS Keychain secret cannot be decrypted on this OS.")
        return _macos_unprotect(raw[len(KEYCHAIN_PREFIX) :].decode("ascii"))
    if raw.startswith(LIBSECRET_PREFIX):
        if sys.platform.startswith("win") or sys.platform == "darwin":
            raise RuntimeError("Linux Secret Service entry cannot be decrypted on this OS.")
        return _linux_unprotect(raw[len(LIBSECRET_PREFIX) :].decode("ascii"))

    if sys.platform == "win32":
        return _win_unprotect(raw)

    raise RuntimeError("Unsupported or cross-OS encrypted secret format.")
