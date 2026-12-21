"""D44: the international broker is reached on OpenSSL 4, and its name is checked.

A chain of the real broker's shape (a private root without ``keyUsage``, a
broker certificate named only by its common name ``*.anycubic.com``) is
served by a local TLS broker and reached through the library's own MQTT
client: :class:`CloudMqttClient` with its default paho-mqtt factory. Host
names are resolved to the local broker in the test; nothing reaches the
network.

On a Python built on OpenSSL 4, ``test_d44_the_international_broker_connects``
fails without D44's change ("Hostname mismatch"): OpenSSL 4 no longer falls
back to the common name.

This module uses the public API only, so it also runs against the library
as it was before D44.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import logging
import ssl
from typing import TYPE_CHECKING

import pytest

from anycubic_cloud_client import (
    Account,
    AuthMode,
    CloudMqttClient,
    MqttConnectionError,
    Region,
)
from anycubic_cloud_client import regions as regions_module

from .conftest import FakeSession, make_client
from .tls_chain import (
    BROKER_HOST,
    CONNECT,
    SUBSCRIBE,
    LocalBroker,
    Root,
    make_leaf,
    make_root,
    make_secrets,
    resolve_to,
    server_context,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cryptography import x509

ACCOUNT = Account(user_id=424242, email="someone@example.invalid", mobile=None)
CHINA_HOST = "mqtt.anycubicloud.com"


def link_for(
    http: FakeSession, root: Root, region: Region = Region.INTERNATIONAL
) -> CloudMqttClient:
    """The library's MQTT link, with its own paho client, trusting ``root``."""
    cloud = make_client(http, make_secrets(root), mode=AuthMode.SLICER, region=region)
    cloud._account = ACCOUNT
    return CloudMqttClient(cloud, connect_timeout=15)


async def connect(
    http: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    leaf: x509.Certificate,
    *,
    host: str = BROKER_HOST,
    region: Region = Region.INTERNATIONAL,
    seen: list[int] | None = None,
) -> list[int]:
    """Connect to a local broker presenting ``leaf`` as ``host``; return the
    MQTT packets the broker received, also copied into ``seen`` once the
    broker has closed, whether ``connect`` succeeded or raised."""
    trusted = make_root()
    if host != region.endpoints.mqtt_host:
        monkeypatch.setitem(
            regions_module._ENDPOINTS,
            region,
            dataclasses.replace(region.endpoints, mqtt_host=host),
        )
    broker = LocalBroker(server_context(leaf, trusted, tmp_path))
    try:
        async with broker:
            resolve_to(monkeypatch, {host}, broker)
            link = link_for(http, trusted, region)
            try:
                await link.connect()
                assert link.is_connected
            finally:
                await link.disconnect()
    finally:
        if seen is not None:
            seen.extend(broker.packets)
    return broker.packets


def test_d44_openssl_in_use() -> None:
    """Shows which OpenSSL this run is on (the CI job on OpenSSL 4 checks it)."""
    print(f"ssl.OPENSSL_VERSION = {ssl.OPENSSL_VERSION}")
    assert ssl.OPENSSL_VERSION_INFO[0] >= 3


async def test_d44_the_international_broker_connects(
    http: FakeSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real shape: no subjectAltName, common name ``*.anycubic.com``,
    reached as ``mqtt-universe.anycubic.com`` from the region table."""
    leaf = make_leaf(make_root())
    seen: list[int] = []
    packets = await connect(http, monkeypatch, tmp_path, leaf, seen=seen)
    assert packets[:2] == [CONNECT, SUBSCRIBE]
    assert seen == packets  # what the refusal tests read is the broker's record


@pytest.mark.parametrize(
    "host",
    [
        "anycubic.com",  # the wildcard needs one label
        "a.mqtt-universe.anycubic.com",  # and only one
        "mqtt-universe.anycubic.net",
        "mqtt-universe.anycubic.com.example.net",
        "127.0.0.1",  # an IP host is never matched by a name
    ],
)
async def test_d44_another_host_name_is_refused(
    http: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    host: str,
) -> None:
    leaf = make_leaf(make_root())
    packets: list[int] = []
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(MqttConnectionError, match="SSLCertVerificationError"),
    ):
        await connect(http, monkeypatch, tmp_path, leaf, host=host, seen=packets)
    assert packets == []  # the broker received nothing
    assert "certificate" in caplog.text
    assert f"host={host}:8883" in caplog.text


async def test_d44_a_certificate_naming_another_host_is_refused(
    http: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The broker presents a certificate for another domain, from the right
    root: refused before any MQTT packet, logged as a certificate error."""
    leaf = make_leaf(make_root(), common_name="*.example.net")
    async with LocalBroker(server_context(leaf, make_root(), tmp_path)) as broker:
        resolve_to(monkeypatch, {BROKER_HOST}, broker)
        link = link_for(http, make_root())
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(MqttConnectionError, match="SSLCertVerificationError"),
        ):
            await link.connect()
        assert not link.is_running
    assert broker.packets == []
    assert "Anycubic MQTT connection failed: SSLCertVerificationError" in caplog.text


async def test_d44_a_chain_from_another_root_is_refused(
    http: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same shape and name, signed by another root: the chain is still
    verified against the pinned root alone."""
    leaf = make_leaf(make_root("Another Root CA"))
    async with LocalBroker(server_context(leaf, make_root(), tmp_path)) as broker:
        resolve_to(monkeypatch, {BROKER_HOST}, broker)
        link = link_for(http, make_root())
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(MqttConnectionError, match="SSLCertVerificationError"),
        ):
            await link.connect()
    assert broker.packets == []
    assert "certificate verify failed" in caplog.text


async def test_d44_alt_names_and_ip_entries_through_the_client(
    http: FakeSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A certificate with subjectAltName is read by its DNS names, and an IP
    host by its IP entries, over the same client."""
    root = make_root()
    named = make_leaf(root, common_name="ignored.example.net", alt_names=(BROKER_HOST,))
    assert (await connect(http, monkeypatch, tmp_path, named))[0] == CONNECT
    by_ip = make_leaf(root, alt_names=(ipaddress.ip_address("127.0.0.1"),))
    packets = await connect(http, monkeypatch, tmp_path, by_ip, host="127.0.0.1")
    assert packets[0] == CONNECT


async def test_d44_china_is_unchanged(
    http: FakeSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """China: no name check (its certificate does not name the host), but the
    chain is still verified against the pinned root."""
    root = make_root()
    other_name = make_leaf(root, common_name="*.example.net")
    packets = await connect(
        http, monkeypatch, tmp_path, other_name, host=CHINA_HOST, region=Region.CHINA
    )
    assert packets[0] == CONNECT
    foreign = make_leaf(make_root("Another Root CA"), common_name=CHINA_HOST)
    with pytest.raises(MqttConnectionError, match="certificate verify failed"):
        await connect(
            http, monkeypatch, tmp_path, foreign, host=CHINA_HOST, region=Region.CHINA
        )
