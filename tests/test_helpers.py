"""Shared test fakes and CI secret-encryption patch helpers."""

import io
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import ssh_updater.infrastructure.db_store as db_store_module

_ORIG_PROTECT = db_store_module.protect_secret
_ORIG_UNPROTECT = db_store_module.unprotect_secret


def _ci_mock_protect(plaintext: str) -> bytes:
    if not plaintext:
        return b""
    masked = bytes(b ^ 0x5A for b in plaintext.encode("utf-8"))
    return b"CI_ENC:" + masked


def _ci_mock_unprotect(blob: bytes) -> str:
    if not blob:
        return ""
    raw = bytes(blob)
    if raw.startswith(b"CI_ENC:"):
        return bytes(b ^ 0x5A for b in raw[7:]).decode("utf-8")
    return _ORIG_UNPROTECT(blob)


def install_ci_secret_mocks() -> None:
    if sys.platform != "win32":
        db_store_module.protect_secret = _ci_mock_protect
        db_store_module.unprotect_secret = _ci_mock_unprotect


def uninstall_ci_secret_mocks() -> None:
    db_store_module.protect_secret = _ORIG_PROTECT
    db_store_module.unprotect_secret = _ORIG_UNPROTECT


class FakeStdin:
    def __init__(self) -> None:
        self.written = bytearray()
        self.flushed = False
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    def flush(self) -> None:
        self.flushed = True

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self, lines: list[bytes], on_yield=None) -> None:
        self._lines = list(lines)
        self._on_yield = on_yield

    def __iter__(self):
        for line in self._lines:
            yield line
            if self._on_yield is not None:
                self._on_yield(line)


class FakePopenProcess:
    def __init__(self, lines: list[bytes], exit_code: int = 0, on_yield=None) -> None:
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(lines, on_yield=on_yield)
        self._exit_code = exit_code
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True

    def wait(self) -> int:
        return self._exit_code


class FakeHttpResponse:
    def __init__(self, body: bytes = b"{}", status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeStreamResponse(io.BytesIO):
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(body)
        self.status = status
        merged = {"Content-Length": str(len(body))}
        if headers:
            merged.update(headers)
        self.headers = merged

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False
