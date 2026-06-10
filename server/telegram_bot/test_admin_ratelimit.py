"""
test_admin_ratelimit.py - Regression guard rate-limit login admin.

Jalankan: python -m unittest test_admin_ratelimit -v
"""

import os
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "secret123")

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import webhook


class AdminLoginRateLimitTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webhook.app)
        self.auth_data = {
            "email": "admin@example.com",
            "password_hash": webhook._hash_password("secret123"),
        }
        webhook._login_attempts.clear()
        webhook._login_lockout.clear()
        webhook._admin_sessions.clear()

    def _login(self, password: str, ip: str = "198.51.100.10"):
        return self.client.post(
            "/api/admin/login",
            json={"email": "admin@example.com", "password": password},
            headers={"X-Forwarded-For": ip},
        ).json()

    def test_enam_percobaan_gagal_diblokir_rate_limit(self):
        with patch.object(webhook, "_load_admin_auth", return_value=self.auth_data):
            for _ in range(5):
                response = self._login("salah")
                self.assertFalse(response["success"])
                self.assertEqual(response["message"], "Email atau password salah")

            response = self._login("salah")

        self.assertFalse(response["success"])
        self.assertIn("Terlalu banyak percobaan", response["message"])
        self.assertNotEqual(response["message"], "Email atau password salah")

    def test_login_sukses_reset_counter_ip(self):
        with patch.object(webhook, "_load_admin_auth", return_value=self.auth_data):
            for _ in range(4):
                response = self._login("salah", ip="203.0.113.20")
                self.assertFalse(response["success"])
                self.assertEqual(response["message"], "Email atau password salah")

            response = self._login("secret123", ip="203.0.113.20")
            self.assertTrue(response["success"])

            response = self._login("salah", ip="203.0.113.20")

        self.assertFalse(response["success"])
        self.assertEqual(response["message"], "Email atau password salah")


if __name__ == "__main__":
    unittest.main()
