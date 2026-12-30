"""Test pairing constraints and the private Hermes profile used by staging."""

import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import ssl
import tempfile
import unittest
from unittest.mock import AsyncMock, patch


stage = runpy.run_path(str(Path(__file__).resolve().parents[1] / "hermes-staging.py"))
ROOT = Path(__file__).resolve().parents[2]


def pairing():
    return {
        "schema": 1, "mcp_revision": "2026-07-28",
        "bot_address": "stagingbot@dc-stage.ansrlabs.org",
        "peer_address": "stagingpeer@dc-stage.ansrlabs.org",
        "bot": {
            "account": 1, "chat": 10, "self_key_digest": "a" * 64,
            "contact_key_digest": "b" * 64,
        },
        "peer": {
            "account": 1, "chat": 11, "self_key_digest": "b" * 64,
            "contact_key_digest": "a" * 64,
        },
    }


class StageTests(unittest.TestCase):
    def test_stage_transport_defaults_to_strict_and_bridge_is_local(self):
        address = pairing()["bot_address"]
        direct = stage["settings_for_stage"](address)
        self.assertEqual(direct["imapSecurity"], "ssl")
        self.assertEqual(direct["smtpSecurity"], "ssl")
        self.assertEqual(direct["certificateChecks"], "strict")
        bridge = stage["settings_for_stage"](address, loopback_tls=True)
        self.assertEqual(bridge["imapServer"], "127.0.0.1")
        self.assertEqual(bridge["smtpServer"], "127.0.0.1")
        self.assertEqual((bridge["imapPort"], bridge["smtpPort"]), (10993, 10465))
        self.assertEqual((bridge["imapUser"], bridge["smtpUser"]), (address, address))

    def test_core_vcard_can_have_folded_crlf_key_lines(self):
        key = b"public-key-fixture" * 3
        data = base64.b64encode(key).decode()
        value = "KEY:data:application/pgp-keys;base64\\," + data[:18] + "\r\n " + data[18:]
        vcard = "BEGIN:VCARD\r\n" + value + "\r\nEND:VCARD\r\n"
        actual = stage["key_digest"](lambda *_args: vcard, 1, 2)
        self.assertEqual(actual, hashlib.sha256(key).hexdigest())

    def test_missing_staging_ca_fails_before_bridge_uses_local_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca_file = Path(tmp) / "malformed-ca"
            ca_file.write_text("malformed CA")
            with self.assertRaises(ssl.SSLError):
                stage["stage_tls_context"](ca_file)

    def test_stage_addresses_and_reciprocal_keys_are_required(self):
        record = pairing()
        self.assertEqual(stage["verify_pairing"](record), record)
        record["peer"]["contact_key_digest"] = "c" * 64
        with self.assertRaisesRegex(RuntimeError, "reciprocal keys"):
            stage["verify_pairing"](record)
        record = pairing()
        record["peer_address"] = "peer@example.org"
        with self.assertRaisesRegex(RuntimeError, "dedicated mailboxes"):
            stage["verify_pairing"](record)

    def test_profile_is_private_and_refuses_a_repin(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "staging"
            record = pairing()
            profile = stage["prepare_gateway"](work, ROOT, record)
            self.assertEqual(profile.stat().st_mode & 0o777, 0o700)
            self.assertEqual((work / "adapter").stat().st_mode & 0o777, 0o700)
            self.assertEqual(json.loads((work / "pairing.json").read_text()), record)
            self.assertEqual(stage["prepare_gateway"](work, ROOT, record), profile)
            record["bot"]["chat"] = 12
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                stage["prepare_gateway"](work, ROOT, record)

    def test_environment_drops_unrelated_platforms_and_sets_one_peer(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "fixture"}):
            work = Path(tmp) / "staging"
            record = pairing()
            env = stage["gateway_environment"](work, ROOT, record, "s" * 40, 19229, ROOT)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", env)
            self.assertEqual(env["HOME"], str(work / "hermes"))
            self.assertEqual(env["DELTACHAT_MCP_URL"], "http://127.0.0.1:19229/mcp")
            self.assertEqual(env["DELTACHAT_ALLOWED_USERS"], env["DELTACHAT_MCP_PEER_ADDR"])
            self.assertEqual(env["DELTACHAT_MCP_PEER_CHAT_ID"], "10")
            self.assertEqual(env["DELTACHAT_MCP_HELP_ONLY"], "1")
            for path in work.rglob("*"):
                if path.is_file():
                    self.assertNotIn("s" * 40, path.read_text())


class TlsEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_dial_uses_fixed_loopback_and_the_tls_stage_name(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        connect = AsyncMock(return_value=("reader", "writer"))
        with patch("asyncio.open_connection", connect):
            with self.assertRaisesRegex(RuntimeError, "staging IMAPS or SMTPS"):
                await stage["open_stage_tls"](443, context)
            self.assertEqual(await stage["open_stage_tls"](993, context), ("reader", "writer"))
        connect.assert_awaited_once_with(
            "127.0.0.1", 993, ssl=context, server_hostname="dc-stage.ansrlabs.org",
            ssl_handshake_timeout=8, ssl_shutdown_timeout=2,
        )


if __name__ == "__main__":
    unittest.main()
