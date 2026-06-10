"""
test_donate_service.py — Integration test service layer donate terhadap DB nyata
(PostgreSQL (llmora_test)). Menyambungkan billing.py ke model DonatePackage/Promo/PackageOrder.

Jalankan: python -m unittest test_donate_service -v
"""

import os
os.environ.setdefault("ADMIN_FEE", "2500")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost:5432/llmora_test")

import asyncio
import unittest
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

import database
from database import Base
from models import User, DonatePackage, Promo, PackageOrder, _utcnow
import services


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class DonateServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("postgresql+asyncpg://localhost:5432/llmora_test")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            await services.seed_default_donate_packages(db)
            db.add(User(telegram_id=111, telegram_username="user1"))
            await db.commit()
        async with self.Session() as db:
            u = (await db.execute(services.select(User).where(User.telegram_id == 111))).scalar_one()
            self.uid = u.id

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_seed_packages(self):
        async with self.Session() as db:
            basic = await services.get_donate_package("basic", db)
            pro = await services.get_donate_package("pro", db)
        assert basic is not None
        assert pro is not None
        self.assertEqual(basic.price_per_day, 15000)
        self.assertEqual(pro.price_per_day, 45000)

    async def test_quote_checkout_basic_3_hari(self):
        async with self.Session() as db:
            q = await services.quote_checkout("basic", 3, "", db)
        self.assertTrue(q["success"])
        self.assertEqual(q["package_price"], 45000)
        self.assertEqual(q["admin_fee"], 2500)
        self.assertEqual(q["total_payment"], 47500)
        self.assertEqual(q["duration_hours"], 72)
        self.assertFalse(q["promo_applied"])

    async def test_quote_checkout_invalid_tier(self):
        async with self.Session() as db:
            q = await services.quote_checkout("enterprise", 1, "", db)
        self.assertFalse(q["success"])
        self.assertEqual(q["reason"], "invalid_package")

    async def test_quote_checkout_dengan_promo_persen(self):
        async with self.Session() as db:
            db.add(Promo(
                code="JUMAT20", name="Jumat Hemat", promo_type="manual",
                discount_type="percentage", discount_value=20, eligible_package="all",
            ))
            await db.commit()
            q = await services.quote_checkout("pro", 1, "JUMAT20", db)
        # Pro 1 hari 45.000 - 20% = 36.000 + admin 2.500
        self.assertEqual(q["package_price"], 36000)
        self.assertEqual(q["total_payment"], 38500)
        self.assertTrue(q["promo_applied"])

    async def _make_active_basic_order(self, days: int, hours_ago: float):
        async with self.Session() as db:
            active = _utcnow() - timedelta(hours=hours_ago)
            order = PackageOrder(
                user_id=self.uid, tier="basic", days=days,
                duration_hours=days * 24, status="active", active_at=active,
                expires_at=active + timedelta(hours=days * 24),
            )
            db.add(order)
            await db.commit()

    async def test_quote_upgrade_tanpa_promo(self):
        await self._make_active_basic_order(days=3, hours_ago=26)
        async with self.Session() as db:
            q = await services.quote_upgrade(self.uid, 1, "", db)
        self.assertTrue(q["success"])
        self.assertAlmostEqual(q["remaining_basic_value"], 28750.0, delta=1.0)
        self.assertAlmostEqual(q["diff"], 16250.0, delta=1.0)
        self.assertEqual(q["payment"], 18700 + 2500)

    async def test_quote_upgrade_dengan_promo_jumat(self):
        await self._make_active_basic_order(days=3, hours_ago=26)
        async with self.Session() as db:
            db.add(Promo(
                code="JUMAT20", name="Jumat", promo_type="manual",
                discount_type="percentage", discount_value=20, eligible_package="all",
            ))
            await db.commit()
            q = await services.quote_upgrade(self.uid, 1, "JUMAT20", db)
        # PDF hal. 7: total upgrade 8.400 + admin 2.500
        self.assertAlmostEqual(q["diff"], 7250.0, delta=1.0)
        self.assertEqual(q["payment"], 8400 + 2500)
        self.assertTrue(q["promo_applied"])

    async def test_quote_upgrade_tanpa_order_aktif(self):
        async with self.Session() as db:
            q = await services.quote_upgrade(self.uid, 1, "", db)
        self.assertFalse(q["success"])
        self.assertEqual(q["reason"], "no_active_order")

    async def test_quote_upgrade_order_pro_ditolak(self):
        async with self.Session() as db:
            active = _utcnow() - timedelta(hours=1)
            db.add(PackageOrder(
                user_id=self.uid, tier="pro", days=1, duration_hours=24,
                status="active", active_at=active, expires_at=active + timedelta(hours=24),
            ))
            await db.commit()
            q = await services.quote_upgrade(self.uid, 1, "", db)
        self.assertFalse(q["success"])
        self.assertEqual(q["reason"], "not_basic")

    async def test_create_promo_dan_quote(self):
        async with self.Session() as db:
            res = await services.create_promo("HEMAT10", "percentage", 10, db, eligible_package="all")
            self.assertTrue(res["success"])
            q = await services.quote_checkout("basic", 1, "HEMAT10", db)
        # Basic 1 hari 15.000 - 10% = 13.500 + admin 2.500
        self.assertEqual(q["package_price"], 13500)
        self.assertTrue(q["promo_applied"])

    async def test_create_promo_duplicate_ditolak(self):
        async with self.Session() as db:
            await services.create_promo("DUP", "nominal", 1000, db)
            res2 = await services.create_promo("DUP", "nominal", 2000, db)
        self.assertFalse(res2["success"])
        self.assertEqual(res2["reason"], "duplicate_code")

    async def test_create_promo_invalid_type(self):
        async with self.Session() as db:
            res = await services.create_promo("BAD", "halfoff", 50, db)
        self.assertFalse(res["success"])
        self.assertEqual(res["reason"], "invalid_discount_type")

    async def test_promo_toggle_off_menonaktifkan(self):
        async with self.Session() as db:
            await services.create_promo("TOGG", "percentage", 20, db)
            await services.set_promo_active("TOGG", False, db)
            q = await services.quote_checkout("pro", 1, "TOGG", db)
        # Promo nonaktif -> harga normal
        self.assertEqual(q["package_price"], 45000)
        self.assertFalse(q["promo_applied"])

    async def test_active_order_expired_diabaikan(self):
        async with self.Session() as db:
            active = _utcnow() - timedelta(hours=100)
            db.add(PackageOrder(
                user_id=self.uid, tier="basic", days=3, duration_hours=72,
                status="active", active_at=active, expires_at=active + timedelta(hours=72),
            ))
            await db.commit()
            order = await services.get_active_order(self.uid, db)
        self.assertIsNone(order)


if __name__ == "__main__":
    unittest.main()
