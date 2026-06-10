"""
test_proxy_secret.py — Regression guard untuk auth shared-secret /api/proxy/*.

Membuktikan: saat PROXY_SHARED_SECRET diset, request tanpa header / dengan
secret salah ditolak; hanya secret benar yang lolos. Saat secret kosong,
gate FAIL-CLOSED (semua request ditolak).

Jalankan: python -m unittest test_proxy_secret -v
"""

import os
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")

import unittest
from unittest.mock import patch

import webhook


class _FakeReq:
    def __init__(self, secret=None):
        self.headers = {} if secret is None else {"X-Proxy-Secret": secret}


class ProxySecretGateTest(unittest.TestCase):
    def test_enforce_tolak_tanpa_header(self):
        with patch.object(webhook.config, "PROXY_SHARED_SECRET", "rahasia"):
            self.assertFalse(webhook._check_proxy_secret(_FakeReq()))

    def test_enforce_tolak_secret_salah(self):
        with patch.object(webhook.config, "PROXY_SHARED_SECRET", "rahasia"):
            self.assertFalse(webhook._check_proxy_secret(_FakeReq("salah")))

    def test_enforce_terima_secret_benar(self):
        with patch.object(webhook.config, "PROXY_SHARED_SECRET", "rahasia"):
            self.assertTrue(webhook._check_proxy_secret(_FakeReq("rahasia")))

    def test_fail_closed_saat_secret_kosong(self):
        with patch.object(webhook.config, "PROXY_SHARED_SECRET", ""):
            self.assertFalse(webhook._check_proxy_secret(_FakeReq()))

    def test_fail_closed_saat_secret_kosong_dengan_header(self):
        with patch.object(webhook.config, "PROXY_SHARED_SECRET", ""):
            self.assertFalse(webhook._check_proxy_secret(_FakeReq("")))


if __name__ == "__main__":
    unittest.main()
