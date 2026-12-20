"""The network backend pins a checked IP without bypassing SNI or HTTPS validation."""

import asyncio
import os
import ssl
import unittest
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from kora_mcp.adapters.mcp import security
from tests.support.gateway import offline_environment


def credentials(folder):
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "server.example.test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("server.example.test")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, str(cert_path)


class UpstreamTLS(unittest.IsolatedAsyncioTestCase):
    async def test_private_trust_root_and_hostname_are_both_required(self):
        requests, names = [], []
        context, ca = credentials(Path(self.enterContext(TemporaryDirectory())))
        context.set_servername_callback(lambda _, name, __: names.append(name))

        async def handle(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()
            with suppress(ConnectionResetError):
                await writer.wait_closed()

        self.enterContext(offline_environment())
        # Only the DNS policy is mocked. The client still uses the production
        # transport, TLS context and peer-name checks on a real local socket.
        self.enterContext(patch.object(security, "addresses", return_value=["127.0.0.1"]))
        loop = asyncio.get_running_loop()
        loop.set_debug(False)  # The two intentional handshake failures are expected.
        async with await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context) as listener:
            port = listener.sockets[0].getsockname()[1]
            for host, trust, valid in (("server", "", False), ("other", ca, False), ("server", ca, True)):
                with patch.dict(os.environ, MCP_UPSTREAM_CA=trust):
                    async with httpx.AsyncClient(transport=security.UpstreamTransport(),
                                                 headers={"Authorization": "Bearer test-token"}) as client:
                        url = f"https://{host}.example.test:{port}/mcp"
                        if not valid:
                            with self.assertRaises(httpx.ConnectError):
                                await client.get(url)
                        else:
                            self.assertEqual((await client.get(url)).text, "ok")
        self.assertEqual(names, ["server.example.test", "other.example.test", "server.example.test"])
        self.assertEqual(len(requests), 1)
        self.assertIn(b"Host: server.example.test:", requests[0])
