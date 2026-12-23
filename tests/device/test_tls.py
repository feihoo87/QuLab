"""Certificate-authenticated device connection using disposable loopback identities."""

import ipaddress
import ssl
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import numpy as np
import pytest
from qlispc.commands import READ, WRITE

from qulab.device import DeviceManager, DeviceServer, RemoteDevices, ExecutionUnknown
from qulab.device import Access

x509 = pytest.importorskip("cryptography.x509")
ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
hashes = pytest.importorskip("cryptography.hazmat.primitives.hashes")


def _certificate(tmp_path, role):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, role)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    certfile = tmp_path / (role + ".crt")
    keyfile = tmp_path / (role + ".key")
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certfile, keyfile


def test_authenticated_session(tmp_path):
    """Reject a client without its certificate and exchange typed values over TLS."""
    host = _certificate(tmp_path, "server")
    peer = _certificate(tmp_path, "client")
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.verify_mode = ssl.CERT_REQUIRED
    server_tls.load_cert_chain(*host)
    server_tls.load_verify_locations(cafile=peer[0])
    client_tls = ssl.create_default_context(cafile=host[0])
    manager = DeviceManager("sim")
    scope = Mock()
    scope.read.return_value = np.ones((128, 128))
    manager.register("scope", scope, access=Access(reads=("M1.Trace",), writes=("M1.Size",)))
    with manager, DeviceServer(manager, tls=server_tls) as service:
        with pytest.raises((OSError, ExecutionUnknown)):
            with RemoteDevices(*service.server_address, tls=client_tls):
                pytest.fail("Unexpected client without certificate")
        client_tls.load_cert_chain(*peer)
        with RemoteDevices(*service.server_address, tls=client_tls, name="sim") as remote:
            batch = [WRITE("scope.M1.Size", 128), READ("scope.M1.Trace")]
            data = remote.execute(batch).values["scope.M1.Trace"]
            assert data.shape == (128, 128) and np.isfinite(data).all()
