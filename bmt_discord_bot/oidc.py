import base64
import hashlib
from dataclasses import dataclass
from urllib.parse import urlencode

import aiohttp
import jwt

ASYMMETRIC_SIGNING_ALGORITHMS = {
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
}


class OidcError(Exception):
    pass


@dataclass(frozen=True)
class GoogleIdentity:
    issuer: str
    subject: str
    hosted_domain: str | None
    email_verified: bool


class GoogleOidcClient:
    def __init__(
        self,
        *,
        session: aiohttp.ClientSession,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        hosted_domain: str,
    ):
        self.session = session
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.hosted_domain = hosted_domain
        self._metadata: dict[str, object] | None = None

    async def authorization_url(
        self,
        *,
        state: str,
        nonce: str,
        code_challenge: str,
    ) -> str:
        metadata = await self._get_metadata()
        endpoint = self._string_claim(metadata, "authorization_endpoint")
        query = urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": "openid email",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "hd": self.hosted_domain,
                "prompt": "select_account",
            }
        )
        return f"{endpoint}?{query}"

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        nonce: str,
    ) -> GoogleIdentity:
        metadata = await self._get_metadata()
        token_endpoint = self._string_claim(metadata, "token_endpoint")
        async with self.session.post(
            token_endpoint,
            data={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": self.redirect_uri,
            },
        ) as response:
            token_data = await self._response_json(response, "token exchange")

        id_token = token_data.get("id_token")
        if not isinstance(id_token, str):
            raise OidcError("The identity provider did not return an ID token.")

        claims = await self._decode_id_token(id_token, metadata)
        if claims.get("nonce") != nonce:
            raise OidcError("The identity response did not match this verification request.")

        subject = claims.get("sub")
        if not isinstance(subject, str):
            raise OidcError("The identity response was missing required claims.")
        hosted_domain_claim = claims.get("hd")
        hosted_domain = hosted_domain_claim if isinstance(hosted_domain_claim, str) else None

        return GoogleIdentity(
            issuer=self.issuer,
            subject=subject,
            hosted_domain=hosted_domain,
            email_verified=claims.get("email_verified") is True,
        )

    async def _get_metadata(self) -> dict[str, object]:
        if self._metadata is not None:
            return self._metadata

        metadata_url = f"{self.issuer}/.well-known/openid-configuration"
        async with self.session.get(metadata_url) as response:
            metadata = await self._response_json(response, "OIDC discovery")

        if metadata.get("issuer") != self.issuer:
            raise OidcError("The identity provider returned unexpected discovery metadata.")
        self._metadata = metadata
        return metadata

    async def _decode_id_token(
        self,
        id_token: str,
        metadata: dict[str, object],
    ) -> dict[str, object]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.InvalidTokenError as error:
            raise OidcError("The identity provider returned an invalid ID token.") from error

        algorithm = header.get("alg")
        key_id = header.get("kid")
        if (
            not isinstance(algorithm, str)
            or algorithm not in ASYMMETRIC_SIGNING_ALGORITHMS
            or not isinstance(key_id, str)
        ):
            raise OidcError("The identity provider used an unsupported signing key.")

        jwks_uri = self._string_claim(metadata, "jwks_uri")
        async with self.session.get(jwks_uri) as response:
            jwks = await self._response_json(response, "signing key lookup")

        keys = jwks.get("keys")
        if not isinstance(keys, list):
            raise OidcError("The identity provider returned invalid signing keys.")

        matching_key: dict[str, object] | None = None
        for key in keys:
            if isinstance(key, dict) and key.get("kid") == key_id:
                matching_key = key
                break
        if matching_key is None:
            raise OidcError("The identity provider's signing key was not found.")

        try:
            signing_key = jwt.PyJWK.from_dict(matching_key, algorithm=algorithm).key
            claims = jwt.decode(
                id_token,
                signing_key,
                algorithms=[algorithm],
                audience=self.client_id,
                options={
                    "require": ["aud", "exp", "iat", "iss", "sub"],
                    "verify_iss": False,
                },
            )
        except (jwt.InvalidTokenError, jwt.PyJWKError) as error:
            raise OidcError("The identity provider returned an invalid ID token.") from error

        if claims.get("iss") not in {self.issuer, "accounts.google.com"}:
            raise OidcError("The identity response came from an unexpected issuer.")
        audience = claims.get("aud")
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != self.client_id:
            raise OidcError("The identity response was issued to an unexpected client.")
        return claims

    @staticmethod
    async def _response_json(
        response: aiohttp.ClientResponse,
        operation: str,
    ) -> dict[str, object]:
        if not response.ok:
            raise OidcError(f"The identity provider rejected the {operation}.")
        try:
            data = await response.json()
        except (aiohttp.ContentTypeError, ValueError) as error:
            raise OidcError(
                f"The identity provider returned an invalid {operation} response."
            ) from error
        if not isinstance(data, dict):
            raise OidcError(f"The identity provider returned an invalid {operation} response.")
        return data

    @staticmethod
    def _string_claim(data: dict[str, object], name: str) -> str:
        value = data.get(name)
        if not isinstance(value, str):
            raise OidcError(f"The identity provider did not publish {name}.")
        return value


def create_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
