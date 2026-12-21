"""D44: the broker name rules, one case each, and the context that applies them.

The rules (``broker_tls``): subjectAltName DNS names when there are any, else
the subject common name; a wildcard only as the whole leftmost label,
matching exactly one label, never for a top-level domain; an IP host only
against IP entries; no case, no trailing dot.
"""

from __future__ import annotations

import contextlib
import ipaddress
import socket
import ssl
import threading
from typing import TYPE_CHECKING

import pytest

from anycubic_cloud_client import Region
from anycubic_cloud_client.broker_tls import (
    HOSTNAME_MISMATCH,
    BrokerTlsContext,
    certificate_names_host,
    name_matches,
)
from anycubic_cloud_client.mqtt_identity import build_tls_context

from .tls_chain import (
    BROKER_CN,
    BROKER_HOST,
    AltName,
    leaf_der,
    make_leaf,
    make_root,
    make_secrets,
    server_context,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

IP4 = ipaddress.ip_address("192.0.2.7")
IP6 = ipaddress.ip_address("2001:db8::7")


def names(
    host: str, common_name: str | None, alt_names: tuple[AltName, ...] | None = None
) -> bool:
    leaf = make_leaf(make_root(), common_name=common_name, alt_names=alt_names)
    return certificate_names_host(leaf_der(leaf), host)


# -- which names are read ------------------------------------------------------------------


def test_d44_rule_the_common_name_without_alt_names() -> None:
    """The real broker's shape: no subjectAltName, so the common name."""
    assert names(BROKER_HOST, BROKER_CN)
    assert names(BROKER_HOST, BROKER_HOST)
    assert not names(BROKER_HOST, "*.example.net")
    assert not names(BROKER_HOST, None)  # no common name, no alt names


def test_d44_rule_alt_name_dns_entries_come_first() -> None:
    """With DNS names in subjectAltName the common name is not read."""
    assert names(BROKER_HOST, "*.example.net", (BROKER_HOST,))
    assert names(BROKER_HOST, None, ("other.example.net", "*.anycubic.com"))
    assert not names(BROKER_HOST, BROKER_CN, ("other.example.net",))


def test_d44_rule_alt_names_without_dns_entries_fall_back_to_the_common_name() -> None:
    """IP entries alone leave the common name in force for a DNS host: D44
    reads "the DNS names in subjectAltName when there are any" (B11-Q1)."""
    assert names(BROKER_HOST, BROKER_CN, (IP4,))
    assert not names(BROKER_HOST, "*.example.net", (IP4,))


# -- wildcards -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        "mqtt-*.anycubic.com",
        "*universe.anycubic.com",
        "m*.anycubic.com",
        "**.anycubic.com",
    ],
)
def test_d44_rule_a_wildcard_is_only_a_whole_leftmost_label(pattern: str) -> None:
    assert not names(BROKER_HOST, pattern)


@pytest.mark.parametrize(
    "pattern",
    ["mqtt-universe.*.com", "mqtt-universe.anycubic.*", "*.*.com"],
)
def test_d44_rule_a_wildcard_is_only_ever_the_leftmost_label(pattern: str) -> None:
    assert not names(BROKER_HOST, pattern)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("mqtt-universe.anycubic.com", True),
        ("x.anycubic.com", True),
        ("anycubic.com", False),  # no label for the wildcard
        ("a.mqtt-universe.anycubic.com", False),  # two labels
        (".anycubic.com", False),  # an empty label
    ],
)
def test_d44_rule_a_wildcard_matches_exactly_one_label(
    host: str, expected: bool
) -> None:
    assert names(host, BROKER_CN) is expected


@pytest.mark.parametrize(
    ("pattern", "host"),
    [("*.com", "anycubic.com"), ("*", "localhost"), ("*.", "com"), ("*.com.", "a.com")],
)
def test_d44_rule_a_wildcard_never_stands_for_a_top_level_domain(
    pattern: str, host: str
) -> None:
    assert not names(host, pattern)
    assert not names(host, None, (pattern,))


# -- IP hosts ------------------------------------------------------------------------------------


def test_d44_rule_an_ip_host_is_matched_only_against_ip_entries() -> None:
    assert names("192.0.2.7", None, (IP4,))
    assert names("2001:db8::7", None, (IP6,))
    assert names("2001:DB8:0:0:0:0:0:7", None, (IP6,))  # the same address
    assert not names("192.0.2.8", None, (IP4,))
    assert not names("192.0.2.7", "192.0.2.7")  # not by the common name
    assert not names("192.0.2.7", None, ("192.0.2.7",))  # not by a DNS entry
    assert not names("192.0.2.7", "*.0.2.7")  # nor a wildcard
    assert not names("192.0.2.7", BROKER_CN)  # no subjectAltName at all


# -- case and trailing dots --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "host"),
    [
        ("*.AnyCubic.COM", BROKER_HOST),
        (BROKER_CN, "MQTT-Universe.Anycubic.Com"),
        ("MQTT-UNIVERSE.ANYCUBIC.COM", BROKER_HOST),
    ],
)
def test_d44_rule_names_compare_without_case(pattern: str, host: str) -> None:
    assert names(host, pattern)
    assert names(host, None, (pattern,))


@pytest.mark.parametrize(
    ("pattern", "host"),
    [
        (BROKER_CN, BROKER_HOST + "."),
        (BROKER_CN + ".", BROKER_HOST),
        (BROKER_CN + ".", BROKER_HOST + "."),
    ],
)
def test_d44_rule_names_compare_without_a_trailing_dot(pattern: str, host: str) -> None:
    assert names(host, pattern)
    assert not name_matches(pattern, BROKER_HOST + "..")  # one dot, not two


