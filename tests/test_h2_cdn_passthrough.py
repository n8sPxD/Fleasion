from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from fleasion.proxy import server as proxy_server
from fleasion.proxy.addons.texture_stripper import (
    _PENDING_ROUTE_TTL_SECONDS,
    TextureStripper,
)
from fleasion.proxy.h2_transport import H2FeatureBridge, _Request
from fleasion.proxy.server import FleasionProxy, _read_headers_raw
from fleasion.proxy.upstream import UpstreamConnectResult

if TYPE_CHECKING:
    from pathlib import Path

CDN_HOST = 'contentdelivery.roblox.com'
UNROUTED_PATH = '/v1/bytes/sc0/0123456789abcdef0123456789abcdef'
ROUTED_LOCATION = f'https://{CDN_HOST}/v1/bytes/sc1/routedasset'


class _Config:
    replacements_generation = 0

    def __init__(self, local=None):
        self.replacements = ({}, set(), {}, dict(local or {}))

    def get_all_replacements(self):
        return self.replacements


class _Writer:
    def __init__(self):
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def _fleasion_proxy(stripper: TextureStripper) -> FleasionProxy:
    proxy = FleasionProxy.__new__(FleasionProxy)
    proxy.texture_stripper = stripper
    proxy._intercept_all_hosts = False
    proxy._auto_replace_rules = []
    proxy._wire_preserving_passthrough = False
    proxy._last_asset_traffic_time = 0.0
    proxy.cache_scraper = SimpleNamespace(enabled=False)
    return proxy


def setup_function():
    TextureStripper.reset_routes()


def _get(path: str) -> _Request:
    return _Request(
        [
            (b':method', b'GET'),
            (b':scheme', b'https'),
            (b':authority', CDN_HOST.encode()),
            (b':path', path.encode()),
        ]
    )


def _batch(asset_ids: dict[str, int]) -> bytes:
    return json.dumps(
        [
            {'assetId': asset_id, 'requestId': request_id}
            for request_id, asset_id in asset_ids.items()
        ]
    ).encode()


def _response(locations: dict[str, str]) -> bytes:
    return json.dumps(
        [
            {'requestId': request_id, 'location': location}
            for request_id, location in locations.items()
        ]
    ).encode()


def test_has_cdn_route_reports_local_route_without_consuming_it(tmp_path: Path) -> None:
    replacement = tmp_path / 'silence.ogg'
    replacement.write_bytes(b'OggS')
    config = _Config({1234: str(replacement)})
    stripper = TextureStripper(config)
    request = _batch({'r1': 1234})
    stripper.process_batch_request(request, {}, config.get_all_replacements(), 'batch-1')
    stripper.process_batch_response(request, _response({'r1': ROUTED_LOCATION}), {}, 'batch-1')
    routed_path = '/v1/bytes/sc1/routedasset?__token__=exp=1~acl=*~hmac=abc'

    assert stripper.has_cdn_route(CDN_HOST, routed_path)
    assert stripper.has_cdn_route(CDN_HOST, routed_path)
    assert not stripper.has_cdn_route(CDN_HOST, UNROUTED_PATH)
    assert not stripper.has_cdn_route('fts.rbxcdn.com', routed_path)

    match = stripper.check_cdn_request(CDN_HOST, routed_path)
    assert match is not None and match[0] == 'local'
    assert stripper.has_cdn_route(CDN_HOST, routed_path)
    assert stripper.check_cdn_request(CDN_HOST, routed_path) == match


def test_has_cdn_route_flags_synthetic_and_rig_detected_requests():
    stripper = TextureStripper(_Config())

    assert stripper.has_cdn_route(CDN_HOST, '/__fleasion__/asset/anything')
    with stripper._anim_lock:
        stripper._anim_rig_local[f'https://{CDN_HOST}/v1/bytes/sc2/anim'] = ('a.rbxm', 'R6')
    assert stripper.has_cdn_route(CDN_HOST, '/v1/bytes/sc2/anim')
    assert not stripper.has_cdn_route(CDN_HOST, UNROUTED_PATH)


