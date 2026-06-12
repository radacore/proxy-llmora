"""
billing.py — Logika perhitungan harga "LLM Proxy Donate System" (FASE B).

Modul ini berisi FUNGSI MURNI (pure functions) tanpa akses database/jaringan,
sehingga mudah diuji langsung terhadap contoh numerik di dokumen spesifikasi
"LLM Proxy Donate System".

Model bisnis (ringkas):
  - Paket harian: Basic Rp15.000/hari, Pro Rp45.000/hari, durasi 24 jam/hari.
  - Token unlimited dari sisi customer; penegakan lewat durasi waktu aktif.
  - Upgrade Basic->Pro: sisa nilai Basic jadi kredit, lalu bayar selisih +
    biaya upgrade 15% + biaya admin.
  - Promo: hanya memotong HARGA PAKET, tidak menyentuh biaya admin.

CATATAN PEMBULATAN (penting):
  Spesifikasi PDF tidak konsisten soal pembulatan:
    - Contoh numerik (hal. 7): porsi paket dibulatkan DULU (8.337,5 -> 8.400),
      lalu biaya admin ditambahkan TERPISAH.
    - Pseudocode (hal. 9): membulatkan total TERMASUK admin.
  Kami mengikuti CONTOH NUMERIK karena itu nilai eksak yang diverifikasi dan
  konsisten dengan prinsip "biaya admin dihitung terpisah, tidak ikut diskon".
  Jadi: round_payment() diterapkan ke porsi PAKET/UPGRADE saja, biaya admin
  ditambahkan setelahnya tanpa ikut dibulatkan.

  Pembulatan: ke kelipatan Rp100 KE ATAS (ceil), sesuai contoh 8.337,5 -> 8.400.
"""

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# ── Konstanta paket ──────────────────────────────────────────────────────
BASIC_PRICE_PER_DAY = 15000
PRO_PRICE_PER_DAY = 45000
HOURS_PER_DAY = 24
UPGRADE_FEE_RATE = 0.15          # biaya upgrade 15% dari selisih setelah diskon
ROUND_TO = 100                    # pembulatan ke kelipatan Rp100

BASIC_HOURLY = BASIC_PRICE_PER_DAY / HOURS_PER_DAY
PRO_HOURLY = PRO_PRICE_PER_DAY / HOURS_PER_DAY


# ── Spesifikasi promo (duck-typed; nanti dipetakan dari model DB Promo) ───
@dataclass
class PromoSpec:
    """Representasi promo untuk evaluasi. Dipetakan dari model Promo di DB.

    discount_type:
      - "percentage"      -> potong base_price sebesar discount_value persen
      - "nominal"         -> potong base_price sebesar discount_value rupiah
      - "bonus_duration"  -> harga tetap, durasi += discount_value (JAM)
      - "bonus_benefit"   -> harga & durasi tetap (benefit non-harga)
    eligible_package: "basic" | "pro" | "all"
    promo_type: "friday" | "random" | "manual" | "event"
    day_of_week: nama hari (mis. "Friday") untuk promo harian; None = abaikan.
    """
    discount_type: str
    discount_value: float
    eligible_package: str = "all"
    promo_type: str = "manual"
    day_of_week: Optional[str] = None
    start_at: Optional[datetime] = None
    end_at: Optional[datetime] = None
    usage_limit: Optional[int] = None
    used_count: int = 0
    is_active: bool = True


@dataclass
class PromoResult:
    price: float
    duration_hours: float
    applied: bool
    reason: str = ""


@dataclass
class CheckoutResult:
    package_price: float
    admin_fee: float
    total_payment: float
    duration_hours: float
    promo_applied: bool


@dataclass
class UpgradeResult:
    payment: float
    admin_fee: float
    diff: float
    upgrade_fee: float
    pro_duration_hours: float
    remaining_basic_value: float
    promo_applied: bool
    note: str = ""


# ── Helper ────────────────────────────────────────────────────────────────
def round_payment(amount: float) -> int:
    """Bulatkan ke kelipatan Rp100 KE ATAS (ceil).

    Contoh PDF: 8.337,5 -> 8.400.
    Nilai <= 0 dikembalikan sebagai 0.
    """
    if amount <= 0:
        return 0
    return int(math.ceil(amount / ROUND_TO) * ROUND_TO)


def hours_between(start: datetime, now: datetime) -> float:
    """Jumlah jam (float) dari start ke now. Negatif di-clamp ke 0."""
    delta = (now - start).total_seconds() / 3600.0
    return max(delta, 0.0)


def _promo_eligible(promo: Optional[PromoSpec], package_tier: str, now: Optional[datetime]) -> tuple[bool, str]:
    """Cek apakah promo berlaku untuk konteks checkout ini."""
    if promo is None:
        return False, "no_promo"
    if not promo.is_active:
        return False, "inactive"

    tier = (package_tier or "").lower()
    elig = (promo.eligible_package or "all").lower()
    if elig != "all" and elig != tier:
        return False, "package_not_eligible"

    if promo.usage_limit is not None and promo.used_count >= promo.usage_limit:
        return False, "usage_limit_reached"

    # Window waktu (kalau now diberikan)
    if now is not None:
        if promo.start_at is not None and now < promo.start_at:
            return False, "before_start"
        if promo.end_at is not None and now > promo.end_at:
            return False, "after_end"
        if promo.day_of_week:
            if now.strftime("%A").lower() != promo.day_of_week.strip().lower():
                return False, "day_mismatch"

    return True, "eligible"


