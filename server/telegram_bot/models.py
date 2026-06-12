import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean, String, Integer, Float, DateTime, Text, ForeignKey, Enum as SAEnum,
    UniqueConstraint, JSON,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base

TZ = timezone.utc


def _utcnow():
    return datetime.now(TZ).replace(tzinfo=None)


def _uuid():
    return uuid.uuid4().hex


# ── User ──────────────────────────────────────────────────────────────
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(Integer, unique=True, nullable=False, index=True)
    telegram_username: Mapped[Optional[str]] = mapped_column(String(128), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    free_booster_remaining: Mapped[int] = mapped_column(Integer, default=1)

    # License key — 1 per user, generated after payment
    license_key: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True, default=None)
    license_is_active: Mapped[bool] = mapped_column(Boolean, default=False)

    # API key — used for proxy auth
    api_key: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True, default=None)

    # Rate limiting (requests per minute)
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, default=10)

    # Device reset tracking (max 2x per week)
    device_reset_count: Mapped[int] = mapped_column(Integer, default=0)
    device_reset_week: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_login: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    devices = relationship("Device", back_populates="user", cascade="all, delete-orphan")
    usage_sessions = relationship("UsageSession", back_populates="user", cascade="all, delete-orphan")
    boosters = relationship("Booster", back_populates="user", cascade="all, delete-orphan")
    transactions = relationship("Transaction", back_populates="user", cascade="all, delete-orphan")


# ── Device (HWID) ──────────────────────────────────────────────────────
class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (UniqueConstraint("user_id", "hwid_hash", name="uq_user_device"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    hwid_hash: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    label: Mapped[Optional[str]] = mapped_column(String(64), default="")
    last_seen: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    user = relationship("User", back_populates="devices")


# ── Usage Session ──────────────────────────────────────────────────────
class UsageSession(Base):
    __tablename__ = "usage_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_number: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_limit_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    user = relationship("User", back_populates="usage_sessions")


# ── Limit Config (tiered duration) ─────────────────────────────────────
class LimitConfig(Base):
    __tablename__ = "limit_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tier_label: Mapped[str] = mapped_column(String(32), default="")
    session_from: Mapped[int] = mapped_column(Integer, default=1)
    session_to: Mapped[int] = mapped_column(Integer, default=1)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    token_limit_pct: Mapped[float] = mapped_column(Float, default=100.0)


# ── Booster ────────────────────────────────────────────────────────────
class Booster(Base):
    __tablename__ = "boosters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    booster_type: Mapped[str] = mapped_column(String(32), default="satuan")
    status: Mapped[str] = mapped_column(String(32), default="active")
    activated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    user = relationship("User", back_populates="boosters")


class BoosterPackage(Base):
    __tablename__ = "booster_packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[Optional[str]] = mapped_column(Text, default="")
    price: Mapped[float] = mapped_column(Float, default=0)
    type: Mapped[str] = mapped_column(String(32), default="satuan")
    duration_days: Mapped[int] = mapped_column(Integer, default=0)
    token_bonus_pct: Mapped[float] = mapped_column(Float, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class BoosterConfig(Base):
    __tablename__ = "booster_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    value: Mapped[str] = mapped_column(String(256), default="")

    @classmethod
    def get_defaults(cls) -> dict:
        return {"free_booster_count": "1"}


# ── Transaction ────────────────────────────────────────────────────────
class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    reference: Mapped[str] = mapped_column(String(64), unique=True, default=_uuid)
    package_name: Mapped[str] = mapped_column(String(64), default="")
    amount: Mapped[float] = mapped_column(Float, default=0)
    gateway: Mapped[str] = mapped_column(String(32), default="")
    gateway_ref: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    user = relationship("User", back_populates="transactions")


# ── Model Registry ─────────────────────────────────────────────────────
class AIModel(Base):
    __tablename__ = "models"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    upstream_id: Mapped[str] = mapped_column(String(256), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ── Fuel Account (upstream Gmail untuk Zenmux) ────────────────────────
class FuelAccount(Base):
    __tablename__ = "fuel_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(512), nullable=False)  # Fernet ciphertext (crypto_util.encrypt_secret)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_quota_check: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    quota_remaining: Mapped[Optional[str]] = mapped_column(String(64), default="unknown")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ── Proxy Config (per-user localhost) ──────────────────────────────────
class UserProxyConfig(Base):
    __tablename__ = "user_proxy_config"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_proxy"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    host: Mapped[str] = mapped_column(String(64), default="127.0.0.1")
    port: Mapped[int] = mapped_column(Integer, default=8000)
    endpoint: Mapped[str] = mapped_column(String(256), default="")


# ── Donate Package (Basic/Pro harian) ──────────────────────────────────
class DonatePackage(Base):
    __tablename__ = "donate_packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tier: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), default="")
    price_per_day: Mapped[float] = mapped_column(Float, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ── Promo ───────────────────────────────────────────────────────────────
class Promo(Base):
    __tablename__ = "promos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    promo_type: Mapped[str] = mapped_column(String(32), default="manual")
    discount_type: Mapped[str] = mapped_column(String(32), default="percentage")
    discount_value: Mapped[float] = mapped_column(Float, default=0)
    eligible_package: Mapped[str] = mapped_column(String(32), default="all")
    day_of_week: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    start_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    end_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    usage_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


# ── Package Order (paket aktif user; dasar prorate & enforcement) ───────
class PackageOrder(Base):
    __tablename__ = "package_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    tier: Mapped[str] = mapped_column(String(32), nullable=False)
    days: Mapped[int] = mapped_column(Integer, default=1)
    duration_hours: Mapped[float] = mapped_column(Float, default=24)

    package_price: Mapped[float] = mapped_column(Float, default=0)
    admin_fee: Mapped[float] = mapped_column(Float, default=0)
    total_paid: Mapped[float] = mapped_column(Float, default=0)
    promo_id: Mapped[Optional[int]] = mapped_column(ForeignKey("promos.id"), nullable=True)
    is_upgrade: Mapped[bool] = mapped_column(Boolean, default=False)
    upgrade_log: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    transaction_id: Mapped[Optional[int]] = mapped_column(ForeignKey("transactions.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    active_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(256), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class SiteConfig(Base):
    __tablename__ = "site_config"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
