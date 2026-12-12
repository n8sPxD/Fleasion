"""Asset rules must hold on every path Roblox uses to resolve an asset."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

from fleasion.cache.tools.solidmodel_converter import obj_to_mesh
from fleasion.proxy.addons import texture_stripper as texture_stripper_module
from fleasion.proxy.addons.texture_stripper import ReplacementRules, TextureStripper
from fleasion.proxy.asset_delivery import is_asset_prewarm_path
from fleasion.proxy.server import (
    FleasionProxy,
    _read_headers_raw,  # ruff: ignore[import-private-name]
)
from fleasion.proxy.upstream import UpstreamConnectResult

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

ASSET_DELIVERY_HOST = 'assetdelivery.roblox.com'
CDN_HOST = 'contentdelivery.roblox.com'
ROUTED_LOCATION = f'https://{CDN_HOST}/v1/bytes/sc1/routedasset'
ROUTED_REQUEST = (
    '/v1/bytes/sc1/routedasset'
    '?__token__=exp=1796571295~acl=/v1/bytes/sc1/routedasset*~hmac='
    '75dabb40e2782661a6d7220632118ee5c39a1b2f'
)
PROXIED_RESPONSE = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}'


class _Config:
    replacements_generation = 0

    def __init__(
        self,
        replacements: dict[int | str, int] | None = None,
        removals: set[int | str] | None = None,
        local: dict[int | str, str] | None = None,
    ) -> None:
        self.replacements: ReplacementRules = (
            dict(replacements or {}),
            set(removals or ()),
            {},
            dict(local or {}),
        )

    def get_all_replacements(self) -> ReplacementRules:
        return self.replacements


class _Writer:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:  # ruff: ignore[no-self-use]
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def setup_function() -> None:
    TextureStripper.reset_routes()


def _proxy(stripper: TextureStripper) -> FleasionProxy:
    proxy = FleasionProxy.__new__(FleasionProxy)
    proxy.texture_stripper = stripper
    proxy.cache_scraper = SimpleNamespace(enabled=False)
    proxy.custom_fflag_modifier = None
    session_defaults: dict[str, object] = {
        '_auto_replace_rules': [],
        '_module_interceptors': [],
        '_wire_preserving_passthrough': False,
        '_intercept_all_hosts': False,
        '_fallback_diagnostics_seen': set(),
        '_client_settings_dictionary_cache': {},
        '_executor': None,
        '_last_asset_traffic_time': 0.0,
    }
    for name, value in session_defaults.items():
        setattr(proxy, name, value)
    return proxy


def _serve(
    stripper: TextureStripper,
    request: bytes,
    *,
    host: str = ASSET_DELIVERY_HOST,
    response: bytes = PROXIED_RESPONSE,
) -> tuple[bytes, bytes]:
    """Run one HTTP/1.1 exchange, returning (client, upstream) bytes."""
    proxy = _proxy(stripper)
    upstream_writer = _Writer()

    async def run() -> tuple[bytes, bytes]:
        client_reader = asyncio.StreamReader()
        client_reader.feed_data(request)
        client_reader.feed_eof()
        upstream_reader = asyncio.StreamReader()
        upstream_reader.feed_data(response)
        upstream_reader.feed_eof()
        client_writer = _Writer()
        proxy._batch_routes_event = asyncio.Event()  # ruff: ignore[private-member-access]

        async def _connect_upstream(_host: str) -> UpstreamConnectResult:  # ruff: ignore[unused-async]
            return UpstreamConnectResult(
                reader=upstream_reader,
                writer=upstream_writer,
                method='direct_ip',
                endpoint='192.0.2.1',
            )

        proxy._connect_upstream = _connect_upstream  # ruff: ignore[private-member-access]
        first = await _read_headers_raw(client_reader)
        assert first is not None
        await proxy._http_session(  # ruff: ignore[private-member-access]
            first, client_reader, client_writer, host
        )
        return bytes(client_writer.buffer), bytes(upstream_writer.buffer)

    return asyncio.run(run())


def _post(path: str, body: bytes) -> bytes:
    return (
        f'POST {path} HTTP/1.1\r\nHost: {ASSET_DELIVERY_HOST}\r\n'
        'Content-Type: application/json\r\n'
        f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'
    ).encode() + body


def _get(path: str) -> bytes:
    return (
        f'GET {path} HTTP/1.1\r\nHost: {ASSET_DELIVERY_HOST}\r\nConnection: close\r\n\r\n'
    ).encode()


def _is_proxied_response(response: bytes) -> bool:
    return response.startswith(b'HTTP/1.1 200') and response.endswith(b'\r\n\r\n{}')


def _audio_request() -> bytes:
    item = {'requestId': 'r1', 'assetId': 1234, 'assetType': 'Audio', 'assetTypeId': 3}
    return json.dumps([item]).encode()


def _commit_response(stripper: TextureStripper, request: bytes, batch_id: str) -> None:
    stripper.process_batch_response(
        request,
        json.dumps([{'requestId': 'r1', 'location': ROUTED_LOCATION}]).encode(),
        {},
        batch_id,
    )


def test_local_model_survives_head_and_repeated_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(obj_to_mesh, 'CONVERTED_MESHES_DIR', tmp_path / 'converted')
    model = tmp_path / 'replacement.obj'
    model.write_bytes(b'v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n')
    config = _Config(local={1234: str(model)})
    stripper = TextureStripper(config)
    request = b'[{"assetId":1234,"requestId":"r1"}]'
    stripper.process_batch_request(request, {}, config.replacements, 'model')
    _commit_response(stripper, request, 'model')

    downloads: list[bytes] = []
    for method, version in [('HEAD', 1), ('GET', 1), ('GET', 2)]:
        path = f'/v1/bytes/sc1/routedasset?version={version}'
        assert stripper.has_cdn_route(CDN_HOST, path)
        headers = f'{method} {path} HTTP/1.1\r\nHost: {CDN_HOST}\r\nConnection: close\r\n\r\n'
        client, upstream = _serve(stripper, headers.encode(), host=CDN_HOST)
        assert upstream == b''
        assert client.startswith(b'HTTP/1.1 200 OK')
        downloads.append(client.partition(b'\r\n\r\n')[2])
    assert downloads[0] == b''
    assert downloads[1].startswith(b'version 2.00\n')
    assert downloads[2] == downloads[1]

    config.replacements_generation += 1
    assert not stripper.has_cdn_route(CDN_HOST, ROUTED_REQUEST)
    assert stripper.check_cdn_request(CDN_HOST, ROUTED_REQUEST) is None


def test_post_does_not_serve_local_model_or_forward_synthetic_path(tmp_path: Path) -> None:
    model = tmp_path / 'replacement.mesh'
    model.write_bytes(b'local mesh')
    config = _Config(local={1234: str(model)})
    stripper = TextureStripper(config)
    request = b'[{"assetId":1234,"requestId":"r1"}]'
    stripper.process_batch_request(request, {}, config.replacements, 'model')
    _commit_response(stripper, request, 'model')
    headers = f'HTTP/1.1\r\nHost: {CDN_HOST}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
    plain = f'POST /v1/bytes/sc1/routedasset {headers}'.encode()
    client, upstream = _serve(stripper, plain, host=CDN_HOST)
    assert _is_proxied_response(client)
    assert upstream.startswith(b'POST /v1/bytes/sc1/routedasset ')
    assert stripper.has_cdn_route(CDN_HOST, ROUTED_REQUEST)
    managed = f'POST /__fleasion__/asset/example {headers}'.encode()
    client, upstream = _serve(stripper, managed, host=CDN_HOST)
    assert client.startswith(b'HTTP/1.1 405')
    assert upstream == b''


def test_v3_reload_keeps_id_swap_removal_and_local_model(tmp_path: Path) -> None:
    model = tmp_path / 'replacement.obj'
    model.write_bytes(b'v 0 0 0\n')
    config = _Config(replacements={1234: 5678}, removals={3456}, local={7890: str(model)})
    stripper = TextureStripper(config)
    request = _post(
        '/v3/assets/batch',
        b'{"assets":[{"requestId":0,"asset":{"assetId":7890}},'
        b'{"requestId":1,"asset":{"assetId":3456}},{"requestId":2,"asset":{"assetId":1234}}]}',
    )
    body = (
        b'{"assets":[{"requestId":0,"locations":[{"location":"https://fts.rbxcdn.com/v2/sc5/model"}]},'
        b'{"requestId":2,"location":"https://fts.rbxcdn.com/v2/sc5/swapped"}]}'
    )
    response = (
        f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode()
        + body
    )
    for _ in range(2):
        client, upstream = _serve(stripper, request, response=response)
        assert client.endswith(body)
        assert json.loads(upstream.partition(b'\r\n\r\n')[2])['assets'] == [
            {'requestId': 0, 'asset': {'assetId': 7890}},
            {'requestId': 2, 'asset': {'assetId': 5678}},
        ]
        for _download in range(2):
            route = stripper.check_cdn_request('fts.rbxcdn.com', '/v2/sc5/model')
            assert route == ('local', str(model))
        assert not stripper.has_cdn_route('fts.rbxcdn.com', '/v2/sc5/swapped')
        assert not stripper.has_pending()


def test_new_batch_reusing_model_url_discards_old_local_route(tmp_path: Path) -> None:
    model = tmp_path / 'replacement.obj'
    model.touch()
    config = _Config(local={1234: str(model)})
    stripper = TextureStripper(config)
    for asset_id, expected in [(1234, ('local', str(model))), (5678, None)]:
        request = json.dumps([{'assetId': asset_id, 'requestId': 'r1'}]).encode()
        stripper.process_batch_request(request, {}, config.replacements, str(asset_id))
        _commit_response(stripper, request, str(asset_id))
        assert stripper.check_cdn_request(CDN_HOST, ROUTED_REQUEST) == expected


def test_local_routes_evict_least_recently_used_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 2
    monkeypatch.setattr(texture_stripper_module, '_LOCAL_CDN_ROUTE_LIMIT', limit)
    model = tmp_path / 'replacement.mesh'
    model.touch()
    config = _Config(local={1234: str(model)})
    stripper = TextureStripper(config)
    request = b'[{"assetId":1234,"requestId":"r1"}]'
    for name in ('first', 'second', 'third'):
        stripper.process_batch_request(request, {}, config.replacements, name)
        location = f'https://{CDN_HOST}/{name}'
        response = json.dumps([{'requestId': 'r1', 'location': location}]).encode()
        stripper.process_batch_response(request, response, {}, name)
        assert stripper.check_cdn_request(CDN_HOST, '/first') == ('local', str(model))
    assert not stripper.has_cdn_route(CDN_HOST, '/second')
    assert stripper.has_cdn_route(CDN_HOST, '/third')
    assert stripper.reset_routes('cache clear')['local'] == limit
    assert not stripper.has_cdn_route(CDN_HOST, '/first')
    assert stripper.check_cdn_request(CDN_HOST, '/third') is None


def test_removed_audio_loads_bundled_silence_instead_of_failing() -> None:
    config = _Config(removals={1234, 5678})
    stripper = TextureStripper(config)
    request = json.dumps(
        [
            {'requestId': 'r1', 'assetId': 1234, 'assetType': 'Audio', 'assetTypeId': 3},
            {'requestId': 'r2', 'assetId': 5678, 'assetType': 'Texture', 'assetTypeId': 1},
        ]
    ).encode()

    modified, _ = stripper.process_batch_request(
        request, {}, config.get_all_replacements(), 'batch-silence'
    )

    assert [item['requestId'] for item in json.loads(modified)] == ['r1']
    assert stripper.has_pending()
    _commit_response(stripper, modified, 'batch-silence')
    match = stripper.check_cdn_request(CDN_HOST, ROUTED_REQUEST)
    assert match is not None
    assert match[0] == 'local'
    assert match[1].replace('\\', '/').endswith('/modifications/bundled/empty.ogg')
    # The synthesized route must never leak into the config-owned mapping
    assert config.get_all_replacements()[3] == {}


def test_removed_audio_type_name_without_type_id_is_silenced() -> None:
    config = _Config(removals={1234})
    stripper = TextureStripper(config)
    request = json.dumps([{'requestId': 'r1', 'assetId': '1234', 'assetType': 'audio'}]).encode()

    modified, _ = stripper.process_batch_request(
        request, {}, config.get_all_replacements(), 'batch-type'
    )

    assert json.loads(modified) == [{'requestId': 'r1', 'assetId': '1234', 'assetType': 'audio'}]
    with TextureStripper._lock:  # ruff: ignore[private-member-access]
        assert TextureStripper._pending == {  # ruff: ignore[private-member-access]
            'batch-type_r1': ('local', TextureStripper._get_silence_path())  # ruff: ignore[private-member-access]
        }


def test_removed_audio_without_request_id_is_still_dropped() -> None:
    config = _Config(removals={1234})
    stripper = TextureStripper(config)
    request = json.dumps([{'assetId': 1234, 'assetType': 'Audio', 'assetTypeId': 3}]).encode()

    modified, _ = stripper.process_batch_request(
        request, {}, config.get_all_replacements(), 'batch-noid'
    )

    assert modified == b'[]'
    assert not stripper.has_pending()


def test_removed_audio_with_zero_request_id_still_gets_silence() -> None:
    config = _Config(removals={1234})
    stripper = TextureStripper(config)
    request = b'[{"requestId":0,"assetId":1234,"assetType":"Audio"}]'
    modified, _ = stripper.process_batch_request(request, {}, config.replacements, 'zero')
    assert json.loads(modified) == json.loads(request)
    assert stripper.has_pending()
    response = json.dumps([{'requestId': 0, 'location': ROUTED_LOCATION}]).encode()
    stripper.process_batch_response(modified, response, {}, 'zero')
    match = stripper.check_cdn_request(CDN_HOST, ROUTED_REQUEST)
    assert match is not None
    assert match[1].endswith('empty.ogg')
    assert not stripper.has_pending()


def test_removed_audio_engine_type_name_is_silenced() -> None:
    config = _Config(removals={1234})
    stripper = TextureStripper(config)
    request = json.dumps([{'requestId': 'r1', 'assetId': 1234, 'assetType': 'Sound'}]).encode()

    modified, _ = stripper.process_batch_request(
        request, {}, config.get_all_replacements(), 'batch-sound'
    )

    assert json.loads(modified) == [{'requestId': 'r1', 'assetId': 1234, 'assetType': 'Sound'}]
    assert stripper.has_pending()


def test_unsilenced_removal_logs_each_request_shape_once(monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[tuple[str, str]] = []

    def _log(category: str, message: str) -> None:
        logged.append((category, message))

    monkeypatch.setattr(
        texture_stripper_module,
        'log_buffer',
        SimpleNamespace(log=_log),
    )
    monkeypatch.setattr(TextureStripper, '_unsilenced_types_logged', set[str]())
    config = _Config(removals={1234, 5678})
    stripper = TextureStripper(config)
    request = json.dumps(
        [
            {'requestId': 'r1', 'assetId': 1234, 'assetType': 'Hat'},
            {'requestId': 'r2', 'assetId': 5678, 'assetType': 'Hat'},
        ]
    ).encode()

    for _ in range(2):
        modified, _ = stripper.process_batch_request(
            request, {}, config.get_all_replacements(), 'batch-hat'
        )
        assert modified == b'[]'

    diagnostics = [message for _, message in logged if 'without silence' in message]
    assert len(diagnostics) == 1
    assert all(category == 'Remover' for category, _ in logged)
    assert "assetType='Hat'" in diagnostics[0]
    assert 'assetId=1234' in diagnostics[0]
    assert any('sample IDs=1234,5678' in message for _, message in logged)


def test_explicit_replacement_wins_over_removal_for_audio(tmp_path: Path) -> None:
    user_file = tmp_path / 'user.ogg'
    user_file.write_bytes(b'OggS')
    config = _Config(removals={1234}, local={1234: str(user_file)})
    stripper = TextureStripper(config)

    modified, _ = stripper.process_batch_request(
        _audio_request(), {}, config.get_all_replacements(), 'batch-user'
    )
    _commit_response(stripper, modified, 'batch-user')

    assert stripper.check_cdn_request(CDN_HOST, ROUTED_REQUEST) == ('local', str(user_file))


def test_is_direct_asset_removed_matches_only_removal_rules() -> None:
    removed: ReplacementRules = ({}, {1234}, {}, {})
    replaced: ReplacementRules = ({}, {1234}, {}, {1234: 'a.ogg'})
    swapped: ReplacementRules = ({1234: 999}, {1234}, {}, {})
    assert TextureStripper.is_direct_asset_removed('/v1/asset/?id=1234', removed)
    assert TextureStripper.is_direct_asset_removed('/v1/assetId/1234', removed)
    assert TextureStripper.is_direct_asset_removed('/v2/asset?id=1234&version=1', removed)
    assert not TextureStripper.is_direct_asset_removed('/v1/asset/?id=5678', removed)
    assert not TextureStripper.is_direct_asset_removed('/v1/asset/?id=1234&id=5678', removed)
    # A replacement of any kind wins over removal, exactly like batch requests
    assert not TextureStripper.is_direct_asset_removed('/v1/asset/?id=1234', replaced)
    assert not TextureStripper.is_direct_asset_removed('/v1/asset/?id=1234', swapped)


def test_rewrite_direct_asset_id_still_swaps_unbatched_requests() -> None:
    swapped: ReplacementRules = ({100: 200}, set(), {}, {})
    assert TextureStripper.rewrite_direct_asset_id('/v1/asset/?id=100', swapped) == (
        '/v1/asset/?id=200'
    )
    assert TextureStripper.rewrite_direct_asset_id('/v1/assetId/100', swapped) == (
        '/v1/assetId/200'
    )
    assert TextureStripper.rewrite_direct_asset_id(
        '/v1/asset/?id=100', ({100: 200}, {100}, {}, {})
    ) == ('/v1/asset/?id=100')


def test_unbatched_removed_asset_is_answered_locally() -> None:
    client, upstream = _serve(TextureStripper(_Config(removals={1234})), _get('/v1/asset/?id=1234'))

    assert client.startswith(b'HTTP/1.1 404')
    assert upstream == b''


def test_unbatched_unrelated_asset_is_still_forwarded() -> None:
    client, upstream = _serve(TextureStripper(_Config(removals={1234})), _get('/v1/asset/?id=5678'))

    assert _is_proxied_response(client)
    assert upstream.startswith(b'GET /v1/asset/?id=5678')


def test_asset_prewarm_is_blocked_while_rules_are_active() -> None:
    body = b'{"assets":[{"requestId":"r1","asset":{"assetId":1234}}]}'
    client, upstream = _serve(
        TextureStripper(_Config(removals={1234})), _post('/v3/assets/prewarm', body)
    )

    assert client.startswith(b'HTTP/1.1 404')
    assert upstream == b''


def test_asset_prewarm_passes_through_without_rules() -> None:
    body = b'{"assets":[]}'
    client, upstream = _serve(TextureStripper(_Config()), _post('/v3/assets/prewarm', body))

    assert _is_proxied_response(client)
    assert upstream.startswith(b'POST /v3/assets/prewarm HTTP/1.1\r\n')
    assert upstream.endswith(body)


def test_prewarm_path_detection_ignores_query_and_trailing_slash() -> None:
    assert is_asset_prewarm_path('/v3/assets/prewarm?x=1')
    assert is_asset_prewarm_path('/v3/assets/prewarm/')
    assert not is_asset_prewarm_path('/v3/assets/prewarm/other')
    assert not is_asset_prewarm_path('/v3/assets/batch')
