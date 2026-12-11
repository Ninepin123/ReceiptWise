"""手機條碼驗證碼的對稱加密保存（Fernet）。

金鑰由 CARRIER_SECRET_KEY（沒設定時用 SECRET_KEY）做 SHA-256 推導，
換金鑰後舊資料就解不開，需重新綁定。
"""
import base64
import hashlib

from cryptography.fernet import Fernet
from flask import current_app


def _fernet() -> Fernet:
    secret = current_app.config.get("CARRIER_SECRET_KEY") or current_app.config.get("SECRET_KEY") or ""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    """驗證碼明文 → Fernet 加密字串。"""
    return _fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    """Fernet 加密字串 → 驗證碼明文；解不開（金鑰換過）會丟 InvalidToken。"""
    return _fernet().decrypt(str(value).encode("ascii")).decode("utf-8")
