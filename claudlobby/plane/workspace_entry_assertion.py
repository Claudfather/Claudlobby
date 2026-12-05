"""Fixed website proof for one explicitly configured workspace entry."""

from dataclasses import dataclass
import json
import re

from .workspace_assertion import (
    AssertionRefused, AssertionUnavailable, _KID, _canonical_uuid, _origin, _public_keys, _unique_object,
)

PURPOSE = "claudfather-workspace-entry-read-v1"
ENROLLMENT_PURPOSE = "claudfather-workspace-entry-enroll-v1"
TARGET_ENROLLMENT_PURPOSE = "claudfather-workspace-target-enroll-v1"
ATTACHMENT_PURPOSE = "claudfather-workspace-attachment-enroll-v1"
ENROLLMENT_PATH = "/api/workspace-entry/enrollment"
ENROLLMENT_LIFETIME = 120
SHA256 = re.compile(r"[a-f0-9]{64}")
_TICKET_LIFETIME = 30
_TIMES = ("iat", "nbf", "exp")


@dataclass(frozen=True)
class ExpectedEntryTicket:
    issuer: str
    subject: str
    workspace_id: str
    reference_id: str
    revision: int
    operational_origin: str
    entry_origin: str

    def __post_init__(self):
        if (not all(_origin(origin, False) for origin in
                    (self.issuer, self.operational_origin, self.entry_origin))
                or not all(_canonical_uuid(value) for value in
                           (self.subject, self.workspace_id, self.reference_id))
                or type(self.revision) is not int or not 0 < self.revision < 2**53):
            raise ValueError("invalid workspace entry ticket configuration")


@dataclass(frozen=True)
class EntryEnrollmentProof:
    expires_at: int
    response_sha256: str


def verify_entry_ticket(ticket, public_jwks, *, expected):
    return _verify_ticket(ticket, public_jwks, expected=expected, purpose=PURPOSE,
                          path="/api/workspace-entry", lifetime=_TICKET_LIFETIME)["exp"]


def verify_entry_enrollment_ticket(ticket, public_jwks, *, expected):
    claims = _verify_ticket(ticket, public_jwks, expected=expected, purpose=ENROLLMENT_PURPOSE,
                            path=ENROLLMENT_PATH, lifetime=ENROLLMENT_LIFETIME)
    return EntryEnrollmentProof(claims["exp"], claims["response_sha256"])


@dataclass(frozen=True)
class ExpectedAttachment:
    issuer: str
    subject: str
    workspace_id: str
    attachment_id: str
    attachment_generation: str
    previous_attachment_generation: str
    operational_origin: str
    entry_origin: str

    def __post_init__(self):
        if (not all(_origin(origin, False) for origin in
                    (self.issuer, self.operational_origin, self.entry_origin))
                or len({self.issuer, self.operational_origin, self.entry_origin}) != 3
                or not all(_canonical_uuid(value) for value in
                           (self.subject, self.workspace_id, self.attachment_id, self.attachment_generation,
                            self.previous_attachment_generation))
                or self.attachment_generation == self.previous_attachment_generation):
            raise ValueError("invalid pre-admitted workspace attachment")


def verify_attachment_ticket(ticket, public_jwks, *, expected):
    claims = fixed_claims = {
        "iss": expected.issuer, "sub": expected.subject, "workspace_id": expected.workspace_id,
        "attachment_id": expected.attachment_id, "attachment_generation": expected.attachment_generation,
        "previous_attachment_generation": expected.previous_attachment_generation,
        "operational_origin": expected.operational_origin, "purpose": ATTACHMENT_PURPOSE,
        "aud": expected.entry_origin + ENROLLMENT_PATH,
    }
    claims = verify_workspace_ticket(ticket, public_jwks, fixed_claims=fixed_claims,
        claims_set=fixed_claims.keys() | set(_TIMES) | {"jti", "response_sha256"}, lifetime=ENROLLMENT_LIFETIME)
    if not isinstance(claims["response_sha256"], str) or not SHA256.fullmatch(claims["response_sha256"]):
        raise AssertionRefused()
    return EntryEnrollmentProof(claims["exp"], claims["response_sha256"])


