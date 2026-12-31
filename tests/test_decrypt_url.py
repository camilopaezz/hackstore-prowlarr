import base64

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from decrypt_url import decrypt_acortalink, derive_key_iv


def _encrypt_acortalink(plaintext: str, salt: bytes) -> str:
    key, iv = derive_key_iv(salt)
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()

    raw = plaintext.encode("utf-8")
    pad_len = 16 - (len(raw) % 16)
    raw += bytes([pad_len]) * pad_len

    encrypted = encryptor.update(raw) + encryptor.finalize()
    payload = b"Salted__" + salt + encrypted
    inner = base64.b64encode(payload)
    return base64.b64encode(inner).decode("ascii")


def test_decrypt_acortalink_round_trip():
    encoded = _encrypt_acortalink("magnet:?xt=urn:btih:abc123", b"12345678")

    assert decrypt_acortalink(encoded) == "magnet:?xt=urn:btih:abc123"


@pytest.mark.parametrize(
    "payload",
    [
        "%%%",
        "ñ",
        base64.b64encode(b"not base64!").decode(),
        base64.b64encode(base64.b64encode(b"not-salted-data")).decode(),
        base64.b64encode(base64.b64encode(b"Salted__12345678short")).decode(),
    ],
)
def test_decrypt_acortalink_rejects_invalid_payload(payload):
    with pytest.raises(ValueError):
        decrypt_acortalink(payload)
