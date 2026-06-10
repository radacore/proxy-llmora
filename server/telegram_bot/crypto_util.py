"""Enkripsi simetris (Fernet) untuk data sensitif di DB, mis. password fuel account.

Key wajib di-set via env FUEL_ENC_KEY (urlsafe base64, 32 byte).
Generate: python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

import os

from cryptography.fernet import Fernet, InvalidToken

_ENV_KEY = "FUEL_ENC_KEY"


def _fernet() -> Fernet:
    key = (os.getenv(_ENV_KEY) or "").strip()
    if not key:
        raise RuntimeError(
            f"{_ENV_KEY} belum di-set. Generate dengan: "
            "python3 -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    return Fernet(key.encode())


def encrypt_secret(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken as e:
        raise RuntimeError("FUEL_ENC_KEY tidak cocok dengan data terenkripsi") from e


def is_encrypted(value: str) -> bool:
    return value.startswith("gAAAA")