def test_d44_an_unreadable_certificate_names_nothing() -> None:
    assert not certificate_names_host(b"not a certificate", BROKER_HOST)


# -- the context -------------------------------------------------------------------------------


def test_d44_the_international_context_checks_the_name_itself() -> None:
    secrets = make_secrets(make_root())
    context = build_tls_context(secrets, Region.INTERNATIONAL.endpoints)
    assert isinstance(context, BrokerTlsContext)
    # OpenSSL's own check is off (OpenSSL 4 reads no common name), which also
    # keeps paho-mqtt from calling ssl.match_hostname.
    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_REQUIRED
    china = build_tls_context(secrets, Region.CHINA.endpoints)
    assert not isinstance(china, BrokerTlsContext)
    assert china.check_hostname is False
    assert china.verify_mode == ssl.CERT_REQUIRED


def _memory_handshake(
    client: ssl.SSLContext,
    server: ssl.SSLContext,
    host: str | None,
    step: Callable[[ssl.SSLObject], object] = lambda tls: tls.do_handshake(),
    keep: list[ssl.SSLObject] | None = None,
) -> ssl.SSLObject:
    """A handshake over memory BIOs (the asyncio form of a connection).

    ``step`` is what the client calls until it gets through: the handshake
    itself, or a first write that leaves the handshake to OpenSSL. The client
    object is also put in ``keep``, so a test can use it after a refusal.
    """
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls_client = client.wrap_bio(to_client, to_server, server_hostname=host)
    tls_server = server.wrap_bio(s_in, s_out, server_side=True)
    if keep is not None:
        keep.append(tls_client)
    for _ in range(10):
        try:
            step(tls_client)
        except ssl.SSLWantReadError:
            pass
        else:
            return tls_client
        finally:
            s_in.write(to_server.read())
        with contextlib.suppress(ssl.SSLWantReadError):
            tls_server.do_handshake()
        to_client.write(s_out.read())
    raise AssertionError("the handshake never finished")


def test_d44_the_memory_bio_form_checks_the_name_too(tmp_path: Path) -> None:
    root = make_root()
    secrets = make_secrets(root)
    client = build_tls_context(secrets, Region.INTERNATIONAL.endpoints)
    server = server_context(make_leaf(root), root, tmp_path)
    assert _memory_handshake(client, server, BROKER_HOST).server_hostname
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch") as err:
        _memory_handshake(client, server, "anycubic.com")
    assert err.value.verify_code == HOSTNAME_MISMATCH
    with pytest.raises(ssl.SSLCertVerificationError, match="No host name"):
        _memory_handshake(client, server, None)


def test_d44_a_write_before_the_handshake_checks_the_name_too(tmp_path: Path) -> None:
    """OpenSSL completes a handshake left to the first write or read on its
    own; the name is checked then as well, so no byte reaches a broker with
    another name (sockets and memory BIOs)."""
    root = make_root()
    client = build_tls_context(make_secrets(root), Region.INTERNATIONAL.endpoints)
    server = server_context(make_leaf(root), root, tmp_path)

    def exchange(host: str) -> tuple[bytes, BaseException | None]:
        near, far = socket.socketpair()
        received: list[bytes] = []

        def serve() -> None:
            with (
                contextlib.suppress(OSError),
                far,
                server.wrap_socket(far, server_side=True) as tls,
            ):
                while chunk := tls.recv(16):
                    received.append(chunk)

        thread = threading.Thread(target=serve)
        thread.start()
        error: BaseException | None = None
        try:
            with client.wrap_socket(
                near, server_hostname=host, do_handshake_on_connect=False
            ) as tls:
                tls.write(b"\x10")  # no do_handshake() first
                tls.sendall(b"\x00")
        except ssl.SSLCertVerificationError as err:
            error = err
        finally:
            near.close()
            thread.join(10)
        return b"".join(received), error

    assert exchange(BROKER_HOST) == (b"\x10\x00", None)
    data, error = exchange("anycubic.com")
    assert data == b""
    assert isinstance(error, ssl.SSLCertVerificationError)
    assert "Hostname mismatch" in str(error)

    # The memory-BIO form: a first write runs the handshake and the check,
    # and a refused object stays refused.
    named = _memory_handshake(client, server, BROKER_HOST, lambda tls: tls.write(b"x"))
    with pytest.raises(ssl.SSLWantReadError):
        named.read(1)  # checked once; nothing to read yet
    kept: list[ssl.SSLObject] = []
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
        _memory_handshake(
            client, server, "anycubic.com", lambda tls: tls.write(b"x"), kept
        )
    (refused,) = kept
    for attempt in (lambda: refused.write(b"x"), lambda: refused.read(1)):
        with pytest.raises(ssl.SSLCertVerificationError):
            attempt()


def test_d44_a_refused_socket_is_closed(tmp_path: Path) -> None:
    """B11-A1: after a name mismatch the socket is closed, not left open."""
    root = make_root()
    client = build_tls_context(make_secrets(root), Region.INTERNATIONAL.endpoints)
    server = server_context(make_leaf(root), root, tmp_path)
    near, far = socket.socketpair()
    far.settimeout(10)

    def serve() -> None:
        with (
            contextlib.suppress(OSError),
            far,
            server.wrap_socket(far, server_side=True) as tls,
        ):
            tls.recv(16)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    tls = client.wrap_socket(
        near, server_hostname="anycubic.com", do_handshake_on_connect=False
    )
    try:
        with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
            tls.do_handshake()
        assert tls.fileno() == -1  # closed by the refusal itself
    finally:
        tls.close()
        thread.join(10)
