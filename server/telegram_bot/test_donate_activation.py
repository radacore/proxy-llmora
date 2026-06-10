"""
test_donate_activation.py — Test aktivasi PackageOrder saat pembayaran lunas
(Fase D). Fokus: idempotensi, tutup order Basic lama saat upgrade, increment
promo, dan gate proxy authorize berbasis paket aktif.

Tidak menyentuh KlikQRIS (gateway dimock di luar scope test ini).
Jalankan: python -m unittest test_donate_activation -v
"""

import os
os.environ.setdefault("ADMIN_FEE", "2500")

import unittest
from datetime import timedelta

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select, create_engine, text

from database import Base
from models import User, Transaction, PackageOrder, Promo, _utcnow
import services


class ActivationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.url = "postgresql+asyncpg://localhost:5432/llmora_test"
        self.engine = create_async_engine(self.url)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add(User(telegram_id=1, telegram_username="u"))
            await db.commit()
            self.uid = (await db.execute(select(User))).scalar_one().id

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _mk_txn_order(self, tier, days, dur_hours, is_upgrade=False, promo_id=None):
        async with self.Session() as db:
            txn = Transaction(user_id=self.uid, package_name=tier, amount=1000, gateway="klikqris")
            db.add(txn)
            await db.commit()
            await db.refresh(txn)
            order = PackageOrder(
                user_id=self.uid, tier=tier, days=days, duration_hours=dur_hours,
                transaction_id=txn.id, status="pending", is_upgrade=is_upgrade, promo_id=promo_id,
            )
            db.add(order)
            await db.commit()
            return txn.id, order.id

    async def test_activate_sets_active_and_expiry(self):
        tid, oid = await self._mk_txn_order("basic", 3, 72)
        async with self.Session() as db:
            ok = await services.activate_package_order_by_txn(tid, db)
        self.assertTrue(ok)
        async with self.Session() as db:
            o = (await db.execute(select(PackageOrder).where(PackageOrder.id == oid))).scalar_one()
        self.assertEqual(o.status, "active")
        self.assertIsNotNone(o.active_at)
        self.assertIsNotNone(o.expires_at)
        assert o.active_at is not None
        assert o.expires_at is not None
        delta_h = (o.expires_at - o.active_at).total_seconds() / 3600
        self.assertAlmostEqual(delta_h, 72, delta=0.1)

    async def test_activate_idempotent(self):
        tid, oid = await self._mk_txn_order("basic", 1, 24)
        async with self.Session() as db:
            await services.activate_package_order_by_txn(tid, db)
        async with self.Session() as db:
            first = (await db.execute(select(PackageOrder).where(PackageOrder.id == oid))).scalar_one()
            first_active_at = first.active_at
        async with self.Session() as db:
            ok2 = await services.activate_package_order_by_txn(tid, db)
        self.assertTrue(ok2)
        async with self.Session() as db:
            again = (await db.execute(select(PackageOrder).where(PackageOrder.id == oid))).scalar_one()
        self.assertEqual(again.active_at, first_active_at)

    async def test_upgrade_menutup_basic_lama(self):
        # Basic aktif -> beli upgrade Pro -> aktivasi: Basic jadi 'upgraded'.
        async with self.Session() as db:
            active = _utcnow() - timedelta(hours=10)
            db.add(PackageOrder(
                user_id=self.uid, tier="basic", days=3, duration_hours=72,
                status="active", active_at=active, expires_at=active + timedelta(hours=72),
            ))
            await db.commit()
        tid, oid = await self._mk_txn_order("pro", 1, 24, is_upgrade=True)
        async with self.Session() as db:
            await services.activate_package_order_by_txn(tid, db)
        async with self.Session() as db:
            basics = (await db.execute(
                select(PackageOrder).where(PackageOrder.tier == "basic")
            )).scalars().all()
            pro = (await db.execute(select(PackageOrder).where(PackageOrder.id == oid))).scalar_one()
        self.assertEqual(basics[0].status, "upgraded")
        self.assertEqual(pro.status, "active")

    async def test_promo_used_count_increment(self):
        async with self.Session() as db:
            db.add(Promo(code="P1", discount_type="percentage", discount_value=20, used_count=5))
            await db.commit()
            pid = (await db.execute(select(Promo))).scalar_one().id
        tid, oid = await self._mk_txn_order("pro", 1, 24, promo_id=pid)
        async with self.Session() as db:
            await services.activate_package_order_by_txn(tid, db)
        async with self.Session() as db:
            promo = (await db.execute(select(Promo).where(Promo.id == pid))).scalar_one()
        self.assertEqual(promo.used_count, 6)

    async def test_activate_returns_false_when_no_order(self):
        async with self.Session() as db:
            txn = Transaction(user_id=self.uid, package_name="x", amount=1, gateway="klikqris")
            db.add(txn)
            await db.commit()
            await db.refresh(txn)
            ok = await services.activate_package_order_by_txn(txn.id, db)
        self.assertFalse(ok)


