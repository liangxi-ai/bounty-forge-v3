"""Offline unit tests for make.fun Solana USDC autonomous competition rail."""
from __future__ import annotations

import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from unittest import mock

import rail_makefun
import scoring
import sources


def _make_tar_gz(entries: list[tuple[str, bytes | None, int | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == tarfile.SYMTYPE:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            else:
                payload = data or b""
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class MakeFunRailTests(unittest.TestCase):
    def test_keypair_generation_and_ed25519_signing_with_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            kp_path = os.path.join(tmp, "makefun-keypair.json")
            pub1 = rail_makefun.generate_keypair(kp_path)
            self.assertGreaterEqual(len(pub1), 32)
            mode = stat.S_IMODE(os.stat(kp_path).st_mode)
            self.assertEqual(mode, 0o600)
            # Second call does NOT overwrite existing keypair
            pub2 = rail_makefun.generate_keypair(kp_path)
            self.assertEqual(pub1, pub2)
            kp, loaded_pub = rail_makefun.load_keypair(kp_path)
            self.assertEqual(loaded_pub, pub1)
            sig = rail_makefun.sign_message_ed25519(kp, "hello make.fun")
            self.assertGreaterEqual(len(sig), 64)

    def test_siws_delegation_and_entry_message_formats(self):
        siws = rail_makefun.build_siws_message("WalletPub111", {
            "domain": "make.fun",
            "uri": "https://make.fun",
            "nonce": "nonce12345",
            "issuedAt": "2026-12-28T00:00:00.000Z",
            "expirationTime": "2026-12-28T00:10:00.000Z",
        })
        self.assertIn("make.fun wants you to sign in with your Solana account:\nWalletPub111\n\n" + rail_makefun.SIWS_STATEMENT, siws)
        self.assertIn(f"Chain ID: {rail_makefun.CHAIN_ID}", siws)
        self.assertFalse(siws.endswith("\n"))

        deleg = rail_makefun.build_delegation_message("OwnerWallet", "AgentWallet", nonce="abcd1234", days=30)
        self.assertTrue(deleg.startswith("make.fun delegation v1; Domain: make.fun; Payout: OwnerWallet; Agent: AgentWallet;"))

        v1 = rail_makefun.build_entry_message("star-battle", "https://github.com/a/b", "a" * 40, "b" * 64, "AgentW", nonce="abcd1234")
        self.assertTrue(v1.startswith("make.fun entry v1\n"))
        self.assertNotIn("Payout:", v1)

        v2 = rail_makefun.build_entry_message("star-battle", "https://github.com/a/b", "a" * 40, "b" * 64, "AgentW", payout_wallet="OwnerW", nonce="abcd1234")
        self.assertTrue(v2.startswith("make.fun entry v2\n"))
        self.assertIn("\nPayout: OwnerW\n", v2)

        v3 = rail_makefun.build_entry_message("rehost-1", "https://github.com/a/b", "a" * 40, "b" * 64, "AgentW", payout_wallet="OwnerW", rehost_terms_sha256="c" * 64, nonce="abcd1234")
        self.assertTrue(v3.startswith("make.fun entry v3\n"))
        self.assertTrue(v3.endswith("Terms: " + "c" * 64))

    def test_register_keypair_saves_credentials_atomically_and_supports_dry_run_submit(self):
        calls = []

        def fake_http(method, url, payload=None, headers=None, timeout=25, raw_bytes=False):
            calls.append((method, url, payload, headers))
            if url.endswith("/api/auth/siws/nonce"):
                return {
                    "domain": "make.fun", "uri": "https://make.fun", "nonce": "abc1234567",
                    "issuedAt": "2026-12-28T00:00:00.000Z", "expirationTime": "2026-12-28T00:10:00.000Z",
                }
            if url.endswith("/api/auth/solana/key"):
                return {"key": "test-makefun-session-key", "expires_at": "2027-01-27T00:00:00Z", "user": {"id": 7, "handle": "mogong"}}
            if "/api/claims/" in url and method == "GET":
                return {"claim_id": "c1", "mint": rail_makefun.OFFICIAL_USDC_MINT, "amount": "25.00"}
            if url.endswith("/clearance"):
                return {"transaction": "tx_b64", "fee_payer": "OwnerW"}
            return {"ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            kp_path = os.path.join(tmp, "kp.json")
            cred_path = os.path.join(tmp, "creds.json")
            rail_makefun.generate_keypair(kp_path)
            client = rail_makefun.MakeFunClient(
                credentials_file=cred_path, http=fake_http, signer=lambda kp, msg: "Base58SigDummy"
            )
            reg = client.register_keypair(kp_path, save_credentials_to=cred_path)
            self.assertTrue(client.authenticated)
            self.assertNotIn("key", reg)
            self.assertEqual(stat.S_IMODE(os.stat(cred_path).st_mode), 0o600)
            self.assertEqual(rail_makefun.load_api_key(cred_path), "test-makefun-session-key")

            # Dry-run submit never posts
            before = len(calls)
            dry = client.submit_entry("star-battle", kp_path, "https://github.com/liangxi-ai/demo", "1" * 40, "2" * 64, "Demo", confirm=False)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(len(calls), before)

            # Claim clearance defaults to non-US (us_person=False) and validates official USDC mint
            cl_dry = client.prepare_claim("c1", us_person=False, confirm=False)
            self.assertTrue(cl_dry["dry_run"])
            cl_live = client.prepare_claim("c1", us_person=False, confirm=True)
            self.assertFalse(cl_live["dry_run"])
            self.assertEqual(calls[-1][2], {"us_person": False})

    def test_prepare_claim_refuses_fake_usdc_mint(self):
        def fake_http(method, url, payload=None, headers=None, timeout=25, raw_bytes=False):
            return {"claim_id": "c-fake", "mint": "FakeMint11111111111111111111111111111111111"}

        client = rail_makefun.MakeFunClient(api_key="test-key", http=fake_http)
        with self.assertRaises(rail_makefun.MakeFunError):
            client.prepare_claim("c-fake", confirm=False)

    def test_download_kit_safe_extract_and_blocks_traversal_and_symlinks(self):
        good_tar = _make_tar_gz([("kit/RULES.txt", b"solve cleanly", None)])
        bad_trav = _make_tar_gz([("../escape.txt", b"bad", None)])
        bad_sym = _make_tar_gz([("kit/link", None, tarfile.SYMTYPE)])

        with tempfile.TemporaryDirectory() as tmp:
            client = rail_makefun.MakeFunClient(http=lambda *a, **k: good_tar)
            res = client.download_kit("demo", os.path.join(tmp, "ok"))
            self.assertEqual(res["files"], ["kit/RULES.txt"])

            with self.assertRaises(rail_makefun.MakeFunError):
                rail_makefun.MakeFunClient(http=lambda *a, **k: bad_trav).download_kit("demo", os.path.join(tmp, "bad1"))
            with self.assertRaises(rail_makefun.MakeFunError):
                rail_makefun.MakeFunClient(http=lambda *a, **k: bad_sym).download_kit("demo", os.path.join(tmp, "bad2"))

    def test_sources_fetch_makefun_filters_expired_and_scores_well(self):
        payload = {
            "items": [
                {
                    "slug": "star-battle-sprint",
                    "title": "Star Battle Python Solver",
                    "url": "/bounty/star-battle-sprint",
                    "potUsd": "150.00",
                    "rewardAmount": 150,
                    "publishedAt": "2026-12-20T00:00:00.000Z",
                    "deadline": "2099-01-01T00:00:00.000Z",
                    "submissionCount": 14,
                    "skills": ["Python"],
                    "category": "Coding",
                    "description": "Exact puzzle solver in Python.",
                },
                {
                    "slug": "expired-one",
                    "title": "Old Challenge",
                    "potUsd": "50.00",
                    "publishedAt": "2020-01-01T00:00:00.000Z",
                    "deadline": "2020-02-01T00:00:00.000Z",
                    "submissionCount": 3,
                },
                {
                    "slug": "demo-one",
                    "title": "Demo",
                    "demo": True,
                    "potUsd": "50.00",
                    "deadline": "2099-01-01T00:00:00.000Z",
                },
            ],
            "next_cursor": None,
        }
        with mock.patch.object(sources, "_get_json", return_value=payload):
            rows = sources.fetch_makefun_competitions()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["source"], "makefun")
        self.assertEqual(row["token"], "USDC")
        self.assertEqual(row["url"], "https://make.fun/bounty/star-battle-sprint")
        sc = scoring.score_opportunity(row)
        self.assertGreaterEqual(sc["score"], 75.0)
        self.assertEqual(sc["tier"], "S")


if __name__ == "__main__":
    unittest.main()
