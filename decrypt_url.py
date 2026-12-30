"""Decrypts the payload of acortalink.net/s.php?i=... URLs."""

import base64
import hashlib

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PASSWORD = b"fee631d2cffda38a78b96ee6d2dfb43a"


def derive_key_iv(salt):
    """OpenSSL's EVP_BytesToKey with MD5, for a 32-byte key and a 16-byte IV."""
    derived = digest = b""
    while len(derived) < 48:
        digest = hashlib.md5(digest + PASSWORD + salt).digest()
        derived += digest
    return derived[:32], derived[32:]


def decrypt_acortalink(encoded):
    """Return the real URL, or raise ValueError if the payload is not valid."""
    # The payload is base64-encoded twice.
    raw = base64.b64decode(base64.b64decode(encoded, validate=True), validate=True)
    if not raw.startswith(b"Salted__"):
        raise ValueError("Not OpenSSL salted data")

    key, iv = derive_key_iv(raw[8:16])
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(raw[16:]) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode()
