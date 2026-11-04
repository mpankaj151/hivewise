import base64
import hashlib
from types import MappingProxyType
from typing import Any

import pytest
import rfc8785
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from hivewise_core.keys import (
    canonical_payload,
    generate_private_key,
    key_id_for,
    load_private_key_pem,
    private_key_pem,
    public_key_text,
    sign_core,
    sign_items,
    sign_payload,
    verify_canonical,
    verify_core,
    verify_payload,
)
from hivewise_core.schema import canonical_signed_json
from hivewise_core.testing.factories import make_core, make_item, make_key

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def test_sign_and_verify_round_trip_and_tamper() -> None:
    key = generate_private_key()
    core = make_core()
    sig = sign_core(core, key)
    pub = public_key_text(key)
    assert verify_core(core, sig, pub) and len(key_id_for(pub)) == 16
    assert not verify_core(core.model_copy(update={"claim": "x"}), sig, pub)
    assert not verify_core(core, "not-base64!", pub) and not verify_core(core, sig, "AAAA")


def test_sign_payload_and_verify_payload_round_trip_and_tamper() -> None:
    key = generate_private_key()
    pub = public_key_text(key)
    items = [{"core": {"claim": "Deploys happen on Tuesday.", "topics": ["deploys"]}, "trust": 0.5}]
    payload: dict[str, Any] = {
        "key_id": key_id_for(pub),
        "sent_at": "2026-10-01T09:00:00+00:00",
        "items": items,
    }
    sig = sign_payload(payload, key)
    assert verify_payload(payload, sig, pub) and "=" not in sig
    # The signature is over the payload's RFC 8785 canonical JSON, so key order is not signed
    # and any Mapping reads as the dict it holds.
    key.public_key().verify(base64.urlsafe_b64decode(sig + "=="), rfc8785.dumps(payload))
    assert verify_payload(dict(reversed(payload.items())), sig, pub)
    assert verify_payload(MappingProxyType(payload), sig, pub)
    # Any change to any value, nested or not, and any key added or dropped, breaks it.
    changed_items = [{**items[0], "core": {**items[0]["core"], "claim": "Deploys are Monday."}}]
    for tampered in (
        {**payload, "sent_at": "2026-10-01T09:00:00Z"},  # the same time, other text
        {**payload, "key_id": key_id_for(public_key_text(generate_private_key()))},
        {**payload, "items": changed_items},
        {**payload, "items": [{**items[0], "trust": 0.9}]},
        {**payload, "items": []},
        {**payload, "signature": sig},
        {k: v for k, v in payload.items() if k != "items"},
    ):
        assert not verify_payload(tampered, sig, pub), tampered
    # Another key's public half, a malformed signature or key, and a payload outside RFC
    # 8785's domain are False, never an error.
    assert not verify_payload(payload, sig, public_key_text(generate_private_key()))
    assert not verify_payload(payload, sig[:-4], pub) and not verify_payload(payload, "", pub)
    assert not verify_payload(payload, "not-base64!", pub)
    assert not verify_payload(payload, sig, "AAAA") and not verify_payload(payload, sig, "")
    assert not verify_payload({**payload, "items": [{"n": 2**60}]}, sig, pub)
    # So is one nested past the interpreter's recursion limit, which RFC 8785 recurses on.
    deep: dict[str, Any] = {}
    for _ in range(2000):
        deep = {"n": deep}
    assert canonical_payload({**payload, "items": [deep]}) is None
    assert not verify_payload({**payload, "items": [deep]}, sig, pub)
    # The canonical bytes verify under the key, and only under it.
    canonical = canonical_payload(payload)
    assert canonical == rfc8785.dumps(payload)
    assert verify_canonical(canonical, sig, pub)
    assert not verify_canonical(canonical, sig, public_key_text(generate_private_key()))
    assert not verify_canonical(canonical + b" ", sig, pub)


def test_the_signature_covers_the_canonical_signed_json() -> None:
    key = generate_private_key()
    core = make_core()
    raw = base64.urlsafe_b64decode(sign_core(core, key) + "==")
    key.public_key().verify(raw, canonical_signed_json(core))  # raises if it does not
    assert "=" not in sign_core(core, key)


def test_verify_core_is_false_for_any_malformed_input_and_never_raises() -> None:
    key = generate_private_key()
    core = make_core()
    sig = sign_core(core, key)
    pub = public_key_text(key)
    other = public_key_text(generate_private_key())
    assert not verify_core(core, sig, other)  # another key's public half
    assert not verify_core(core, sig[:-4], pub)  # a truncated signature
    assert not verify_core(core, "", pub) and not verify_core(core, sig, "")
    assert not verify_core(core, sig + "==", pub)  # padding is not base64url-unpadded
    assert not verify_core(core, sig, pub + "+/")  # standard-alphabet characters
    assert not verify_core(core, "é" * 86, pub) and not verify_core(core, sig, "é" * 43)
    # The same bytes under a non-canonical encoding (a set padding bit) are not the signature.
    loose = sig[:-1] + _ALPHABET[_ALPHABET.index(sig[-1]) ^ 1]
    assert base64.urlsafe_b64decode(loose + "==") == base64.urlsafe_b64decode(sig + "==")
    assert not verify_core(core, loose, pub)
    assert verify_core(core, sig, public_key_text(key.public_key()))


def test_public_key_text_and_key_id_follow_the_raw_bytes() -> None:
    key = generate_private_key()
    raw = key.public_key().public_bytes_raw()
    text = public_key_text(key)
    assert text == public_key_text(key.public_key())
    assert len(text) == 43 and "=" not in text
    assert base64.urlsafe_b64decode(text + "=") == raw
    assert key_id_for(text) == hashlib.sha256(raw).hexdigest()[:16]
    # The factory's default key record derives its id by the same rule.
    zero = make_key("p1")
    assert zero.key_id == key_id_for(zero.public_key) == hashlib.sha256(bytes(32)).hexdigest()[:16]
    with pytest.raises(ValueError):
        key_id_for("not base64!")


def test_sign_items_sets_signature_and_key_id() -> None:
    key = generate_private_key()
    record = make_key("p1", public_key=public_key_text(key))
    first, second = make_item(), make_item(claim="Releases ship from main.")
    before = first.model_dump()
    [signed, signed_second] = sign_items([first, second], key, record)
    assert signed.signer_key_id == signed_second.signer_key_id == record.key_id
    assert signed.signature is not None and signed_second.signature is not None
    assert verify_core(signed.core, signed.signature, record.public_key)
    assert verify_core(signed_second.core, signed_second.signature, record.public_key)
    # Only the two signature fields change, on copies; the inputs are unchanged.
    assert signed.model_dump() == before | {
        "signature": signed.signature,
        "signer_key_id": record.key_id,
    }
    assert first.model_dump() == before
    assert (first.signature, first.signer_key_id) == (None, None)
    assert sign_items([], key, record) == []


def test_private_key_pem_round_trips_and_only_an_ed25519_key_loads() -> None:
    key = generate_private_key()
    pem = private_key_pem(key)
    assert pem.startswith(b"-----BEGIN PRIVATE KEY-----\n")  # PKCS8, unencrypted
    assert public_key_text(load_private_key_pem(pem)) == public_key_text(key)
    other_kind = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    encrypted = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"synthetic-passphrase"),
    )
    public_only = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    for data in (b"garbage", b"", pem[: len(pem) // 2], other_kind, encrypted, public_only):
        with pytest.raises(ValueError):
            load_private_key_pem(data)
