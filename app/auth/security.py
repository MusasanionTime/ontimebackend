from datetime import datetime, timedelta, timezone

import jwt
from pwdlib import PasswordHash

from app.core.config import settings


password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(
    plain_password: str,
    hashed_password: str,
) -> bool:
    return password_hash.verify(
        plain_password,
        hashed_password,
    )


def hash_transaction_pin(pin: str) -> str:
    return password_hash.hash(pin)


def verify_transaction_pin(
    pin: str,
    hashed_pin: str,
) -> bool:
    return password_hash.verify(
        pin,
        hashed_pin,
    )


def hash_authentication_pin(pin: str) -> str:
    validate_authentication_pin(pin)
    return password_hash.hash(pin)


def verify_authentication_pin(pin: str, hashed_pin: str) -> bool:
    return password_hash.verify(pin, hashed_pin)


def validate_authentication_pin(pin: str) -> None:
    if len(pin) != 6 or not pin.isdigit():
        raise ValueError("Login PIN must contain exactly six digits.")
    if pin in {"000000", "123456", "654321", "111111", "222222", "333333", "444444", "555555", "666666", "777777", "888888", "999999"}:
        raise ValueError("Choose a less predictable login PIN.")


def create_access_token(subject: str, session_id: str | None = None) -> str:
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )

    payload = {
        "sub": str(subject),
        "exp": expire,
        "type": "access",
    }
    if session_id:
        payload["sid"] = str(session_id)

    return jwt.encode(
        payload,
        settings.SECRET_KEY,
        algorithm="HS256",
    )


def decode_access_token(token: str) -> str | None:
    claims = decode_access_claims(token)
    return str(claims["sub"]) if claims else None


def decode_access_claims(token: str) -> dict | None:
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=["HS256"],
        )

        subject = payload.get("sub")
        if not subject or payload.get("type", "access") != "access":
            return None
        payload["sub"] = str(subject)
        return payload

    except jwt.InvalidTokenError:
        return None
