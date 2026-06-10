"""
test_webhook_security.py — Regression guard untuk celah pemalsuan webhook.

Membuktikan: webhook pembayaran TIDAK menandai transaksi lunas kecuali gateway
(KlikQRIS) sendiri mengonfirmasi status PAID/SUCCESS. Payload eksternal hanya
pemicu, bukan sumber kebenaran.

Jalankan: python -m unittest test_webhook_security -v
"""

import os
os.environ.setdefault("ADMIN_FEE", "2500")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("DATABASE_URL_SYNC", "postgresql+psycopg://localhost:5432/llmora_test")

import hashlib
import hmac
import json
import unittest
from unittest.mock import patch
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from database import Base
from models import User, Transaction, PackageOrder
import webhook


class WebhookSecurityTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("postgresql+psycopg://localhost:5432/llmora_test")
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        self.original_sync_engine = webhook._sync_engine
        webhook._sync_engine = self.engine
        with Session(self.engine) as s:
            s.add(User(telegram_id=1))
            s.flush()
            txn = Transaction(user_id=1, package_name="pro", amount=45000, gateway="klikqris")
            txn.gateway_ref = json.dumps({"order_id": "ORD1", "signature": ""})
            s.add(txn)
            s.flush()
            s.add(PackageOrder(
                user_id=1, tier="pro", days=1, duration_hours=24,
                transaction_id=txn.id, status="pending",
            ))
            s.commit()
            self.txn_id = txn.id
        self.client = TestClient(webhook.app)
        self.secret = "test-webhook-secret"
        self._secret_patch = patch.object(
            webhook.config, "KLIKQRIS_WEBHOOK_SECRET", self.secret
        )
        self._secret_patch.start()

    def _signed(self, payload: dict) -> dict:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        sig = hmac.new(self.secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        return {**payload, "signature": sig}

    def tearDown(self):
        self._secret_patch.stop()
        webhook._sync_engine = self.original_sync_engine
        self.engine.dispose()

    def _txn_status(self) -> str:
        with self.engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM transactions WHERE id=:i"), {"i": self.txn_id}
            ).scalar()
        assert status is not None
        return status

    async def _gateway_paid(self, order_id):
        return {"success": True, "data": {"status": "PAID"}}

    async def _gateway_pending(self, order_id):
        return {"success": True, "data": {"status": "PENDING"}}

    async def _gateway_unreachable(self, order_id):
        return {"success": False, "error": "timeout"}

    def test_forged_webhook_tanpa_konfirmasi_gateway_ditolak(self):
        # Penyerang kirim status=PAID dengan signature valid,
        # tapi gateway bilang PENDING -> harus ditolak.
        with patch("services._klikqris_status", self._gateway_pending):
            resp = self.client.post("/webhook/payment", json=self._signed({
                "order_id": "ORD1", "status": "PAID",
            }))
        self.assertEqual(resp.json()["status"], "ignored")
        self.assertEqual(self._txn_status(), "pending")

    def test_signature_invalid_ditolak(self):
        with patch("services._klikqris_status", self._gateway_paid):
            resp = self.client.post("/webhook/payment", json={
                "order_id": "ORD1", "status": "PAID", "signature": "x",
            })
        self.assertEqual(resp.json()["status"], "error")
        self.assertEqual(self._txn_status(), "pending")

    def test_secret_kosong_fail_closed(self):
        with patch.object(webhook.config, "KLIKQRIS_WEBHOOK_SECRET", ""):
            with patch("services._klikqris_status", self._gateway_paid):
                resp = self.client.post("/webhook/payment", json=self._signed({
                    "order_id": "ORD1", "status": "PAID",
                }))
        self.assertEqual(resp.json()["status"], "error")
        self.assertEqual(self._txn_status(), "pending")

    def test_gateway_unreachable_tidak_menandai_lunas(self):
        with patch("services._klikqris_status", self._gateway_unreachable):
            resp = self.client.post("/webhook/payment", json=self._signed({
                "order_id": "ORD1", "status": "PAID",
            }))
        self.assertEqual(resp.json()["status"], "ignored")
        self.assertEqual(self._txn_status(), "pending")

    def test_gateway_konfirmasi_paid_diproses(self):
        with patch("services._klikqris_status", self._gateway_paid):
            resp = self.client.post("/webhook/payment", json=self._signed({
                "order_id": "ORD1", "status": "PAID", "payment_date": "2026-06-08",
            }))
        self.assertEqual(resp.json()["status"], "ok")
        self.assertEqual(self._txn_status(), "paid")

    def test_missing_order_id_ditolak(self):
        resp = self.client.post("/webhook/payment", json=self._signed({"status": "PAID"}))
        self.assertEqual(resp.json()["status"], "error")


if __name__ == "__main__":
    unittest.main()