def verify_target_enrollment_ticket(ticket, public_jwks, *, expected, target):
    """Exact target selection, receipt digest and binding supplied by the trusted caller."""
    claims = _verify_ticket(ticket, public_jwks, expected=expected, purpose=TARGET_ENROLLMENT_PURPOSE,
                            path=ENROLLMENT_PATH, lifetime=ENROLLMENT_LIFETIME, extra=target)
    return EntryEnrollmentProof(claims["exp"], claims["response_sha256"])


def _verify_ticket(ticket, public_jwks, *, expected, purpose, path, lifetime, extra=None):
    fixed_claims = {
        "iss": expected.issuer,
        "sub": expected.subject,
        "workspace_id": expected.workspace_id,
        "reference_id": expected.reference_id,
        "revision": expected.revision,
        "operational_origin": expected.operational_origin,
        "purpose": purpose,
        "aud": expected.entry_origin + path,
    }
    if extra is not None:
        if set(extra) != {"attachment_id", "attachment_generation", "native_peer_sha256", "context_generation",
                          "private_origin", "host_uid", "binding_generation", "binding_revision"}:
            raise AssertionRefused()
        fixed_claims.update(extra)
    enrollment = purpose in (ENROLLMENT_PURPOSE, TARGET_ENROLLMENT_PURPOSE)
    claims_set = set(fixed_claims) | set(_TIMES) | {"jti", "context_generation"}
    if enrollment:
        claims_set.add("response_sha256")
    claims = verify_workspace_ticket(ticket, public_jwks, fixed_claims=fixed_claims,
                                     claims_set=claims_set, lifetime=lifetime)
    if (type(claims["revision"]) is not int
            or not _canonical_uuid(claims["context_generation"])
            or extra is not None and type(claims["binding_revision"]) is not int
            or enrollment and (not isinstance(claims["response_sha256"], str)
                or not SHA256.fullmatch(claims["response_sha256"]))):
        raise AssertionRefused()
    return claims


def _verify_claims(ticket, public_jwks, fixed_claims, lifetime):
    claims = verify_workspace_ticket(ticket, public_jwks, fixed_claims=fixed_claims,
        claims_set=fixed_claims.keys() | set(_TIMES) | {"jti", "context_generation", "response_sha256"}, lifetime=lifetime)
    if (any(type(claims[name]) is not int for name in ("revision", "binding_revision"))
            or not _canonical_uuid(claims["context_generation"])
            or not isinstance(claims["response_sha256"], str) or not SHA256.fullmatch(claims["response_sha256"])):
        raise AssertionRefused()
    return claims


def verify_workspace_ticket(ticket, public_jwks, *, fixed_claims, claims_set, lifetime, allow_session_id=False):
    if not isinstance(ticket, str) or not ticket.isascii() or not 1 <= len(ticket) <= 8192:
        raise AssertionRefused()
    import jwt

    keys = _public_keys(public_jwks, jwt)
    try:
        header = jwt.get_unverified_header(ticket)
        if (set(header) - {"alg", "kid", "typ"} or header.get("alg") != "EdDSA"
                or header.get("typ", "JWT") != "JWT"
                or not isinstance(header.get("kid"), str) or not _KID.fullmatch(header["kid"])):
            raise AssertionRefused()
        key = keys.get(header["kid"])
        if key is None:
            raise AssertionUnavailable()
        # The entry ticket has an exact expiry and accepts no clock leeway.
        claims = jwt.decode_complete(ticket, key, algorithms=["EdDSA"],
            audience=fixed_claims["aud"], issuer=fixed_claims["iss"],
            options={"require": sorted(claims_set), "strict_aud": True})["payload"]
        # A valid signature still does not make duplicate JSON members unambiguous.
        json.loads(jwt.utils.base64url_decode(ticket.split(".")[1]), object_pairs_hook=_unique_object)
        if allow_session_id and "sid" in claims:
            if not _canonical_uuid(claims["sid"]):
                raise AssertionRefused()
            claims_set = claims_set | {"sid"}
        if (set(claims) != claims_set or any(claims[name] != value for name, value in fixed_claims.items())
                or not _canonical_uuid(claims["jti"])
                or not all(type(claims[name]) is int and 0 < claims[name] < 2**53 for name in _TIMES)
                or claims["iat"] != claims["nbf"]
                or not 0 < claims["exp"] - claims["iat"] <= lifetime):
            raise AssertionRefused()
        return claims
    except (jwt.PyJWTError, TypeError, ValueError, RecursionError):
        raise AssertionRefused() from None
