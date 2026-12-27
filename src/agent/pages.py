"""Чтение открытых страниц без учётных данных и доступа к внутренней сети."""

import asyncio
import re
import socket
from ipaddress import ip_address

import httpx
import trafilatura

MAX_BYTES = 2_000_000


async def public_address(url: httpx.URL) -> str:
    if url.scheme not in ("http", "https") or url.userinfo or not url.host or "%" in url.host:
        raise ValueError
    addresses = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host.decode(), url.port, type=socket.SOCK_STREAM
    )
    for address in addresses:
        ip = ip_address(str(address[4][0]))
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError
    return str(addresses[0][4][0])


async def download(client: httpx.AsyncClient, url: httpx.URL) -> bytes | str:
    for _ in range(5):
        # Подключаемся к проверенному IP, исключая повторное разрешение имени при соединении.
        # Для виртуального хоста и проверки TLS нужен исходный домен.
        target = url.copy_with(host=await public_address(url))
        client.cookies.clear()
        async with client.stream(
            "GET",
            target,
            headers={"Host": url.netloc.decode(), "Accept-Encoding": "identity"},
            extensions={"sni_hostname": url.raw_host.decode()},
        ) as response:
            if response.has_redirect_location:
                url = url.join(response.headers["location"])
                continue
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            mime = response.headers.get("content-type", "").split(";")[0].lower()
            if mime not in (
                "text/html",
                "text/plain",
                "application/xhtml+xml",
            ):
                raise ValueError

            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ValueError
                data.extend(chunk)
            if mime == "text/plain":
                return data.decode(response.encoding or "utf-8")
            if re.search(rb"""type\s*=\s*['"]?password""", data, re.IGNORECASE):
                raise ValueError
            return bytes(data)
    raise ValueError


async def read_page(url: str, allowed: list[str]) -> str:
    if url not in allowed:
        raise ValueError("Можно открыть только точную ссылку автора или поиска.")
    try:
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(
                trust_env=False, limits=httpx.Limits(max_keepalive_connections=0)
            ) as client,
        ):
            data = await download(client, httpx.URL(url))
            text = (
                data
                if isinstance(data, str)
                else await asyncio.to_thread(trafilatura.extract, data, include_comments=False)
            )
            if not text or not text.strip():
                raise ValueError
            return text
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError):
        raise ValueError(f"Не удалось прочитать {url}. Пришлите текст страницы.") from None
