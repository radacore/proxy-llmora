"""
test_admin_auth.py — Test keamanan admin auth: scrypt hashing (salt), verifikasi
hash legacy SHA-256, dan expiry session token.

Jalankan: python -m unittest test_admin_auth -v
"""

import os
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")

import hashlib
import time
import unittest

import webhook


class PasswordHashTest(unittest.TestCase):
    def test_hash_format_scrypt(self):
        h = webhook._hash_password("rahasia123")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertEqual(len(h.split("$")), 3)

    def test_salt_unik_per_hash(self):
        self.assertNotEqual(
            webhook._hash_password("sama"), webhook._hash_password("sama")
        )

    def test_verify_scrypt_benar(self):
        h = webhook._hash_password("p@ssw0rd")
        self.assertTrue(webhook._verify_password("p@ssw0rd", h))
        self.assertFalse(webhook._verify_password("salah", h))

    def test_verify_legacy_sha256(self):
        legacy = hashlib.sha256("oldpass".encode()).hexdigest()
        self.assertTrue(webhook._verify_password("oldpass", legacy))
        self.assertFalse(webhook._verify_password("wrong", legacy))

    def test_is_legacy_hash(self):
        legacy = hashlib.sha256("x".encode()).hexdigest()
        self.assertTrue(webhook._is_legacy_hash(legacy))
        self.assertFalse(webhook._is_legacy_hash(webhook._hash_password("x")))


class SessionExpiryTest(unittest.TestCase):
    def setUp(self):
        webhook._admin_sessions.clear()

    def test_new_session_valid(self):
        token = webhook._new_admin_session("admin@example.com")
        self.assertTrue(webhook._admin_session_valid(token))

    def test_unknown_token_invalid(self):
        self.assertFalse(webhook._admin_session_valid("tidak-ada"))

    def test_expired_token_invalid_dan_dihapus(self):
        token = webhook._new_admin_session("admin@example.com")
        webhook._admin_sessions[token] = time.time() - 1
        self.assertFalse(webhook._admin_session_valid(token))
        self.assertNotIn(token, webhook._admin_sessions)


if __name__ == "__main__":
    unittest.main()
