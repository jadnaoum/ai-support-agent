"""Password hashing with PBKDF2-HMAC-SHA256 (standard library; scrypt isn't
available in every Python 3.9 build). 600,000 iterations, the current OWASP
recommendation.

Stored format: pbkdf2_sha256$<iterations>$<salt b64>$<hash b64>
"""
import base64
import hashlib
import hmac
import secrets

_ITERATIONS = 600_000


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def hash_password(password: str, iterations: int = _ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, expected = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt), int(iterations))
        return hmac.compare_digest(dk, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


# Checked against when the username doesn't exist, so a wrong username takes
# as long as a wrong password and the response time doesn't reveal which.
DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def generate_password() -> str:
    """Random password to hand to a tester (~95 bits)."""
    return secrets.token_urlsafe(12)
