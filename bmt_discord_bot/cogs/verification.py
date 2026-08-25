import hashlib
import html
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import aiohttp
import asyncpg
import discord
from aiohttp import web
from discord.ext import commands

from bmt_discord_bot import Bot
from bmt_discord_bot.oidc import (
    GoogleIdentity,
    GoogleOidcClient,
    OidcError,
    create_code_challenge,
)

logger = logging.getLogger(__name__)

DEFAULT_GUILD_ID = 786701065856221205
DEFAULT_VERIFIED_ROLE_ID = 787468481431339049
DEFAULT_OIDC_ISSUER = "https://accounts.google.com"
DEFAULT_HOSTED_DOMAIN = "berkeley.edu"
SESSION_TTL = timedelta(minutes=10)


@dataclass(frozen=True)
class VerificationConfig:
    base_url: str
    client_id: str
    client_secret: str
    guild_id: int
    role_id: int
    issuer: str
    hosted_domain: str
    port: int

    @classmethod
    def from_environment(cls) -> "VerificationConfig | None":
        base_url = os.environ.get("VERIFICATION_BASE_URL")
        client_id = os.environ.get("GOOGLE_OIDC_CLIENT_ID")
        client_secret = os.environ.get("GOOGLE_OIDC_CLIENT_SECRET")
        if not base_url or not client_id or not client_secret:
            return None
        parsed_base_url = urlsplit(base_url)
        is_loopback = parsed_base_url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed_base_url.netloc
            or parsed_base_url.username is not None
            or parsed_base_url.password is not None
            or parsed_base_url.query
            or parsed_base_url.fragment
            or parsed_base_url.path not in {"", "/"}
            or (
                parsed_base_url.scheme != "https"
                and not (parsed_base_url.scheme == "http" and is_loopback)
            )
        ):
            raise ValueError("VERIFICATION_BASE_URL must be an HTTPS origin")

        return cls(
            base_url=base_url.rstrip("/"),
            client_id=client_id,
            client_secret=client_secret,
            guild_id=int(os.environ.get("VERIFICATION_GUILD_ID", DEFAULT_GUILD_ID)),
            role_id=int(os.environ.get("VERIFICATION_ROLE_ID", DEFAULT_VERIFIED_ROLE_ID)),
            issuer=os.environ.get("GOOGLE_OIDC_ISSUER", DEFAULT_OIDC_ISSUER),
            hosted_domain=os.environ.get("GOOGLE_HOSTED_DOMAIN", DEFAULT_HOSTED_DOMAIN).casefold(),
            port=int(os.environ.get("PORT", "8080")),
        )

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}/oauth/callback"


