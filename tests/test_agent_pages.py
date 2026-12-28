import asyncio

import httpx
import pytest

from src.agent import links
from src.agent.pages import MAX_BYTES, read_page

URL = "https://example.org/doc"


@pytest.fixture
async def website(monkeypatch):
    replies: list = []
    requests = []

    async def get(request):
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def resolve(host, *args, **kwargs):
        return [(None, None, None, None, ("93.184.216.34" if host == "example.org" else host, 443))]

    client = httpx.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(get), **kwargs)
    )
    return replies, requests


def test_parentheses_belonging_to_url_are_preserved():
    url = "https://example.org/wiki/Nix_(package_manager)"
    assert links(url) == [url]
    assert links(f"Откройте [статью]({url}).") == [url]
    assert links(f"({url}), затем {URL}.") == [url, URL]


async def test_public_article_with_sign_in_form(website):
    replies, _ = website
    replies.append(
        httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=(
                '<html><body><aside><form><input type="password"></form></aside>'
                "<article><p>Открытая статья с инструкцией по настройке сервера.</p></article></body></html>"
            ),
        )
    )
    assert "Открытая статья" in await read_page(URL, [URL])


async def test_exact_address_only(website):
    replies, requests = website
    allowed = links(f"Прочти {URL}.")
    assert allowed == [URL]
    with pytest.raises(ValueError, match="точную"):
        await read_page(URL + "?q=private", allowed)
    assert not requests

    replies.append(
        httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><body><article><p>Это текст тестовой статьи с сайта.</p></article></body></html>",
        )
    )
    assert "текст тестовой статьи" in await read_page(URL, allowed)
    assert requests[0].url.host == "93.184.216.34"
    assert requests[0].headers["host"] == "example.org"
    assert requests[0].extensions["sni_hostname"] == "example.org"


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/",
        "https://user:pw@example.org",
        "file:///etc/hosts",
        "http://10.0.0.1/",
    ],
)
async def test_nonpublic_target_never_contacted(website, target):
    replies, requests = website
    with pytest.raises(ValueError):
        await read_page(target, [target])
    assert not requests
    replies.append(httpx.Response(302, headers={"location": target}))
    with pytest.raises(ValueError):
        await read_page(URL, [URL])
    assert len(requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(401),
        httpx.ReadTimeout("timeout"),
        httpx.Response(200, headers={"content-type": "text/html"}, content=b"x" * (MAX_BYTES + 1)),
        httpx.Response(200, headers={"content-type": "text/html"}, content=b""),
    ],
)
async def test_inaccessible_page(website, failure):
    replies, requests = website
    replies.append(failure)
    with pytest.raises(ValueError, match="Пришлите текст"):
        await read_page(URL, [URL])
    assert len(requests) == 1


async def test_plain_charset_and_full_text(website):
    replies, _ = website
    body = "Я" * 30001 + "Конец"
    replies.append(
        httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=windows-1251"},
            content=body.encode("cp1251"),
        )
    )
    assert await read_page(URL, [URL]) == body
