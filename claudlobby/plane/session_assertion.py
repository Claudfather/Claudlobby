"""Finite connected-session evidence; never enrollment approval or read authority."""
from dataclasses import dataclass, field

from .workspace_assertion import (LEEWAY_SECONDS, AssertionRefused, AssertionUnavailable, _canonical_uuid,
                                  _canonical_32_bytes, _origin, _HOST, _KID, _public_keys)

PURPOSE = "claudfather-workspace-host-session-v1"
_CLAIMS = frozenset({"iss", "sub", "workspace_id", "host_uid", "nonce", "operational_origin",
                     "binding_revision", "binding_generation", "aud", "purpose", "iat", "nbf", "exp", "jti"})
# For a connection over the website's page: a session of its own kind (``owner_connected``), and only at the
# address the website has saved for this computer.
LENT_PURPOSE = "claudfather-workspace-host-lent-session-v1"
_PROFILES = {PURPOSE: _CLAIMS, LENT_PURPOSE: _CLAIMS | {"endpoint_origin"}}


@dataclass(frozen=True)
class ExpectedSessionAssertion:
    issuer: str
    subject: str
    workspace_id: str
    host_uid: str
    nonce: str = field(repr=False)
    operational_origin: str
    binding_revision: int
    binding_generation: str


@dataclass(frozen=True)
class SessionAttestation:
    expected: ExpectedSessionAssertion = field(repr=False)
    issued_at: int
    expires_at: int
    jti: str
    lent: bool = False


def verify_session_assertion(assertion, public_jwks, *, expected, endpoint_origin=None):
    """Maintained signature/time checking plus one of two fixed purpose/claim profiles.

    ``endpoint_origin`` is this computer's own configured address, as canonical as the website saves it.
    Without it only the ordinary profile is accepted.
    """
    if (type(expected) is not ExpectedSessionAssertion
            or not _origin(expected.issuer, False) or not _origin(expected.operational_origin, False)
            or not isinstance(expected.host_uid, str) or not _HOST.fullmatch(expected.host_uid)
            or not _canonical_32_bytes(expected.nonce)
            or not all(_canonical_uuid(v) for v in (expected.subject, expected.workspace_id,
                                                     expected.binding_generation))
            or type(expected.binding_revision) is not int or not 0 < expected.binding_revision < 2**53):
        raise AssertionUnavailable()
    if not isinstance(assertion, str) or not assertion.isascii() or not 1 <= len(assertion) <= 8192:
        raise AssertionRefused()
    try:
        import jwt
    except ImportError:
        raise AssertionUnavailable() from None
    keys = _public_keys(public_jwks, jwt)
    try:
        header = jwt.get_unverified_header(assertion)
        if (set(header) - {"alg", "kid", "typ"} or header.get("alg") != "EdDSA"
                or header.get("typ", "JWT") != "JWT" or not isinstance(header.get("kid"), str)
                or not _KID.fullmatch(header["kid"])):
            raise AssertionRefused()
        key = keys.get(header["kid"])
        if key is None:
            raise AssertionUnavailable()
        claims = jwt.decode_complete(assertion, key, algorithms=["EdDSA"], issuer=expected.issuer,
            audience=f"urn:claudfather:host:{expected.host_uid}:workspace-read-session:v1",
            options={"require": sorted(_CLAIMS), "strict_aud": True}, leeway=LEEWAY_SECONDS)["payload"]
        lent = claims["purpose"] == LENT_PURPOSE
        if (set(claims) != _PROFILES.get(claims["purpose"])
                or lent and (endpoint_origin is None or claims["endpoint_origin"] != endpoint_origin)
                or any(claims[k] != v for k, v in {
                    "sub": expected.subject, "workspace_id": expected.workspace_id,
                    "host_uid": expected.host_uid, "nonce": expected.nonce,
                    "operational_origin": expected.operational_origin,
                    "binding_revision": expected.binding_revision,
                    "binding_generation": expected.binding_generation}.items())
                or type(claims["binding_revision"]) is not int
                or not _canonical_uuid(claims["jti"])
                or not all(type(claims[k]) is int and 0 < claims[k] < 2**53 for k in ("iat", "nbf", "exp"))
                or claims["iat"] != claims["nbf"] or not 0 < claims["exp"] - claims["iat"] <= 120):
            raise AssertionRefused()
        return SessionAttestation(expected, claims["iat"], claims["exp"], claims["jti"], lent)
    except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
        raise AssertionRefused() from None