# ── Promo engine ────────────────────────────────────────────────────────
def apply_promo_if_eligible(
    base_price: float,
    duration_hours: float,
    package_tier: str,
    promo: Optional[PromoSpec],
    now: Optional[datetime] = None,
) -> PromoResult:
    """Terapkan promo ke HARGA PAKET (bukan admin fee).

    Return PromoResult dengan harga & durasi akhir. Kalau tidak eligible,
    kembalikan harga & durasi apa adanya (applied=False).
    """
    ok, reason = _promo_eligible(promo, package_tier, now)
    if not ok or promo is None:
        return PromoResult(price=base_price, duration_hours=duration_hours, applied=False, reason=reason)

    dtype = (promo.discount_type or "").lower()
    price = base_price
    dur = duration_hours

    if dtype == "percentage":
        price = base_price - (base_price * promo.discount_value / 100.0)
    elif dtype == "nominal":
        price = base_price - promo.discount_value
    elif dtype == "bonus_duration":
        dur = duration_hours + promo.discount_value   # discount_value dalam JAM
    elif dtype == "bonus_benefit":
        pass  # harga & durasi tidak berubah
    else:
        return PromoResult(price=base_price, duration_hours=duration_hours, applied=False, reason="unknown_discount_type")

    price = max(price, 0.0)
    return PromoResult(price=price, duration_hours=dur, applied=True, reason="applied")


# ── Checkout paket baru ───────────────────────────────────────────────────
def calculate_checkout(
    price_per_day: float,
    days: int,
    package_tier: str,
    admin_fee: float,
    promo: Optional[PromoSpec] = None,
    now: Optional[datetime] = None,
) -> CheckoutResult:
    """Hitung total checkout paket baru.

    total = round(harga_paket_setelah_diskon) + admin_fee
    Biaya admin TIDAK ikut diskon dan TIDAK ikut dibulatkan.
    """
    if days < 1:
        raise ValueError("days minimal 1")

    base_price = price_per_day * days
    duration_hours = days * HOURS_PER_DAY

    pr = apply_promo_if_eligible(base_price, duration_hours, package_tier, promo, now)
    package_price = round_payment(pr.price)
    total = package_price + admin_fee

    return CheckoutResult(
        package_price=package_price,
        admin_fee=admin_fee,
        total_payment=total,
        duration_hours=pr.duration_hours,
        promo_applied=pr.applied,
    )


# ── Upgrade Basic -> Pro (prorate) ────────────────────────────────────────
def calculate_upgrade_basic_to_pro(
    basic_days: int,
    basic_active_at: datetime,
    pro_days: int,
    admin_fee: float,
    now: datetime,
    promo: Optional[PromoSpec] = None,
    basic_price_per_day: float = BASIC_PRICE_PER_DAY,
    pro_price_per_day: float = PRO_PRICE_PER_DAY,
) -> UpgradeResult:
    """Hitung biaya upgrade Basic->Pro dengan prorate sisa nilai Basic.

    Urutan (sesuai PDF hal. 6):
      1. Promo diterapkan DULU ke harga Pro target.
      2. Kurangi sisa nilai Basic (kredit).
      3. Biaya upgrade 15% dihitung dari selisih SETELAH diskon.
      4. Tambahkan biaya admin (terpisah, tidak ikut diskon/bulat).

    basic_price_per_day / pro_price_per_day: harga dari DB (fallback ke
    constant jika tidak diberikan, agar backward-compatible).
    """
    if pro_days < 1:
        raise ValueError("pro_days minimal 1")

    basic_hourly = basic_price_per_day / HOURS_PER_DAY
    pro_hourly = pro_price_per_day / HOURS_PER_DAY

    total_basic_hours = basic_days * HOURS_PER_DAY
    used_hours = hours_between(basic_active_at, now)
    remaining_hours = max(total_basic_hours - used_hours, 0.0)
    remaining_basic_value = remaining_hours * basic_hourly

    pro_normal = pro_price_per_day * pro_days
    pr = apply_promo_if_eligible(pro_normal, pro_days * HOURS_PER_DAY, "pro", promo, now)
    pro_target_price = pr.price

    diff = pro_target_price - remaining_basic_value

    if diff <= 0:
        # Sisa nilai Basic cukup -> konversi jadi durasi Pro, hanya bayar admin.
        converted_pro_hours = remaining_basic_value / pro_hourly
        return UpgradeResult(
            payment=admin_fee,
            admin_fee=admin_fee,
            diff=diff,
            upgrade_fee=0.0,
            pro_duration_hours=converted_pro_hours,
            remaining_basic_value=remaining_basic_value,
            promo_applied=pr.applied,
            note="Saldo Basic cukup, hanya bayar admin jika transaksi tetap diperlukan",
        )

    upgrade_fee = diff * UPGRADE_FEE_RATE
    package_payment = round_payment(diff + upgrade_fee)
    payment = package_payment + admin_fee

    return UpgradeResult(
        payment=payment,
        admin_fee=admin_fee,
        diff=diff,
        upgrade_fee=upgrade_fee,
        pro_duration_hours=pr.duration_hours,
        remaining_basic_value=remaining_basic_value,
        promo_applied=pr.applied,
        note="",
    )
