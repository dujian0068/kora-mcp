"""Unit checks for destination policy, ciphertext binding and declaration normalization."""

import asyncio
import base64
import errno
import ipaddress
import json
import os
import socket
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpcore

from kora_mcp.adapters import diagnostics
from kora_mcp.adapters.mcp import security
from kora_mcp.adapters.mcp.client import normalize
from kora_mcp.core.errors import GatewayError
from tests.support.gateway import offline_environment


class SecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(offline_environment(
            MCP_UPSTREAM_KEY_ID="current",
            MCP_UPSTREAM_KEYS=json.dumps({"current": base64.b64encode(os.urandom(32)).decode()}),
            MCP_UPSTREAM_TARGETS=json.dumps([{"host": "*.example.test", "port": 443,
                                             "cidrs": ["10.23.0.0/16", "2001:db8::/32"]}]),
        ))

    def test_ciphertext_cannot_be_moved_to_another_target(self):
        row = {"id": uuid4(), "endpoint": "https://a.example.test/mcp", "auth_type": "bearer"}
        key, nonce, data = security.encrypt(row, "credential")
        self.assertNotEqual(security.encrypt(row, "credential")[1], nonce)
        row.update(key_id=key, nonce=nonce, ciphertext=data)
        self.assertEqual(security.decrypt(row), "credential")
        for edit in (dict(id=uuid4()), dict(auth_type="api_key"), dict(endpoint="https://b.example.test/mcp"),
                     dict(ciphertext=data[:-1]), dict(key_id="unknown"), dict(nonce=os.urandom(12))):
            with self.subTest(field=next(iter(edit))), self.assertRaises(GatewayError) as caught:
                security.decrypt({**row, **edit})
            self.assertEqual(caught.exception.code, "KEY_UNAVAILABLE")

    def test_extra_headers_remain_bound_and_valid_after_reencryption(self):
        row = {"id": uuid4(), "endpoint": "https://a.example.test/mcp", "auth_type": "api_key"}

        def store(value):
            key, nonce, data = security.encrypt(row, value)
            return dict(row, key_id=key, nonce=nonce, ciphertext=data)

        # A legal legacy static value may itself look like JSON.
        scalar = '{"access_token":"static","extra_headers":{"X-K":"not-a-header"}}'
        self.assertEqual(security.credential(store(scalar)), scalar)
        secret = {"access_token": "test-key", "extra_headers": {"X-Region": "fake-region"}}
        reencrypted = store(security.decrypt(store(secret)))
        self.assertEqual(security.credential(reencrypted), secret)
        for bad in (dict(reencrypted, auth_type="bearer"), store({**secret, "extra_headers": {"Host": "other"}}),
                    store({**secret, "extra_headers": None}), store({**secret, "access_token": "bad\nkey"})):
            with self.assertRaises(GatewayError) as caught:
                security.credential(bad)
            self.assertEqual(caught.exception.code, "KEY_UNAVAILABLE")

    def test_canonical_url_and_policy_do_not_allow_ambiguous_endpoints(self):
        self.assertEqual(security.canonical("HTTPS://A.Example.test:443/Mcp"), "https://a.example.test/Mcp")
        self.assertEqual(security.canonical("https://bücher.example.test"), "https://xn--bcher-kva.example.test/")
        for value in ("http://a.example.test", "https://a.example.test:80", "https://example.test",
                      "https://a.example.test.evil", "https://a.example.test:65536", "https://a.example.test:0",
                      "https://user@a.example.test", "https://a.example.test?", "https://a.example.test#",
                      "https://a.example.test/%2e%2e", "https://a.example.test//mcp", "https://a.example.test/../mcp",
                      "https://a.example.test\\mcp", "https://a.example.test/\nmcp"):
            with self.subTest(value=value), self.assertRaises(GatewayError):
                security.check_host(value)
        with patch.dict(os.environ, MCP_UPSTREAM_TARGETS="[]"), self.assertRaises(GatewayError):
            security.check_host("https://a.example.test/mcp")

    def test_public_https_requires_a_valid_explicit_policy_and_an_https_endpoint(self):
        for policy in ("", "[]", "{}", "true", '{"public_https":false}', '{"public_https":"true"}',
                       '{"public_https":1}', '{"public_https":true,"rules":{}}',
                       '{"public_https":true,"rules":[{}]}', '{"public_https":true,"extra":true}'):
            with self.subTest(policy=policy), patch.dict(os.environ, MCP_UPSTREAM_TARGETS=policy), \
                    self.assertRaises(GatewayError) as rejected:
                security.check_host("https://mcp.example.org/mcp/")
            self.assertEqual(rejected.exception.code, "TARGET_DENIED")

        with patch.dict(os.environ, MCP_UPSTREAM_TARGETS='{"public_https":true}'):
            for host, port in (("mcp.example.org", 443), ("api.example.net", 8443), ("8.8.8.8", 12345)):
                self.assertEqual(security.check_host(f"https://{host}:{port}/mcp"), (host, port))
            for url in ("http://public.example/mcp", "https://user@public.example", "https://public.example:0",
                        "https://public.example:65536/mcp", "https://127.0.0.1", "https://[::ffff:127.0.0.1]",
                        "https://169.254.169.254", "https://[::1]", "https://10.0.1.2", "https://168.63.129.16"):
                with self.subTest(url=url), self.assertRaises(GatewayError):
                    security.check_host(url)

    async def test_public_https_rechecks_all_dns_answers_and_rejects_local_interfaces(self):
        os.environ["MCP_UPSTREAM_TARGETS"] = '{"public_https":true}'
        loop = asyncio.get_running_loop()
        endpoint = "https://new.example:8443/mcp"

        def answers(*values):
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 8443))
                    for ip in values]

        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as dns, \
                patch.object(security.socket, "socket") as sock:
            bind = sock.return_value.__enter__.return_value.bind
            bind.side_effect = OSError(errno.EADDRNOTAVAIL, "remote")
            dns.return_value = answers("8.8.8.8", "2606:4700:4700::1111")
            self.assertEqual(await security.check_destination(endpoint), endpoint)
            self.assertEqual(dns.call_args.args, ("new.example", 8443))
            for bad in ("10.0.0.1", "192.168.4.1", "172.16.4.2", "100.64.0.1", "fc00::1", "127.0.0.1",
                        "::1", "::ffff:192.168.1.1", "169.254.169.254", "168.63.129.16", "100.100.100.200",
                        "fd00:ec2::254", "198.18.0.1", "2001:db8::1", "192.0.2.5", "224.0.0.1", "fe80::1"):
                dns.return_value = answers("8.8.8.8", bad)
                with self.subTest(bad=bad), self.assertRaises(GatewayError) as rejected:
                    await security.check_destination(endpoint)
                self.assertEqual(rejected.exception.code, "TARGET_DENIED")
            dns.return_value = answers("8.8.8.8")
            bind.side_effect = None
            with self.assertRaises(GatewayError):
                await security.check_destination(endpoint)

    async def test_public_https_allows_private_only_by_explicit_host_port_and_subnet(self):
        rules = [{"host": "orders.example", "port": 9443, "cidrs": ["10.23.1.0/24"]},
                 {"host": "other.example", "port": 9443, "cidrs": ["0.0.0.0/0", "::/0"]}]
        os.environ["MCP_UPSTREAM_TARGETS"] = json.dumps({"public_https": True, "rules": rules})
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as dns, \
                patch.object(security.socket, "socket") as sock:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError(errno.EADDRNOTAVAIL, "remote")
            dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.23.1.5", 9443))]
            self.assertEqual(await security.addresses("orders.example", 9443), ["10.23.1.5"])
            for host, port in (("orders.example", 443), ("other.example", 9443), ("new.example", 9443)):
                with self.subTest(host=host, port=port), self.assertRaises(GatewayError):
                    await security.addresses(host, port)
            dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.23.2.5", 9443))]
            with self.assertRaises(GatewayError):
                await security.addresses("orders.example", 9443)

    def test_endpoint_identity_rejects_ambiguous_hosts_and_normalizes_ipv6(self):
        for host in (".example.test", "a..example.test", "-bad.example.test", "bad-.example.test",
                     "a;.example.test", "a" * 64 + ".example.test", "1.2.3", "0x7f000001"):
            with self.subTest(host=host), self.assertRaises(GatewayError):
                security.canonical("https://" + host + "/mcp")
        self.assertEqual(security.canonical("https://[2001:0db8:0000::1]:443/mcp"), "https://[2001:db8::1]/mcp")
        self.assertEqual(security.canonical("https://测试.example.test/"), "https://xn--0zwm56d.example.test/")

    def test_broad_public_target_rule_does_not_implicitly_authorize_private_networks(self):
        public = [ipaddress.ip_network(net) for net in ("0.0.0.0/0", "::/0")]
        for address in ("10.0.1.2", "172.31.1.2", "192.168.2.1", "100.64.2.1", "fd00::1"):
            ip = ipaddress.ip_address(address)
            with self.subTest(address=address):
                self.assertFalse(security._permitted(ip, public))
                self.assertTrue(security._permitted(ip, [*public, ipaddress.ip_network(address)]))
        for address in ("fd00:ec2::254", "0.0.0.1"):
            self.assertFalse(security._permitted(ipaddress.ip_address(address), [ipaddress.ip_network(address)]))

    async def test_dns_mixed_answers_local_addresses_and_mapped_ipv4_are_checked(self):
        loop = asyncio.get_running_loop()

        def answers(*ips):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]

        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as dns:
            for bad in ("10.24.0.1", "127.0.0.1", "::1", "169.254.169.254", "100.100.100.200",
                        "168.63.129.16", "::ffff:127.0.0.1", "0.0.0.0", "fe80::1", "ff02::1", "224.0.0.1"):
                dns.return_value = answers("10.23.1.1", bad)
                with self.subTest(bad=bad), self.assertRaises(GatewayError):
                    await security.addresses("a.example.test", 443)
            dns.return_value = answers("::ffff:10.23.1.1")
            with patch.object(security.socket, "socket"):
                with self.assertRaises(GatewayError):
                    await security.addresses("a.example.test", 443)
            with patch.object(security.socket, "socket") as sock:
                sock.return_value.__enter__.return_value.bind.side_effect = OSError(errno.EADDRNOTAVAIL, "remote")
                self.assertEqual(await security.addresses("a.example.test", 443), ["10.23.1.1"])

    async def test_dns_unavailable_timeout_and_denied_targets_are_distinct(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as dns:
            for answers, error, expected in (
                ([], None, (503, "UNREACHABLE")),
                ([], socket.gaierror(socket.EAI_AGAIN, "private"), (503, "UNREACHABLE")),
                ([], TimeoutError("private"), (503, "TIMEOUT")),
                ([(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))], None, (422, "TARGET_DENIED")),
            ):
                dns.return_value, dns.side_effect = answers, error
                state = SimpleNamespace()
                with (self.subTest(expected=expected), self.assertRaises(GatewayError) as caught,
                      diagnostics.observe(state, 30000)):
                    await security.check_destination("https://a.example.test/mcp")
                self.assertEqual((caught.exception.status, caught.exception.code), expected)
                cause = {"UNREACHABLE": "DNS_FAILED", "TIMEOUT": "DNS_TIMEOUT"}.get(expected[1], expected[1])
                self.assertEqual(state.diagnostic.cause, cause)
                self.assertNotIn("private", str(state.diagnostic))
                self.assertNotIn("private", caught.exception.message)

    async def test_backend_dials_only_a_checked_ip_and_revalidates_each_connection(self):
        with patch.object(security, "addresses", side_effect=[["10.23.2.1"], security.denied()]) as check:
            with patch.object(httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock) as dial:
                backend = security.ApprovedNetwork()
                await backend.connect_tcp("orders.example.test", 443, timeout=3)
                with self.assertRaises(GatewayError):
                    await backend.connect_tcp("orders.example.test", 443)
                self.assertEqual(check.await_count, 2)
                dial.assert_awaited_once_with("10.23.2.1", 443, 3, None, None)

    def test_normalization_validates_remote_declarations_without_coercion(self):
        value = Decimal("1234567890.000000000000000001")
        schema = {"type": "object", "properties": {"amount": {"type": "number", "minimum": value}}}
        row = {"name": "read", "inputSchema": schema}
        (name, normalized), = normalize([row])
        self.assertEqual((name, normalized["description"]), ("read", "read"))
        self.assertEqual(normalized["input_schema"], schema)
        self.assertIsNone(normalized["read_only_hint"])
        for edit in ({"name": "in valid"}, {"annotations": {"readOnlyHint": "true"}},
                     {"inputSchema": {"type": "string"}}, {"outputSchema": {"type": "integer"}}):
            with self.assertRaises((ValueError, GatewayError)):
                normalize([{**row, **edit}])