class Verification(commands.Cog):
    """Verifies a Berkeley Google account and grants the Verified role."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.config = VerificationConfig.from_environment()
        self.http_session: aiohttp.ClientSession | None = None
        self.runner: web.AppRunner | None = None
        self.oidc: GoogleOidcClient | None = None

    async def cog_load(self):
        if self.config is None:
            logger.warning(
                "Berkeley Google verification is disabled; set VERIFICATION_BASE_URL, "
                "GOOGLE_OIDC_CLIENT_ID, and GOOGLE_OIDC_CLIENT_SECRET to enable it"
            )
            return

        timeout = aiohttp.ClientTimeout(total=15)
        self.http_session = aiohttp.ClientSession(timeout=timeout)
        self.oidc = GoogleOidcClient(
            session=self.http_session,
            issuer=self.config.issuer,
            client_id=self.config.client_id,
            client_secret=self.config.client_secret,
            redirect_uri=self.config.redirect_uri,
            hosted_domain=self.config.hosted_domain,
        )

        app = web.Application()
        app.add_routes(
            [
                web.get("/healthz", self.health),
                web.get("/verify/{token}", self.begin_verification),
                web.get("/oauth/callback", self.finish_verification),
            ]
        )
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "0.0.0.0", self.config.port)
        await site.start()
        logger.info("Berkeley Google verification server listening on port %d", self.config.port)

    async def cog_unload(self):
        if self.runner is not None:
            await self.runner.cleanup()
        if self.http_session is not None:
            await self.http_session.close()

    @commands.hybrid_command()
    @commands.cooldown(2, 60, commands.BucketType.user)
    @commands.guild_only()
    async def verify(self, ctx):
        """Verify your Berkeley Google account."""

        if self.config is None:
            await ctx.send(
                "Berkeley verification is not configured yet.",
                ephemeral=ctx.interaction is not None,
            )
            return
        if ctx.guild.id != self.config.guild_id:
            await ctx.send(
                "Berkeley verification is not enabled in this server.",
                ephemeral=ctx.interaction is not None,
            )
            return

        role = ctx.guild.get_role(self.config.role_id)
        if role is None or not role.is_assignable():
            await ctx.send(
                "The Verified role is not available. Please contact a server admin.",
                ephemeral=ctx.interaction is not None,
            )
            return
        if role in ctx.author.roles:
            await ctx.send(
                "You already have the Verified role.",
                ephemeral=ctx.interaction is not None,
            )
            return

        token = secrets.token_urlsafe(32)
        token_hash = self._digest(token)
        expires_at = datetime.now(UTC) + SESSION_TTL
        async with self.bot.database.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                """
                    DELETE FROM verification_sessions
                    WHERE expires_at <= NOW()
                        OR (discord_user_id = $1 AND guild_id = $2)
                    """,
                ctx.author.id,
                ctx.guild.id,
            )
            await connection.execute(
                """
                    INSERT INTO verification_sessions (
                        token_hash,
                        discord_user_id,
                        guild_id,
                        expires_at
                    )
                    VALUES ($1, $2, $3, $4)
                    """,
                token_hash,
                ctx.author.id,
                ctx.guild.id,
                expires_at,
            )

        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label="Verify with Berkeley Google",
                style=discord.ButtonStyle.link,
                url=f"{self.config.base_url}/verify/{token}",
            )
        )
        message = (
            "Sign in with your Berkeley Google account to receive the Verified role. "
            "This link expires in 10 minutes."
        )
        if ctx.interaction is not None:
            await ctx.send(message, view=view, ephemeral=True)
            return
        try:
            await ctx.author.send(message, view=view)
        except discord.Forbidden:
            await ctx.send("I could not DM you. Enable server member DMs and run `?verify` again.")
            return
        await ctx.send("I sent your private Berkeley verification link by DM.")

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def begin_verification(self, request: web.Request) -> web.StreamResponse:
        if self.config is None or self.oidc is None:
            return self._page("Verification unavailable", "Verification is not configured.", 503)

        raw_token = request.match_info["token"]
        if len(raw_token) > 128:
            return self._invalid_session_page()

        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        record = await self.bot.database.pool.fetchrow(
            """
            UPDATE verification_sessions
            SET state_hash = $1, code_verifier = $2, nonce = $3
            WHERE token_hash = $4
                AND completed_at IS NULL
                AND expires_at > NOW()
            RETURNING discord_user_id
            """,
            self._digest(state),
            code_verifier,
            nonce,
            self._digest(raw_token),
        )
        if record is None:
            return self._invalid_session_page()

        try:
            authorization_url = await self.oidc.authorization_url(
                state=state,
                nonce=nonce,
                code_challenge=create_code_challenge(code_verifier),
            )
        except (aiohttp.ClientError, OidcError):
            logger.exception("Failed to begin Google verification")
            return self._page(
                "Verification unavailable",
                "Google could not be reached. Please try again shortly.",
                502,
            )
        redirect = web.HTTPFound(authorization_url)
        redirect.headers["Cache-Control"] = "no-store"
        raise redirect

    async def finish_verification(self, request: web.Request) -> web.Response:
        if self.config is None or self.oidc is None:
            return self._page("Verification unavailable", "Verification is not configured.", 503)
        if request.query.get("error") is not None:
            return self._page(
                "Verification canceled",
                "Google sign-in was canceled. You can return to Discord and run /verify again.",
                400,
            )

        state = request.query.get("state")
        code = request.query.get("code")
        if not state or not code or len(state) > 128 or len(code) > 4096:
            return self._invalid_session_page()

        session = await self.bot.database.pool.fetchrow(
            """
            SELECT token_hash, discord_user_id, guild_id, code_verifier, nonce
            FROM verification_sessions
            WHERE state_hash = $1
                AND completed_at IS NULL
                AND expires_at > NOW()
            """,
            self._digest(state),
        )
        if (
            session is None
            or not isinstance(session["code_verifier"], str)
            or not isinstance(session["nonce"], str)
        ):
            return self._invalid_session_page()

        try:
            identity = await self.oidc.exchange_code(
                code=code,
                code_verifier=session["code_verifier"],
                nonce=session["nonce"],
            )
        except (aiohttp.ClientError, OidcError):
            logger.exception("Google verification failed")
            return self._page(
                "Verification failed",
                "Google could not verify this request. Return to Discord and run /verify again.",
                400,
            )

        if (
            identity.hosted_domain is None
            or identity.hosted_domain.casefold() != self.config.hosted_domain
            or not identity.email_verified
        ):
            return self._page(
                "Not eligible",
                "Sign in with a verified Berkeley-managed Google account.",
                403,
            )

        try:
            await self._grant_verified_role(
                identity=identity,
                token_hash=session["token_hash"],
                discord_user_id=session["discord_user_id"],
                guild_id=session["guild_id"],
            )
        except IdentityAlreadyLinked:
            return self._page(
                "Account already linked",
                "This Google or Discord account is already linked to another account.",
                409,
            )
        except VerificationTargetUnavailable:
            return self._page(
                "Could not grant role",
                "The Discord account or Verified role is unavailable. Please contact a server admin.",
                503,
            )
        except (asyncpg.PostgresError, discord.HTTPException):
            logger.exception("Failed to grant Verified role")
            return self._page(
                "Could not grant role",
                "The Verified role could not be granted. Return to Discord and try again.",
                503,
            )

        return self._page(
            "Verification complete",
            "Your Berkeley Google account is verified and the Discord role has been granted.",
            200,
        )

    async def _grant_verified_role(
        self,
        *,
        identity: GoogleIdentity,
        token_hash: bytes,
        discord_user_id: int,
        guild_id: int,
    ):
        if self.config is None or guild_id != self.config.guild_id:
            raise VerificationTargetUnavailable

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise VerificationTargetUnavailable
        role = guild.get_role(self.config.role_id)
        if role is None:
            raise VerificationTargetUnavailable
        try:
            member = guild.get_member(discord_user_id) or await guild.fetch_member(discord_user_id)
        except discord.NotFound as error:
            raise VerificationTargetUnavailable from error

        subject_lock = f"verification-subject:{guild_id}:{identity.issuer}:{identity.subject}"
        user_lock = f"verification-user:{guild_id}:{discord_user_id}"
        async with self.bot.database.pool.acquire() as connection, connection.transaction():
            for lock_key in sorted((subject_lock, user_lock)):
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    lock_key,
                )

            subject_owner = await connection.fetchval(
                """
                    SELECT discord_user_id
                    FROM verified_identities
                    WHERE issuer = $1 AND subject = $2 AND guild_id = $3
                    """,
                identity.issuer,
                identity.subject,
                guild_id,
            )
            user_identity = await connection.fetchrow(
                """
                    SELECT issuer, subject
                    FROM verified_identities
                    WHERE discord_user_id = $1 AND guild_id = $2
                    """,
                discord_user_id,
                guild_id,
            )
            if subject_owner not in (None, discord_user_id) or (
                user_identity is not None
                and (
                    user_identity["issuer"] != identity.issuer
                    or user_identity["subject"] != identity.subject
                )
            ):
                raise IdentityAlreadyLinked

            if role not in member.roles:
                await member.add_roles(role, reason="Verified Berkeley-managed Google account")

            await connection.execute(
                """
                    INSERT INTO verified_identities (
                        issuer,
                        subject,
                        discord_user_id,
                        guild_id
                    )
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (issuer, subject, guild_id)
                    DO UPDATE SET verified_at = NOW()
                    """,
                identity.issuer,
                identity.subject,
                discord_user_id,
                guild_id,
            )
            await connection.execute(
                """
                    UPDATE verification_sessions
                    SET completed_at = NOW()
                    WHERE token_hash = $1
                    """,
                token_hash,
            )

        logger.info("Granted Verified role to Discord user %d", discord_user_id)

    @staticmethod
    def _digest(value: str) -> bytes:
        return hashlib.sha256(value.encode()).digest()

    @classmethod
    def _invalid_session_page(cls) -> web.Response:
        return cls._page(
            "Invalid verification link",
            "This link is invalid, expired, or already used. Return to Discord and run /verify again.",
            400,
        )

    @staticmethod
    def _page(title: str, message: str, status: int) -> web.Response:
        body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 36rem; margin: 15vh auto; padding: 1.5rem; color: #222; }}
    main {{ border: 1px solid #ddd; border-radius: 0.75rem; padding: 1.5rem; }}
  </style>
</head>
<body>
  <main>
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(message)}</p>
  </main>
</body>
</html>"""
        return web.Response(
            text=body,
            status=status,
            content_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )


class IdentityAlreadyLinked(Exception):
    pass


class VerificationTargetUnavailable(Exception):
    pass


async def setup(bot: Bot):
    await bot.add_cog(Verification(bot))