def test_has_pending_discards_routes_whose_batch_response_never_arrived(tmp_path):
    replacement = tmp_path / 'silence.ogg'
    replacement.write_bytes(b'OggS')
    config = _Config({1234: str(replacement), 5678: str(replacement)})
    stripper = TextureStripper(config)
    stripper.process_batch_request(
        _batch({'old': 1234, 'fresh': 5678}), {}, config.get_all_replacements(), 'batch-stale'
    )
    assert stripper.has_pending()

    with TextureStripper._lock:
        TextureStripper._pending_queued_at['batch-stale_old'] = time.monotonic() - (
            _PENDING_ROUTE_TTL_SECONDS + 1
        )

    assert stripper.has_pending()
    with TextureStripper._lock:
        assert set(TextureStripper._pending) == {'batch-stale_fresh'}

    with TextureStripper._lock:
        TextureStripper._pending_queued_at['batch-stale_fresh'] = time.monotonic() - (
            _PENDING_ROUTE_TTL_SECONDS + 1
        )

    assert not stripper.has_pending()
    assert TextureStripper._pending_queued_at == {}
    assert TextureStripper._anim_local_pending == {}


def test_untouched_cdn_request_streams_directly_once_routes_resolve(tmp_path: Path) -> None:
    replacement = tmp_path / 'silence.ogg'
    replacement.write_bytes(b'OggS')
    config = _Config({1234: str(replacement)})
    stripper = TextureStripper(config)
    request = _batch({'r1': 1234})
    stripper.process_batch_request(request, {}, config.get_all_replacements(), 'batch-1')

    async def run():
        proxy = _fleasion_proxy(stripper)
        proxy._batch_routes_event = asyncio.Event()
        bridge = H2FeatureBridge.__new__(H2FeatureBridge)
        bridge.host = CDN_HOST
        bridge.proxy = proxy

        pending_check = asyncio.create_task(bridge._can_stream_untouched_cdn(_get(UNROUTED_PATH)))
        await asyncio.sleep(0)
        assert not pending_check.done()

        started = time.monotonic()
        stripper.process_batch_response(request, _response({'r1': ROUTED_LOCATION}), {}, 'batch-1')
        proxy._signal_batch_route_change()  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]
        assert await pending_check
        assert time.monotonic() - started < 0.5

        routed_path = '/v1/bytes/sc1/routedasset'
        for _ in range(2):
            assert not await bridge._can_stream_untouched_cdn(_get(routed_path))
            assert stripper.check_cdn_request(CDN_HOST, routed_path) == ('local', str(replacement))
        assert await bridge._can_stream_untouched_cdn(_get(UNROUTED_PATH))
        assert await bridge._can_stream_untouched_cdn(_get(UNROUTED_PATH))

        proxy._intercept_all_hosts = True
        assert not await bridge._can_stream_untouched_cdn(_get(UNROUTED_PATH))

    asyncio.run(run())


def test_read_headers_raw_honours_explicit_timeout():
    async def run():
        silent = asyncio.StreamReader()
        started = time.monotonic()
        assert await _read_headers_raw(silent, line_timeout=0.05) is None
        assert time.monotonic() - started < 1.0

        closed = asyncio.StreamReader()
        closed.feed_eof()
        assert await _read_headers_raw(closed, line_timeout=None) is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ('method', 'attribute'),
    [
        ('authenticated_h2', '_H2_BUFFERED_RESPONSE_TIMEOUT'),
        ('tls_splice', '_HEADER_IDLE_TIMEOUT'),
    ],
)
def test_http_session_scales_upstream_wait_to_buffered_h2_responses(monkeypatch, method, attribute):
    seen = []
    parse_headers = proxy_server._read_headers_raw

    async def record_timeout(reader, line_timeout=None):
        seen.append(line_timeout)
        return None

    monkeypatch.setattr(proxy_server, '_read_headers_raw', record_timeout)
    proxy = _fleasion_proxy(TextureStripper(_Config()))

    async def run():
        client_reader = asyncio.StreamReader()
        client_reader.feed_data(
            f'GET {UNROUTED_PATH} HTTP/1.1\r\nHost: {CDN_HOST}\r\n\r\n'.encode()
        )
        client_reader.feed_eof()
        upstream = UpstreamConnectResult(
            reader=asyncio.StreamReader(),
            writer=_Writer(),
            method=method,
            endpoint=CDN_HOST,
        )
        first = await parse_headers(client_reader)
        await proxy._http_session(first, client_reader, _Writer(), CDN_HOST, upstream=upstream)  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]

    asyncio.run(run())

    assert seen == [getattr(proxy_server, attribute)]
