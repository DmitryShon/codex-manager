from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from codex_mgr.proxy import ParsedProxy


@dataclass(frozen=True)
class BrowserSession:
    profile_id: str
    cdp_url: str
    debug_port: int | None = None
    headless: bool = False


class BrowserDriver(Protocol):
    def healthcheck(self) -> bool: ...

    def create_profile(self, name: str, proxy: ParsedProxy, group: str = "codex") -> str: ...

    def open_profile(self, profile_id: str, *, headless: bool = False) -> BrowserSession: ...

    def get_active_session(self, profile_id: str) -> BrowserSession | None: ...

    def close_profile(self, profile_id: str) -> None: ...

    def update_profile_proxy(self, profile_id: str, proxy: ParsedProxy) -> None: ...
