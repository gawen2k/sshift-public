"""Bounded subprocess entry point for parsing untrusted private keys in memory."""

from __future__ import annotations

import json
import sys

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa


def main() -> None:
    try:
        data = json.loads(sys.stdin.buffer.read(70000))
        raw, password = data["key"].encode(), data["passphrase"].encode() or None
        key = (
            serialization.load_ssh_private_key(raw, password)
            if raw.startswith(b"-----BEGIN OPENSSH")
            else serialization.load_pem_private_key(raw, password)
        )
        if not isinstance(
            key, (rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey, ed25519.Ed25519PrivateKey)
        ) or (isinstance(key, rsa.RSAPrivateKey) and key.key_size < 2048):
            raise ValueError("Unsupported key")
        result = {
            "key": key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            ).decode()
        }
    except UnsupportedAlgorithm:
        result = {"error": "unsupported"}
    except (ValueError, TypeError, KeyError):
        result = {"error": "invalid"}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
