"""Ed25519 device keys: key ids, signatures over an item's canonical signed core, and the
batch-level signature over a member push's payload.

Key and signature texts are base64url without padding. A text decodes only in its canonical
form, so one key or signature has exactly one text.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

import rfc8785
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from hivewise_core.records import KeyRecord
from hivewise_core.schema import Item, SignedCore, canonical_signed_json

_BASE64URL = re.compile(r"[A-Za-z0-9_-]*")
# The shape key_id_for emits: 16 lower-case hex digits.
KEY_ID_PATTERN = r"^[0-9a-f]{16}$"
_PUBLIC_KEY_BYTES = 32
# An Ed25519 signature's bytes, and the length of their base64url text without padding.
SIGNATURE_BYTES = 64
SIGNATURE_TEXT_LENGTH = 86


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(text: str) -> bytes:
    """The bytes a canonical base64url, unpadded text encodes; ValueError for any other text."""
    if _BASE64URL.fullmatch(text) is None:
        raise ValueError("not base64url without padding")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if _encode(data) != text:
        raise ValueError("not the canonical base64url text")
    return data


def generate_private_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def public_key_text(key: Ed25519PrivateKey | Ed25519PublicKey) -> str:
    """The public key as a KeyRecord stores it: base64url, no padding, of its raw bytes."""
    public = key.public_key() if isinstance(key, Ed25519PrivateKey) else key
    return _encode(public.public_bytes_raw())


def public_key_from_text(text: str) -> Ed25519PublicKey:
    """The Ed25519 public key `text` is the canonical base64url, unpadded text of; ValueError
    for any other text, 32 raw bytes or not. The error never carries the text."""
    try:
        data = _decode(text)
        if len(data) != _PUBLIC_KEY_BYTES:
            raise ValueError("not 32 bytes")
        return Ed25519PublicKey.from_public_bytes(data)
    except ValueError:  # binascii.Error included
        raise ValueError("not an Ed25519 public key") from None


def key_id_for(public_key_text: str) -> str:
    """The first 16 hex digits of the sha256 of the key's raw bytes; ValueError if malformed."""
    return hashlib.sha256(_decode(public_key_text)).hexdigest()[:16]


def sign_core(core: SignedCore, key: Ed25519PrivateKey) -> str:
    """The base64url signature over the core's canonical signed JSON (RFC 8785)."""
    return _encode(key.sign(canonical_signed_json(core)))


def verify_core(core: SignedCore, signature: str, public_key_text: str) -> bool:
    """Whether `signature` is the key's over `core`. False, never an error, for malformed input."""
    try:
        public = Ed25519PublicKey.from_public_bytes(_decode(public_key_text))
        public.verify(_decode(signature), canonical_signed_json(core))
    except (InvalidSignature, ValueError):
        return False
    return True


def sign_payload(payload: Mapping[str, Any], key: Ed25519PrivateKey) -> str:
    """The base64url signature over the payload's canonical JSON (RFC 8785): a member push's
    batch signature, over the whole body less the signature itself."""
    return _encode(key.sign(rfc8785.dumps(dict(payload))))


def is_signature_text(text: str) -> bool:
    """Whether `text` is a signature as `sign_core` and `sign_payload` write one: the
    canonical base64url, unpadded text of 64 bytes. Its length is checked first, so a text of
    any other length is never decoded."""
    if len(text) != SIGNATURE_TEXT_LENGTH:
        return False
    try:
        return len(_decode(text)) == SIGNATURE_BYTES
    except ValueError:  # binascii.Error included
        return False


def canonical_payload(payload: Mapping[str, Any]) -> bytes | None:
    """The payload's canonical JSON (RFC 8785), the bytes a batch signature covers; None for
    a payload RFC 8785 cannot canonicalise: a number outside its domain, or one nested past
    the interpreter's recursion limit."""
    try:
        return rfc8785.dumps(dict(payload))
    except (ValueError, RecursionError):  # rfc8785's CanonicalizationError is a ValueError
        return None


def verify_canonical(canonical: bytes, signature: str, public_key_text: str) -> bool:
    """Whether `signature` is the key's over `canonical`, a payload's canonical JSON. False,
    never an error, for malformed input."""
    try:
        public = public_key_from_text(public_key_text)
        public.verify(_decode(signature), canonical)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_payload(payload: Mapping[str, Any], signature: str, public_key_text: str) -> bool:
    """Whether `signature` is the key's over the payload's canonical JSON. False, never an
    error, for malformed input, a payload RFC 8785 cannot canonicalise included."""
    canonical = canonical_payload(payload)
    return canonical is not None and verify_canonical(canonical, signature, public_key_text)


def sign_items(items: Sequence[Item], key: Ed25519PrivateKey, record: KeyRecord) -> list[Item]:
    """Copies of `items`, each signed by `key` and naming `record` as its signer."""
    return [
        item.replace(signature=sign_core(item.core, key), signer_key_id=record.key_id)
        for item in items
    ]


def private_key_pem(key: Ed25519PrivateKey) -> bytes:
    """The private key as unencrypted PKCS8 PEM, the form `device.key` holds."""
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def load_private_key_pem(data: bytes) -> Ed25519PrivateKey:
    """The Ed25519 private key `data` holds; ValueError for anything else.

    That covers malformed or truncated PEM, a passphrase-protected key, a public key and a
    key of another algorithm. The error never carries the data.
    """
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError("not an unencrypted Ed25519 private key in PEM") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("not an unencrypted Ed25519 private key in PEM")
    return key
