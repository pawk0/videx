"""Preview tokens: the documented format, and every way a token is rejected (docs/API.md 7)."""

import base64
import hashlib
import hmac

import pytest

from videx_server.errors import ApiError
from videx_server.previews.tokens import TokenSigner, peek_payload

KEYS = {"k0": b"0" * 32, "k1": b"1" * 32}
PURPOSE = "collection_preview"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def hand_signed(payload: bytes, kid: str = "k1", key: bytes = KEYS["k1"]) -> str:
    """Build a token from the format in the module docstring, independently of TokenSigner."""
    encoded = b64(payload)
    signature = hmac.new(key, f"vx1.{kid}.{encoded}".encode("ascii"), hashlib.sha256).digest()
    return f"vx1.{kid}.{encoded}.{b64(signature)}"


def rejected(signer: TokenSigner, token: str, purpose: str = PURPOSE) -> ApiError:
    with pytest.raises(ApiError) as caught:
        _ = signer.verify(token, purpose)
    assert caught.value.status == 400
    assert caught.value.code == "invalid_preview_token"
    return caught.value


@pytest.fixture
def signer() -> TokenSigner:
    return TokenSigner(KEYS, "k1")


def test_round_trip_returns_the_claims(signer: TokenSigner) -> None:
    claims = {"purpose": PURPOSE, "plan": 7, "note": "ünïcode"}
    token = signer.sign(claims)
    assert token.startswith("vx1.k1.")
    assert signer.verify(token, PURPOSE) == claims


def test_signer_matches_the_documented_format(signer: TokenSigner) -> None:
    # Canonical JSON: sorted keys, no whitespace.
    payload = b'{"a":1,"purpose":"collection_preview"}'
    assert signer.sign({"purpose": PURPOSE, "a": 1}) == hand_signed(payload)
    assert signer.verify(hand_signed(payload), PURPOSE) == {"a": 1, "purpose": PURPOSE}


def test_active_key_must_be_configured() -> None:
    with pytest.raises(ValueError, match="active key ID"):
        _ = TokenSigner(KEYS, "k2")


def test_wrong_purpose_is_rejected_with_its_own_message(signer: TokenSigner) -> None:
    token = signer.sign({"purpose": "rename_permit"})
    assert "purpose" in rejected(signer, token).message
    assert "purpose" in rejected(signer, signer.sign({"plan": 1})).message


def test_tampered_payload_is_rejected(signer: TokenSigner) -> None:
    version, kid, _payload, signature = signer.sign({"purpose": PURPOSE, "plan": 1}).split(".")
    forged = b64(b'{"plan":2,"purpose":"collection_preview"}')
    _ = rejected(signer, f"{version}.{kid}.{forged}.{signature}")


def test_signature_from_another_key_is_rejected(signer: TokenSigner) -> None:
    payload = b'{"purpose":"collection_preview"}'
    _ = rejected(signer, hand_signed(payload, kid="k1", key=KEYS["k0"]))
    _ = rejected(signer, hand_signed(payload, kid="k0", key=KEYS["k1"]))


def test_retired_key_still_verifies_until_it_is_removed() -> None:
    old = TokenSigner({"k0": KEYS["k0"]}, "k0").sign({"purpose": PURPOSE})
    assert TokenSigner(KEYS, "k1").verify(old, PURPOSE) == {"purpose": PURPOSE}
    _ = rejected(TokenSigner({"k1": KEYS["k1"]}, "k1"), old)


GOOD = TokenSigner(KEYS, "k1").sign({"purpose": PURPOSE})
UNSIGNED, SIGNATURE = GOOD.rsplit(".", 1)


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("", id="empty"),
        pytest.param(UNSIGNED, id="three-parts"),
        pytest.param(f"{GOOD}.extra", id="five-parts"),
        pytest.param("vx2" + GOOD[3:], id="unknown-version"),
        pytest.param(GOOD.replace(".k1.", ".k9.", 1), id="unknown-kid"),
        pytest.param(f"{UNSIGNED}.", id="empty-signature"),
        pytest.param(f"{UNSIGNED}.a+b/", id="signature-not-base64url"),
        pytest.param(f"{UNSIGNED}.A", id="signature-impossible-length"),
        pytest.param(f"{GOOD}=", id="padded-signature"),
        pytest.param(f"{UNSIGNED}.{SIGNATURE[:-2]}", id="truncated-signature"),
    ],
)
def test_malformed_tokens_are_rejected(signer: TokenSigner, token: str) -> None:
    assert signer.verify(GOOD, PURPOSE) == {"purpose": PURPOSE}  # Only the mangling fails.
    _ = rejected(signer, token)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'["purpose"]', id="array"),
        pytest.param(b'"collection_preview"', id="string"),
        pytest.param(b"{not json", id="not-json"),
        pytest.param(b'{"purpose":"a","purpose":"b"}', id="duplicate-key"),
        pytest.param(b'{"purpose":"collection_preview","n":1.5}', id="float"),
        pytest.param(b"\xff", id="not-utf8"),
    ],
)
def test_validly_signed_but_unusable_payloads_are_rejected(
    signer: TokenSigner, payload: bytes
) -> None:
    _ = rejected(signer, hand_signed(payload))


def test_peek_reads_claims_without_checking_the_signature() -> None:
    unsigned = hand_signed(b'{"action":"merge"}', key=b"not a configured key")
    assert peek_payload(unsigned) == {"action": "merge"}


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("vx1.k1.payload", id="three-parts"),
        pytest.param("vx2.k1.e30.sig", id="unknown-version"),
        pytest.param("vx1.k1.!!!.sig", id="payload-not-base64url"),
        pytest.param(f"vx1.k1.{b64(b'[]')}.sig", id="payload-not-object"),
    ],
)
def test_peek_still_rejects_malformed_tokens(token: str) -> None:
    with pytest.raises(ApiError) as caught:
        _ = peek_payload(token)
    assert caught.value.code == "invalid_preview_token"
