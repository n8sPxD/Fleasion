from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

from fleasion.proxy.splice import APPLICATION, SpliceConnection
from fleasion.proxy.tls_records import TrafficKeys

if TYPE_CHECKING:
    from fleasion.proxy.splice_keys import KeyProvider


class _FakeWireWriter:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    @staticmethod
    async def drain() -> None:
        return None

    @staticmethod
    def close() -> None:
        return None

    @staticmethod
    def is_closing() -> bool:
        return False

    @staticmethod
    async def wait_closed() -> None:
        return None


class _RetryingKeys:
    def __init__(self, wrong: dict[str, bytes], correct: dict[str, bytes]) -> None:
        self.wrong = wrong
        self.correct = correct
        self.use_correct = False

    async def get(self, _client_random: str, label: str) -> bytes:
        secrets = self.correct if self.use_correct else self.wrong
        return secrets.get(label, b'')

    async def reject_candidate(self, _client_random: str) -> bool:
        if self.use_correct:
            return False
        self.use_correct = True
        return True


class _MissingKeys:
    @staticmethod
    async def get(_client_random: str, _label: str) -> bytes:
        return b''

    @staticmethod
    async def reject_candidate(_client_random: str) -> bool:
        return False


class _ExhaustedKeys:
    def __init__(self, secrets: dict[str, bytes]) -> None:
        self.secrets = secrets

    async def get(self, _client_random: str, label: str) -> bytes:
        return self.secrets.get(label, b'')

    @staticmethod
    async def reject_candidate(_client_random: str) -> bool:
        return False


def _connection(keys: object) -> SpliceConnection:
    return SpliceConnection(
        asyncio.StreamReader(),
        cast('asyncio.StreamWriter', _FakeWireWriter()),
        asyncio.StreamReader(),
        cast('asyncio.StreamWriter', _FakeWireWriter()),
        keys=cast('KeyProvider', keys),
    )


def test_tls13_missing_secrets_relay_the_untouched_wire() -> None:
    cipher = 0x1301
    record = TrafficKeys(b'K' * 32, cipher).encrypt(b'payload', APPLICATION)

    async def run() -> None:
        connection = _connection(_MissingKeys())
        connection.client_random = 'ab' * 32
        connection.cipher = cipher
        connection.client_finished_relayed = True
        assert await connection._application_record(  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]
            connection.client, record
        )
        assert connection.transparent_passthrough
        assert connection.passthrough_reason == 'tls13_traffic_secret_unavailable'
        assert cast('_FakeWireWriter', connection.client.wire).written[-1] == record

    asyncio.run(run())


def test_tls13_record_auth_failure_relays_the_untouched_wire() -> None:
    cipher = 0x1301
    secret = b'K' * 32
    record = TrafficKeys(b'X' * 32, cipher).encrypt(b'payload', APPLICATION)
    keys = _ExhaustedKeys(
        {
            'CLIENT_TRAFFIC_SECRET_0': secret,
            'CLIENT_HANDSHAKE_TRAFFIC_SECRET': secret,
        }
    )

    async def run() -> None:
        connection = _connection(keys)
        connection.client_random = 'ab' * 32
        connection.cipher = cipher
        connection.client_finished_relayed = True
        assert await connection._application_record(  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]
            connection.client, record
        )
        assert connection.transparent_passthrough
        assert connection.passthrough_reason == 'tls13_record_auth_failed'
        assert cast('_FakeWireWriter', connection.client.wire).written[-1] == record

    asyncio.run(run())


def test_tls13_application_record_retries_the_next_key_candidate() -> None:
    cipher = 0x1301
    wrong_secret = b'W' * 32
    correct_secret = b'C' * 32
    wrong = {
        'CLIENT_TRAFFIC_SECRET_0': wrong_secret,
        'CLIENT_HANDSHAKE_TRAFFIC_SECRET': wrong_secret,
        'SERVER_TRAFFIC_SECRET_0': wrong_secret,
        'SERVER_HANDSHAKE_TRAFFIC_SECRET': wrong_secret,
    }
    correct = {
        'CLIENT_TRAFFIC_SECRET_0': correct_secret,
        'CLIENT_HANDSHAKE_TRAFFIC_SECRET': correct_secret,
        'SERVER_TRAFFIC_SECRET_0': correct_secret,
        'SERVER_HANDSHAKE_TRAFFIC_SECRET': correct_secret,
    }
    record = TrafficKeys(correct_secret, cipher).encrypt(b'payload', APPLICATION)
    client_wire = _FakeWireWriter()
    upstream_wire = _FakeWireWriter()

    async def run() -> None:
        connection = SpliceConnection(
            asyncio.StreamReader(),
            cast('asyncio.StreamWriter', client_wire),
            asyncio.StreamReader(),
            cast('asyncio.StreamWriter', upstream_wire),
            keys=cast('KeyProvider', _RetryingKeys(wrong, correct)),
        )
        connection.client_random = 'ab' * 32
        connection.cipher = cipher
        connection.client_finished_relayed = True
        assert await connection._application_record(  # ruff: ignore[private-member-access]  # pyright: ignore[reportPrivateUsage]
            connection.client, record
        )
        assert await connection.client.plain.readexactly(7) == b'payload'

    asyncio.run(run())
