import asyncio
from dataclasses import dataclass

from google.auth import exceptions as google_auth_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from google_auth_oauthlib.flow import Flow
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"


class OidcError(Exception):
    pass


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    hosted_domain: str | None
    email_verified: bool


class GoogleOidcClient:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        hosted_domain: str,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.hosted_domain = hosted_domain

    def authorization_url(
        self,
        *,
        state: str,
        nonce: str,
        code_verifier: str,
    ) -> str:
        try:
            flow = self._flow(state=state, code_verifier=code_verifier)
            try:
                url, returned_state = flow.authorization_url(
                    access_type="online",
                    nonce=nonce,
                    hd=self.hosted_domain,
                    prompt="select_account",
                )
            finally:
                flow.oauth2session.close()
        except ValueError as error:
            raise OidcError("Google sign-in could not be started.") from error
        if returned_state != state:
            raise OidcError("Google sign-in returned an unexpected state.")
        return url

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        nonce: str,
        state: str,
    ) -> GoogleIdentity:
        try:
            id_token = await asyncio.to_thread(
                self._fetch_id_token,
                code,
                code_verifier,
                state,
            )
            claims = await asyncio.to_thread(
                self._verify_id_token,
                id_token,
                self.client_id,
            )
        except (
            google_auth_exceptions.GoogleAuthError,
            OAuth2Error,
            RequestException,
            ValueError,
        ) as error:
            raise OidcError("Google returned an invalid identity response.") from error

        if claims.get("nonce") != nonce:
            raise OidcError("The identity response did not match this verification request.")
        subject = claims.get("sub")
        if not isinstance(subject, str):
            raise OidcError("The identity response was missing required claims.")
        audience = claims.get("aud")
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != self.client_id:
            raise OidcError("The identity response was issued to an unexpected client.")
        hosted_domain_claim = claims.get("hd")
        hosted_domain = hosted_domain_claim if isinstance(hosted_domain_claim, str) else None

        return GoogleIdentity(
            subject=subject,
            hosted_domain=hosted_domain,
            email_verified=claims.get("email_verified") is True,
        )

    def _flow(self, *, state: str, code_verifier: str) -> Flow:
        return Flow.from_client_config(
            {
                "web": {
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "auth_uri": GOOGLE_AUTH_URI,
                    "token_uri": GOOGLE_TOKEN_URI,
                }
            },
            scopes=["openid", "email"],
            state=state,
            redirect_uri=self.redirect_uri,
            code_verifier=code_verifier,
        )

    def _fetch_id_token(self, code: str, code_verifier: str, state: str) -> str:
        flow = self._flow(state=state, code_verifier=code_verifier)
        try:
            token = flow.fetch_token(code=code, timeout=15)
        finally:
            flow.oauth2session.close()
        id_token = token.get("id_token")
        if not isinstance(id_token, str):
            raise OidcError("Google did not return an ID token.")
        return id_token

    @staticmethod
    def _verify_id_token(id_token: str, client_id: str) -> dict[str, object]:
        request = google_requests.Request()
        try:
            return dict(google_id_token.verify_oauth2_token(id_token, request, client_id))
        finally:
            request.session.close()
