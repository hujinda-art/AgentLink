"""Read the local DeepSeek Desktop catalog and, on Windows, writer readiness."""

import ctypes
import hashlib
import json
import os
from ctypes import wintypes
from itertools import islice
from pathlib import Path
from threading import Lock

from tree_node_dsh.conversation import conversation_metadata, find_conversation_log


def writer_status(log):
    if log is None or os.name != "nt":
        return "unknown"
    # DeepSeek Harness Desktop 0.2.2-rc.5 names its Windows semaphore this way.
    digest = hashlib.sha256(str(log.parent / "session.lock").lower().encode("utf-8")).hexdigest()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenSemaphoreW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.OpenSemaphoreW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenSemaphoreW(1, False, "Local\\dsh-session-lock-" + digest)
    if not handle:
        return "ready" if ctypes.get_last_error() == 2 else "unknown"
    try:
        query = ctypes.WinDLL("ntdll").NtQuerySemaphore
        query.argtypes = (wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p)
        query.restype = wintypes.LONG
        counts = (wintypes.LONG * 2)()
        if query(handle, 0, ctypes.byref(counts), ctypes.sizeof(counts), None) != 0 or counts[1] != 1:
            return "unknown"
        return "busy" if counts[0] == 0 else "ready"
    except (AttributeError, OSError):
        return "unknown"
    finally:
        kernel.CloseHandle(handle)


class DshDesktopCatalog:
    def __init__(self, home=None):
        self.home = Path(home or os.getenv("DSH_HOME") or (Path.home() / ".dsh")).resolve()
        self._titles = {}
        self._lock = Lock()

    def list(self, native_ids=None, *, check_writer=True):
        return list(self._cards(native_ids, check_writer))

    def history(self, search, offset, page_size):
        term = search.casefold()
        results = (card for card in self._cards(None, False) if not term or any(
            term in str(card.get(field) or "").casefold()
            for field in ("title", "preview", "workspace", "native_session_id")
        ))
        stop = offset + page_size
        cards = list(islice(results, offset, stop + 1))
        return {"sessions": cards[:page_size], "next_cursor": str(stop) if len(cards) > page_size else None}

    def _cards(self, native_ids, check_writer):
        try:
            with (self.home / "storages" / "workspace.json").open(encoding="utf-8-sig") as file:
                index = json.load(file)
            workspaces = index["tables"]["workspaces"].values()
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            return
        archived = set(index.get("global", {}).get("archivedSessionIds") or ())
        seen = set()
        for workspace in workspaces:
            if not isinstance(workspace, dict):
                continue
            cwd = workspace.get("path")
            if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                continue
            for native in workspace.get("sessionIds") or ():
                if (not isinstance(native, str) or native in archived or native in seen
                        or (native_ids is not None and native not in native_ids)):
                    continue
                seen.add(native)
                log = find_conversation_log(native, home=self.home)
                yield {
                    "native_session_id": native, "workspace": cwd,
                    "writer": writer_status(log) if check_writer else "unknown",
                    "available": log is not None,
                    **self._metadata(native, log),
                }

    def _metadata(self, native, log):
        if log is None:
            return {}
        try:
            modified = log.stat().st_mtime_ns
        except OSError:
            return {}
        with self._lock:
            cached = self._titles.get(native)
            if cached and cached[0] == modified:
                return cached[1]
        metadata = conversation_metadata(native, home=self.home)
        with self._lock:
            self._titles[native] = (modified, metadata)
        return metadata
