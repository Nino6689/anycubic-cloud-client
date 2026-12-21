"""A broker chain of the international broker's shape, and a local broker (D44).

The real chain, as a plain TLS probe shows it: a private root ("AC Root CA")
without ``keyUsage``, and a broker certificate whose subject common name is
``*.anycubic.com``, with **no subjectAltName** (and ``basicConstraints``
CA:TRUE). Everything here is throwaway material made at test time; nothing
is written to the repository.

:class:`LocalBroker` is a TLS server speaking just enough MQTT 3.1.1 for the
library's own client (paho-mqtt) to connect and subscribe: CONNACK, SUBACK,
UNSUBACK, PINGRESP. It records every packet type it receives, so a test can
show that nothing was sent over a refused connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import ipaddress
import socket
import ssl
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from anycubic_cloud_client import CloudSecrets

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

BROKER_HOST = "mqtt-universe.anycubic.com"
BROKER_CN = "*.anycubic.com"

_NOW = dt.datetime.now(dt.UTC)


@cache
def _key(name: str) -> rsa.RSAPrivateKey:
    """One RSA key per role, made once per session (RSA keys are slow)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _name(common_name: str | None) -> x509.Name:
    if common_name is None:
        return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Test")])
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _pem(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def _key_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )


@dataclass(frozen=True)
class Root:
    """A private root CA: ``basicConstraints`` only, no ``keyUsage``."""

    key: rsa.RSAPrivateKey
    certificate: x509.Certificate

    @property
    def pem(self) -> bytes:
        return _pem(self.certificate)


@cache
def make_root(common_name: str = "Test AC Root CA") -> Root:
    key = _key(f"root {common_name}")
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(_name(common_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - dt.timedelta(days=1))
        .not_valid_after(_NOW + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return Root(key, certificate)


type AltName = str | ipaddress.IPv4Address | ipaddress.IPv6Address


def make_leaf(
    root: Root,
    common_name: str | None = BROKER_CN,
    alt_names: tuple[AltName, ...] | None = None,
) -> x509.Certificate:
    """A broker certificate signed by ``root``.

    ``alt_names`` ``None`` gives no subjectAltName at all (the real shape);
    strings are DNS names, addresses are IP entries.
    """
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(root.certificate.subject)
        .public_key(_key("leaf").public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - dt.timedelta(days=1))
        .not_valid_after(_NOW + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    )
    if alt_names is not None:
        entries: list[x509.GeneralName] = [
            x509.DNSName(name) if isinstance(name, str) else x509.IPAddress(name)
            for name in alt_names
        ]
        builder = builder.add_extension(
            x509.SubjectAlternativeName(entries), critical=False
        )
    return builder.sign(root.key, hashes.SHA256())


def leaf_der(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.DER)


def make_secrets(root: Root) -> CloudSecrets:
    """Dummy app credentials trusting ``root``, with a client certificate it
    signed (mutual TLS, as the real broker asks)."""
    client_key = _key("client")
    client = (
        x509.CertificateBuilder()
        .subject_name(_name("Throwaway Test Client"))
        .issuer_name(root.certificate.subject)
        .public_key(client_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - dt.timedelta(days=1))
        .not_valid_after(_NOW + dt.timedelta(days=30))
        .sign(root.key, hashes.SHA256())
    )
    return CloudSecrets(
        app_id="FAKEAPPID0000000000000000000000A",
        app_secret="FAKESECRET000000000000000000000B",
        client_id_web="FAKEWEBCLIENTID00001",
        client_id_app="FAKEAPPCLIENTID00002",
        mqtt_ca_pem=root.pem,
        mqtt_client_cert_pem=_pem(client),
        mqtt_client_key_pem=_key_pem(client_key),
    )


def server_context(
    leaf: x509.Certificate, client_root: Root, tmp_path: Path
) -> ssl.SSLContext:
    """The broker's side: presents ``leaf`` and asks for a client certificate."""
    chain = tmp_path / "broker.pem"
    chain.write_bytes(_pem(leaf) + _key_pem(_key("leaf")))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain)
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=client_root.pem.decode("ascii"))
    return context


# -- a local broker ----------------------------------------------------------------------

CONNECT, SUBSCRIBE, UNSUBSCRIBE, PINGREQ, DISCONNECT = 1, 8, 10, 12, 14


async def _remaining_length(reader: asyncio.StreamReader) -> int:
    value, shift = 0, 0
    while True:
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value
        shift += 7


def _topic_count(body: bytes) -> int:
    count, index = 0, 2  # after the packet id
    while index < len(body):
        index += 2 + int.from_bytes(body[index : index + 2], "big") + 1
        count += 1
    return count


@dataclass
class LocalBroker:
    context: ssl.SSLContext
    packets: list[int] = field(default_factory=list)
    port: int = 0
    _server: asyncio.Server | None = None

    async def __aenter__(self) -> LocalBroker:
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", 0, ssl=self.context
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *args: object) -> None:
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5):
                await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                kind = (await reader.readexactly(1))[0] >> 4
                body = await reader.readexactly(await _remaining_length(reader))
                self.packets.append(kind)
                if kind == CONNECT:
                    writer.write(b"\x20\x02\x00\x00")
                elif kind == SUBSCRIBE:
                    count = _topic_count(body)
                    writer.write(bytes([0x90, 2 + count]) + body[:2] + bytes(count))
                elif kind == UNSUBSCRIBE:
                    writer.write(b"\xb0\x02" + body[:2])
                elif kind == PINGREQ:
                    writer.write(b"\xd0\x00")
                elif kind == DISCONNECT:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


def resolve_to(
    monkeypatch: pytest.MonkeyPatch, names: set[str], broker: LocalBroker
) -> None:
    """Make ``names`` resolve to the local broker, and refuse any other name
    but the loopback address, so no test reaches the network."""
    real = socket.getaddrinfo

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host in names:
            return real("127.0.0.1", broker.port, *args, **kwargs)
        if host in ("127.0.0.1", "localhost"):
            return real(host, port, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, f"not resolved in tests: {host}")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
