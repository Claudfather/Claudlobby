"""Fixed website proof for one explicitly configured workspace entry."""

from dataclasses import dataclass

from .workspace_assertion import (
    AssertionRefused, AssertionUnavailable, _KID, _canonical_uuid, _origin, _public_keys,
)

PURPOSE = "claudfather-workspace-entry-read-v1"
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


def verify_entry_ticket(ticket, public_jwks, *, expected):
    if not isinstance(ticket, str) or not ticket.isascii() or not 1 <= len(ticket) <= 8192:
        raise AssertionRefused()
    import jwt

    keys = _public_keys(public_jwks, jwt)
    fixed_claims = {
        "iss": expected.issuer,
        "sub": expected.subject,
        "workspace_id": expected.workspace_id,
        "reference_id": expected.reference_id,
        "revision": expected.revision,
        "operational_origin": expected.operational_origin,
        "purpose": PURPOSE,
        "aud": expected.entry_origin + "/api/workspace-entry",
    }
    claims_set = set(fixed_claims) | set(_TIMES) | {"jti", "context_generation"}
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
            audience=fixed_claims["aud"], issuer=expected.issuer,
            options={"require": sorted(claims_set), "strict_aud": True})["payload"]
        if (set(claims) != claims_set or any(claims[name] != value for name, value in fixed_claims.items())
                or type(claims["revision"]) is not int
                or not all(_canonical_uuid(claims[name]) for name in ("jti", "context_generation"))
                or not all(type(claims[name]) is int and 0 < claims[name] < 2**53 for name in _TIMES)
                or claims["iat"] != claims["nbf"]
                or not 0 < claims["exp"] - claims["iat"] <= _TICKET_LIFETIME):
            raise AssertionRefused()
        return claims["exp"]
    except (jwt.PyJWTError, TypeError, ValueError, RecursionError):
        raise AssertionRefused() from None
