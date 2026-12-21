"""The broker's host name check, done here rather than by OpenSSL (D44).

The international broker's certificate names its host only in the subject
common name (``*.anycubic.com``) and carries no subjectAltName. OpenSSL 3
falls back to the common name when there is no subjectAltName; OpenSSL 4 does
not, and Python's ``hostname_checks_common_name`` does not bring the fallback
back. So the broker's TLS context leaves OpenSSL's own name check off and
:class:`BrokerTlsContext` checks the name itself, right after the handshake
and before the socket is handed back, on every OpenSSL alike. The chain is
still verified by OpenSSL against the pinned CA (``CERT_REQUIRED``).

The rules (:func:`certificate_names_host`):

- the DNS names in subjectAltName when there are any, else the subject
  common name;
- a wildcard counts only as the whole leftmost label and matches exactly one
  label; it never stands for a top-level domain (``*.com``);
- an IP address is matched only against the subjectAltName IP entries;
- names compare without case and without a trailing dot.
"""

from __future__ import annotations

import ipaddress
import ssl
from typing import TYPE_CHECKING

from cryptography import x509
from cryptography.x509.oid import NameOID

if TYPE_CHECKING:
    from collections.abc import Buffer

    type ReadableBuffer = Buffer
    type WriteableBuffer = Buffer

#: OpenSSL's ``X509_V_ERR_HOSTNAME_MISMATCH``, set on the error we raise.
HOSTNAME_MISMATCH = 62

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _normalise(name: str) -> str:
    """Lower case, without one trailing dot."""
    name = name.lower()
    return name[:-1] if name.endswith(".") else name


def _ip_address(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def name_matches(pattern: str, host: str) -> bool:
    """Does one DNS name from a certificate (``pattern``) name ``host``?

    Both are compared without case and without a trailing dot. ``*`` counts
    only as the whole leftmost label of a pattern with at least two more
    labels, and stands for exactly one non-empty label of ``host``.
    """
    pattern_labels = _normalise(pattern).split(".")
    host_labels = _normalise(host).split(".")
    if len(pattern_labels) != len(host_labels):
        return False
    if not all(pattern_labels) or not all(host_labels):
        return False
    first, *rest = pattern_labels
    if any("*" in label for label in rest):
        return False
    if first == "*":
        # Never a top-level domain: "*.com" and a lone "*" name nothing.
        return len(rest) >= 2 and rest == host_labels[1:]
    if "*" in first:
        return False
    return pattern_labels == host_labels


def certificate_names_host(der: bytes, host: str) -> bool:
    """Does the DER certificate ``der`` name ``host`` (the rules above)?

    A certificate that cannot be read names nothing.
    """
    try:
        certificate = x509.load_der_x509_certificate(der)
        try:
            alt_names: x509.SubjectAlternativeName | None = (
                certificate.extensions.get_extension_for_class(
                    x509.SubjectAlternativeName
                ).value
            )
        except x509.ExtensionNotFound:
            alt_names = None
        common_names = [
            attribute.value
            for attribute in certificate.subject.get_attributes_for_oid(
                NameOID.COMMON_NAME
            )
            if isinstance(attribute.value, str)
        ]
    except ValueError:
        return False
    address = _ip_address(host)
    if address is not None:
        if alt_names is None:
            return False
        return address in alt_names.get_values_for_type(x509.IPAddress)
    dns_names = alt_names.get_values_for_type(x509.DNSName) if alt_names else []
    patterns = dns_names or common_names
    return any(name_matches(pattern, host) for pattern in patterns)


def _mismatch(host: str | None) -> ssl.SSLCertVerificationError:
    message = (
        f"Hostname mismatch, certificate is not valid for {host!r}"
        if host
        else "No host name to check the certificate against"
    )
    error = ssl.SSLCertVerificationError(1, f"certificate verify failed: {message}")
    error.verify_code = HOSTNAME_MISMATCH
    error.verify_message = message
    return error


def check_peer_name(connection: ssl.SSLSocket | ssl.SSLObject) -> None:
    """Raise :class:`ssl.SSLCertVerificationError` unless the peer's
    certificate names the host the connection was opened for."""
    host = connection.server_hostname
    der = connection.getpeercert(binary_form=True)
    if not host or not der or not certificate_names_host(der, host):
        raise _mismatch(host)


class BrokerSSLSocket(ssl.SSLSocket):
    """An SSL socket that checks the broker's name once the handshake is done.

    On a mismatch the socket is closed before the error is raised, so no MQTT
    packet can be sent over it. Reading or writing before the name has been
    checked runs the handshake (and the check) first: OpenSSL would otherwise
    complete a handshake left to the first read or write on its own, without
    the check.
    """

    _name_checked = False

    def do_handshake(self, block: bool = False) -> None:
        super().do_handshake(block)
        try:
            check_peer_name(self)
        except ssl.SSLCertVerificationError:
            self.close()
            raise
        self._name_checked = True

    def _require_name(self) -> None:
        if not self._name_checked:
            self.do_handshake()

    def read(self, len: int = 1024, buffer: WriteableBuffer | None = None) -> bytes:
        self._require_name()
        return super().read(len, buffer)

    def write(self, data: ReadableBuffer) -> int:
        self._require_name()
        return super().write(data)

    def send(self, data: ReadableBuffer, flags: int = 0) -> int:
        # sendall() and sendfile() send through here, recv() and
        # recv_into() read through read().
        self._require_name()
        return super().send(data, flags)


class BrokerSSLObject(ssl.SSLObject):
    """The memory-BIO form of :class:`BrokerSSLSocket` (for asyncio users).

    A refused name refuses every later read and write as well.
    """

    _name_checked = False

    def do_handshake(self) -> None:
        super().do_handshake()
        check_peer_name(self)
        self._name_checked = True

    def _require_name(self) -> None:
        if not self._name_checked:
            self.do_handshake()

    def read(self, len: int = 1024, buffer: WriteableBuffer | None = None) -> bytes:
        self._require_name()
        return super().read(len, buffer)

    def write(self, data: ReadableBuffer) -> int:
        self._require_name()
        return super().write(data)


class BrokerTlsContext(ssl.SSLContext):
    """A client context whose sockets check the peer's name themselves.

    ``check_hostname`` must stay ``False`` (OpenSSL 4 would refuse a
    certificate named only by its common name); every socket or object this
    context wraps applies :func:`certificate_names_host` to the
    ``server_hostname`` it was opened for, and refuses a connection opened
    without one.
    """

    sslsocket_class = BrokerSSLSocket
    sslobject_class = BrokerSSLObject
