"""Mutual-TLS client for talking to satellite agents."""

from __future__ import annotations

import asyncio
import io
import logging
import socket
import ssl
import tarfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp.abc import AbstractResolver

from .store import Satellite

_LOGGER = logging.getLogger(__name__)


class AgentError(Exception):
    pass


def build_agent_bundle(src: Path) -> bytes:
    """Tar.gz of the agent package that gets installed on (or pushed to) satellites."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(src.rglob("*")):
            if "__pycache__" in path.parts or path.suffix == ".pyc" or path.name == "install.sh":
                continue
            info = tar.gettarinfo(str(path), arcname=str(path.relative_to(src)).replace("\\", "/"))
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = 0
            if path.is_file():
                with path.open("rb") as fh:
                    tar.addfile(info, fh)
            else:
                tar.addfile(info)
    return buf.getvalue()


class _SatelliteResolver(AbstractResolver):
    """Resolves a satellite id to the device's address."""

    def __init__(self) -> None:
        self.hosts: dict[str, str] = {}
        self._dns = aiohttp.ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list:
        found = await self._dns.resolve(self.hosts.get(host, host), port, socket.AF_UNSPEC)
        # Older aiohttp verifies the certificate against this name, so it must stay the id.
        return [{**entry, "hostname": host} for entry in found]

    async def close(self) -> None:
        await self._dns.close()


class AgentClient:
    def __init__(self, ssl_ctx: ssl.SSLContext) -> None:
        self._ssl = ssl_ctx
        self._session: aiohttp.ClientSession | None = None
        self._resolver: _SatelliteResolver | None = None

    async def start(self) -> None:
        self._resolver = _SatelliteResolver()
        self._session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(
            ssl=self._ssl, limit=50, resolver=self._resolver, use_dns_cache=False))

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    def base_url(self, sat: Satellite) -> str:
        """Names the satellite id, which TLS verifies; the resolver supplies the address.

        The aiohttp that Alpine ships has no server_hostname in ws_connect(), and in request()
        it reuses pooled connections without comparing it, so a wrong id could go unnoticed.
        """
        assert self._resolver is not None
        self._resolver.hosts[sat.id] = sat.host
        return f"https://{sat.id}:{sat.port}"

    @staticmethod
    def error_text(sat: Satellite, err: Exception) -> str:
        return str(err).replace(f"host {sat.id}:", f"host {sat.host}:") or err.__class__.__name__

    async def request(
        self,
        sat: Satellite,
        method: str,
        path: str,
        *,
        json: Any = None,
        data: bytes | None = None,
        params: dict | None = None,
        timeout: float = 15,
    ) -> Any:
        assert self._session is not None
        url = self.base_url(sat) + path
        try:
            async with self._session.request(
                method,
                url,
                json=json,
                data=data,
                params=params,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                ctype = resp.headers.get("Content-Type", "")
                body = await (resp.json() if "json" in ctype else resp.text())
                if resp.status >= 400:
                    msg = body.get("error") if isinstance(body, dict) else body
                    raise AgentError(f"{resp.status}: {msg}")
                return body
        except aiohttp.ClientConnectorCertificateError as err:
            raise AgentError(f"certificate rejected: {err.certificate_error}") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AgentError(self.error_text(sat, err)) from err

    @asynccontextmanager
    async def raw(self, sat: Satellite, method: str, path: str, *, params: dict | None = None, data=None):
        """Streaming request (file transfers): yields the raw aiohttp response."""
        assert self._session is not None
        try:
            async with self._session.request(
                method, self.base_url(sat) + path, params=params, data=data,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=600),
            ) as resp:
                yield resp
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AgentError(self.error_text(sat, err)) from err

    async def ws_connect(self, sat: Satellite, path: str, timeout: float = 15) -> aiohttp.ClientWebSocketResponse:
        """Open a WebSocket to the agent; fail fast instead of hanging on an unreachable host."""
        assert self._session is not None
        return await asyncio.wait_for(
            self._session.ws_connect(self.base_url(sat) + path, heartbeat=30),
            timeout,
        )