class SyncActivationTest(unittest.TestCase):
    """Versi sync (_activate_package_order_sync) yang dipakai webhook KlikQRIS."""

    def setUp(self):
        self.engine = create_engine("postgresql+psycopg://localhost:5432/llmora_test")
        Base.metadata.drop_all(self.engine)
        Base.metadata.create_all(self.engine)
        from models import User, Transaction, PackageOrder
        from sqlalchemy.orm import Session
        with Session(self.engine) as s:
            s.add(User(telegram_id=1))
            s.flush()
            txn = Transaction(user_id=1, package_name="pro", amount=1000, gateway="klikqris")
            s.add(txn)
            s.flush()
            self.tid = txn.id
            s.add(PackageOrder(
                user_id=1, tier="pro", days=1, duration_hours=24,
                transaction_id=self.tid, status="pending", is_upgrade=False,
            ))
            s.commit()

    def test_sync_activate(self):
        from webhook import _activate_package_order_sync
        with self.engine.begin() as conn:
            ok = _activate_package_order_sync(conn, self.tid)
            self.assertTrue(ok)
            row = conn.execute(text(
                "SELECT status, active_at, expires_at FROM package_orders WHERE transaction_id=:t"
            ), {"t": self.tid}).fetchone()
        assert row is not None
        self.assertEqual(row[0], "active")
        self.assertIsNotNone(row[1])
        self.assertIsNotNone(row[2])

    def test_sync_activate_idempotent(self):
        from webhook import _activate_package_order_sync
        with self.engine.begin() as conn:
            _activate_package_order_sync(conn, self.tid)
        with self.engine.begin() as conn:
            ok = _activate_package_order_sync(conn, self.tid)
        self.assertTrue(ok)

    def test_sync_no_order_returns_false(self):
        from webhook import _activate_package_order_sync
        from models import Transaction
        from sqlalchemy.orm import Session
        with Session(self.engine) as s:
            txn2 = Transaction(user_id=1, package_name="x", amount=1, gateway="klikqris")
            s.add(txn2)
            s.flush()
            tid2 = txn2.id
            s.commit()
        with self.engine.begin() as conn:
            ok = _activate_package_order_sync(conn, tid2)
        self.assertFalse(ok)

    def test_authorize_gate_query_membaca_paket_aktif(self):
        from webhook import _activate_package_order_sync
        with self.engine.begin() as conn:
            _activate_package_order_sync(conn, self.tid)
            row = conn.execute(text(
                "SELECT id, tier, "
                "CAST(EXTRACT(EPOCH FROM (expires_at - now())) AS INTEGER) AS remaining "
                "FROM package_orders WHERE user_id=1 AND status='active' "
                "AND expires_at > now() ORDER BY id DESC LIMIT 1"
            )).fetchone()
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row[1], "pro")
        self.assertGreater(row[2], 0)

    def test_authorize_gate_abaikan_expired(self):
        with self.engine.begin() as conn:
            conn.execute(text(
                "UPDATE package_orders SET status='active', active_at=now() - interval '50 hours', "
                "expires_at=now() - interval '26 hours' WHERE transaction_id=:t"
            ), {"t": self.tid})
            row = conn.execute(text(
                "SELECT id FROM package_orders WHERE user_id=1 AND status='active' "
                "AND expires_at > now() ORDER BY id DESC LIMIT 1"
            )).fetchone()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
