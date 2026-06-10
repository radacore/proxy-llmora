"""
test_billing.py — Uji fungsi murni billing terhadap contoh numerik PDF
"LLM Proxy Donate System". Jalankan: python -m unittest test_billing -v
"""

import unittest
from datetime import datetime, timedelta

from billing import (
    BASIC_PRICE_PER_DAY, PRO_PRICE_PER_DAY, BASIC_HOURLY, PRO_HOURLY,
    PromoSpec, round_payment, hours_between,
    apply_promo_if_eligible, calculate_checkout, calculate_upgrade_basic_to_pro,
)


class TestConstants(unittest.TestCase):
    def test_nilai_per_jam(self):
        self.assertEqual(BASIC_HOURLY, 625.0)
        self.assertEqual(PRO_HOURLY, 1875.0)


class TestRoundPayment(unittest.TestCase):
    def test_contoh_pdf_8337_5(self):
        # PDF hal. 7: 8.337,5 -> 8.400
        self.assertEqual(round_payment(8337.5), 8400)

    def test_kelipatan_pas_tidak_berubah(self):
        self.assertEqual(round_payment(8400), 8400)
        self.assertEqual(round_payment(15000), 15000)

    def test_ceil_ke_atas(self):
        self.assertEqual(round_payment(8401), 8500)
        self.assertEqual(round_payment(1), 100)

    def test_nol_atau_negatif(self):
        self.assertEqual(round_payment(0), 0)
        self.assertEqual(round_payment(-500), 0)


class TestCheckoutTanpaPromo(unittest.TestCase):
    def test_basic_3_hari(self):
        # PDF: Basic 3 hari = 3 x 15.000 = 45.000, durasi 72 jam
        r = calculate_checkout(BASIC_PRICE_PER_DAY, 3, "basic", admin_fee=2500)
        self.assertEqual(r.package_price, 45000)
        self.assertEqual(r.duration_hours, 72)
        self.assertEqual(r.admin_fee, 2500)
        self.assertEqual(r.total_payment, 47500)
        self.assertFalse(r.promo_applied)

    def test_pro_1_hari(self):
        r = calculate_checkout(PRO_PRICE_PER_DAY, 1, "pro", admin_fee=0)
        self.assertEqual(r.package_price, 45000)
        self.assertEqual(r.duration_hours, 24)
        self.assertEqual(r.total_payment, 45000)

    def test_days_invalid(self):
        with self.assertRaises(ValueError):
            calculate_checkout(BASIC_PRICE_PER_DAY, 0, "basic", admin_fee=0)


class TestPromoEngine(unittest.TestCase):
    def test_percentage_20(self):
        # Pro 1 hari, diskon 20% -> 45.000 - 9.000 = 36.000 (PDF hal. 7)
        promo = PromoSpec(discount_type="percentage", discount_value=20, eligible_package="all")
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertTrue(r.applied)
        self.assertEqual(r.price, 36000)
        self.assertEqual(r.duration_hours, 24)

    def test_nominal_5000(self):
        promo = PromoSpec(discount_type="nominal", discount_value=5000)
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertEqual(r.price, 40000)

    def test_bonus_duration_6_jam(self):
        # Beli 1 hari (24 jam) bonus 6 jam -> harga tetap, durasi 30 jam
        promo = PromoSpec(discount_type="bonus_duration", discount_value=6)
        r = apply_promo_if_eligible(15000, 24, "basic", promo)
        self.assertEqual(r.price, 15000)
        self.assertEqual(r.duration_hours, 30)

    def test_bonus_benefit_tidak_ubah_harga(self):
        promo = PromoSpec(discount_type="bonus_benefit", discount_value=0)
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertEqual(r.price, 45000)
        self.assertEqual(r.duration_hours, 24)

    def test_eligible_package_mismatch(self):
        # Promo khusus basic, dipakai di pro -> tidak berlaku
        promo = PromoSpec(discount_type="percentage", discount_value=20, eligible_package="basic")
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertFalse(r.applied)
        self.assertEqual(r.price, 45000)
        self.assertEqual(r.reason, "package_not_eligible")

    def test_inactive(self):
        promo = PromoSpec(discount_type="percentage", discount_value=20, is_active=False)
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertFalse(r.applied)

    def test_usage_limit_reached(self):
        promo = PromoSpec(discount_type="percentage", discount_value=20, usage_limit=10, used_count=10)
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertFalse(r.applied)
        self.assertEqual(r.reason, "usage_limit_reached")

    def test_day_of_week_friday_match(self):
        promo = PromoSpec(discount_type="percentage", discount_value=20, day_of_week="Friday")
        friday = datetime(2026, 6, 5, 10, 0)  # 5 Jun 2026 = Jumat
        r = apply_promo_if_eligible(45000, 24, "pro", promo, now=friday)
        self.assertTrue(r.applied)
        self.assertEqual(r.price, 36000)

    def test_day_of_week_friday_mismatch(self):
        promo = PromoSpec(discount_type="percentage", discount_value=20, day_of_week="Friday")
        monday = datetime(2026, 6, 8, 10, 0)  # 8 Jun 2026 = Senin
        r = apply_promo_if_eligible(45000, 24, "pro", promo, now=monday)
        self.assertFalse(r.applied)
        self.assertEqual(r.reason, "day_mismatch")

    def test_window_before_start(self):
        promo = PromoSpec(
            discount_type="nominal", discount_value=5000,
            start_at=datetime(2026, 6, 10), end_at=datetime(2026, 6, 12),
        )
        r = apply_promo_if_eligible(45000, 24, "pro", promo, now=datetime(2026, 6, 9))
        self.assertFalse(r.applied)
        self.assertEqual(r.reason, "before_start")

    def test_diskon_tidak_negatif(self):
        promo = PromoSpec(discount_type="nominal", discount_value=999999)
        r = apply_promo_if_eligible(45000, 24, "pro", promo)
        self.assertEqual(r.price, 0)


