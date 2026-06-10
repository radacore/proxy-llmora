"""
test_admin_ratelimit.py - Regression guard rate-limit login admin.

Jalankan: python -m unittest test_admin_ratelimit -v
"""

import os
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "secret123")

os.environ.setdefault("DATABASE_URL_SYNC", "postgresql+psycopg://localhost:5432/llmora_test")

import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from database import Base
import models  # noqa: F401
import webhook


class AdminLoginRateLimitTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("postgresql+psycopg://localhost:5432/llmora_test")
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        self.original_sync_engine = webhook._sync_engine
        webhook._sync_engine = self.engine
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO admin_users (email, password_hash, is_active, created_at) "
                    "VALUES (:email, :ph, true, now())"
                ),
                {
                    "email": "admin@example.com",
                    "ph": webhook._hash_password("secret123"),
                },
            )
        self.client = TestClient(webhook.app)
        webhook._login_attempts.clear()
        webhook._login_lockout.clear()
        webhook._admin_sessions.clear()

    def tearDown(self):
        webhook._sync_engine = self.original_sync_engine
        self.engine.dispose()

    def _login(self, password: str, ip: str = "198.51.100.10"):
        return self.client.post(
            "/api/admin/login",
            json={"email": "admin@example.com", "password": password},
            headers={"X-Forwarded-For": ip},
        ).json()

    def test_enam_percobaan_gagal_diblokir_rate_limit(self):
        for _ in range(5):
            response = self._login("salah")
            self.assertFalse(response["success"])
            self.assertEqual(response["message"], "Email atau password salah")

        response = self._login("salah")

        self.assertFalse(response["success"])
        self.assertIn("Terlalu banyak percobaan", response["message"])
        self.assertNotEqual(response["message"], "Email atau password salah")

    def test_login_sukses_reset_counter_ip(self):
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
