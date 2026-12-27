"""Google Sheets channel through an Apps Script JSON backend."""

from __future__ import annotations

import ctypes
import json
import os
import urllib.error
import urllib.request
from ctypes import wintypes
from typing import Any

HEADER = ["Id", "Task", "Status", "Category", "Reply", "Result", "CreatedAt", "Parent", "Thread", "ReplyTo"]


class ChannelError(RuntimeError):
    pass


def _credential_manager_secret(target: str) -> str:
    """Read a Generic Credential without printing or persisting its value."""
    if os.name != "nt":
        return ""

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    pointer = ctypes.POINTER(CREDENTIALW)()
    advapi32 = ctypes.WinDLL("Advapi32.dll")
    advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    if not advapi32.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        return ""
    try:
        cred = pointer.contents
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        for encoding in ("utf-16-le", "utf-8"):
            try:
                return raw.decode(encoding).rstrip("\x00")
            except UnicodeDecodeError:
                continue
        return ""
    finally:
        advapi32.CredFree(ctypes.cast(pointer, ctypes.c_void_p))


def read_sheet_token() -> str:
    for env_name in ("ORCA_SHEET_TOKEN", "APPS_SCRIPT_TOKEN"):
        if os.getenv(env_name):
            return os.environ[env_name]
    try:
        import keyring  # type: ignore
        value = keyring.get_password("orca_sheet_token", "token")
        if value:
            return value
    except (ImportError, RuntimeError):
        pass
    return _credential_manager_secret("orca_sheet_token")


class AppsScriptChannel:
    name = "sheet"

    def __init__(self, url: str, token: str | None = None, *, timeout: int = 20):
        if not url:
            raise ChannelError("Apps Script URL is empty")
        self.url = url
        self.token = token or read_sheet_token()
        self.timeout = timeout
        if not self.token:
            raise ChannelError("Sheet token is missing; use env or Credential Manager target 'orca_sheet_token'")

    def _post(self, action: str, **payload: Any) -> dict[str, Any]:
        body = json.dumps({"token": self.token, "action": action, **payload}).encode("utf-8")
        request = urllib.request.Request(
            self.url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise ChannelError(f"Sheet request failed: {type(exc).__name__}") from exc
        if not result.get("ok"):
            raise ChannelError(str(result.get("error") or "Sheet request rejected"))
        return result

    def list_tasks(self) -> list[dict[str, str]]:
        values = self._post("list", sheet="Tasks", range="A1:J500").get("values", [])
        if not values:
            return []
        header = [str(v) for v in values[0]]
        if header[: len(HEADER)] != HEADER:
            raise ChannelError(f"Tasks header mismatch: expected {HEADER}")
        tasks = []
        for raw in values[1:]:
            cells = [str(v or "") for v in raw] + [""] * len(HEADER)
            tasks.append(dict(zip(HEADER, cells[: len(HEADER)])))
        return tasks

    def claim(self, task_id: str, expected_status: str, running: str) -> bool:
        result = self._post("claim", sheet="Tasks", id=task_id, expect=[expected_status], running=running)
        return bool(result.get("claimed"))

    def mark_stale(self, task_id: str, expected_status: str, stale: str) -> bool:
        result = self._post("stale", sheet="Tasks", id=task_id, expect=[expected_status], status=stale)
        return bool(result.get("marked"))

    def finish(self, task_id: str, status: str, reply: str, result: str) -> None:
        self._post("finish", sheet="Tasks", id=task_id, status=status, reply=reply, result=result)

    def create_task(self, fields: dict[str, Any]) -> str:
        result = self._post("append", sheet="Tasks", values=[str(fields.get(k, "")) for k in HEADER])
        return str(result.get("id") or "")