class TestUpgradeProrate(unittest.TestCase):
    """Contoh utama PDF hal. 4-7: Basic 3 hari, terpakai 26 jam, upgrade Pro 1 hari."""

    def setUp(self):
        self.active_at = datetime(2026, 6, 1, 0, 0)
        self.now = self.active_at + timedelta(hours=26)

    def test_sisa_nilai_basic(self):
        # Sisa durasi 72-26 = 46 jam; sisa nilai 46 x 625 = 28.750
        r = calculate_upgrade_basic_to_pro(
            basic_days=3, basic_active_at=self.active_at, pro_days=1,
            admin_fee=0, now=self.now,
        )
        self.assertEqual(r.remaining_basic_value, 28750.0)

    def test_upgrade_tanpa_promo(self):
        # Pro 1 hari = 45.000; selisih = 45.000 - 28.750 = 16.250
        # fee 15% = 2.437,5; total paket = 18.687,5 -> bulat 18.700
        r = calculate_upgrade_basic_to_pro(
            basic_days=3, basic_active_at=self.active_at, pro_days=1,
            admin_fee=2500, now=self.now,
        )
        self.assertEqual(r.diff, 16250.0)
        self.assertAlmostEqual(r.upgrade_fee, 2437.5)
        self.assertEqual(r.payment, 18700 + 2500)

    def test_upgrade_dengan_promo_jumat_20(self):
        # PDF hal. 7: Pro promo = 36.000; selisih = 36.000 - 28.750 = 7.250
        # fee 15% = 1.087,5; paket = 8.337,5 -> bulat 8.400; +admin
        promo = PromoSpec(discount_type="percentage", discount_value=20, eligible_package="all")
        r = calculate_upgrade_basic_to_pro(
            basic_days=3, basic_active_at=self.active_at, pro_days=1,
            admin_fee=2500, now=self.now, promo=promo,
        )
        self.assertEqual(r.diff, 7250.0)
        self.assertAlmostEqual(r.upgrade_fee, 1087.5)
        self.assertTrue(r.promo_applied)
        self.assertEqual(r.payment, 8400 + 2500)

    def test_saldo_basic_cukup(self):
        # Basic 4 hari (96 jam) baru terpakai 1 jam -> sisa 95 jam x 625 = 59.375.
        # Upgrade ke Pro 1 hari (45.000): sisa nilai > harga Pro -> diff <= 0,
        # hanya bayar admin, sisa dikonversi jadi durasi Pro.
        now = self.active_at + timedelta(hours=1)
        r = calculate_upgrade_basic_to_pro(
            basic_days=4, basic_active_at=self.active_at, pro_days=1,
            admin_fee=2500, now=now,
        )
        self.assertLessEqual(r.diff, 0)
        self.assertEqual(r.payment, 2500)
        self.assertEqual(r.upgrade_fee, 0.0)
        self.assertGreater(r.pro_duration_hours, 0)

    def test_promo_diterapkan_sebelum_kredit(self):
        # Verifikasi urutan: promo ke harga Pro DULU, baru kurangi sisa Basic.
        # Tanpa urutan ini, hasil diff akan berbeda.
        promo = PromoSpec(discount_type="nominal", discount_value=5000, eligible_package="pro")
        r = calculate_upgrade_basic_to_pro(
            basic_days=3, basic_active_at=self.active_at, pro_days=1,
            admin_fee=0, now=self.now, promo=promo,
        )
        # Pro 45.000 - 5.000 = 40.000; diff = 40.000 - 28.750 = 11.250
        self.assertEqual(r.diff, 11250.0)


if __name__ == "__main__":
    unittest.main()
