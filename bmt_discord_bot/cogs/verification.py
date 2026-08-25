import base64
import hashlib
import hmac
import html
import json
import logging
import os
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
STATE_TTL = 600  # seconds


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


@dataclass(frozen=True)
class Config:
    base_url: str
    client_id: str
    client_secret: str
    state_secret: bytes
    guild_id: int
    role_id: int
    hosted_domain: str
    port: int

    @classmethod
    def from_environment(cls) -> "Config | None":
        try:
            return cls(
                base_url=os.environ["VERIFICATION_BASE_URL"].rstrip("/"),
                client_id=os.environ["VERIFICATION_GOOGLE_CLIENT_ID"],
                client_secret=os.environ["VERIFICATION_GOOGLE_CLIENT_SECRET"],
                state_secret=os.environ["VERIFICATION_STATE_SECRET"].encode(),
                guild_id=int(os.environ["VERIFICATION_GUILD_ID"]),
                role_id=int(os.environ["VERIFICATION_ROLE_ID"]),
                hosted_domain=os.environ.get("VERIFICATION_HOSTED_DOMAIN", "berkeley.edu"),
                port=int(os.environ.get("VERIFICATION_PORT", "8080")),
            )
        except KeyError:
            return None

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}/callback"


class Verification(commands.Cog):
    """Verifies Berkeley affiliation via Google Sign-In and grants a role."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.from_environment()
        self.session: aiohttp.ClientSession | None = None
        self.runner: web.AppRunner | None = None

    async def cog_load(self):
        if self.config is None:
            logger.warning("Verification disabled; VERIFICATION_* env vars are not set")
            return

        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

        app = web.Application()
        app.add_routes(
            [
                web.get("/verify", self.handle_verify),
                web.get("/callback", self.handle_callback),
            ]
        )
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "0.0.0.0", self.config.port)
        await site.start()
        logger.info("Verification web server listening on port %d", self.config.port)

    async def cog_unload(self):
        if self.runner is not None:
            await self.runner.cleanup()
        if self.session is not None:
            await self.session.close()

    # State tokens: base64(json{uid, exp}) + "." + base64(hmac-sha256)

    def _sign_state(self, user_id: int) -> str:
        assert self.config is not None
        payload = _b64encode(
            json.dumps({"uid": user_id, "exp": int(time.time()) + STATE_TTL}).encode()
        )
        mac = hmac.new(self.config.state_secret, payload.encode(), hashlib.sha256).digest()
        return f"{payload}.{_b64encode(mac)}"

    def _check_state(self, state: str) -> int | None:
        assert self.config is not None
        if len(state) > 512:
            return None
        try:
            payload, mac = state.split(".")
            expected = hmac.new(self.config.state_secret, payload.encode(), hashlib.sha256)
            if not hmac.compare_digest(expected.digest(), _b64decode(mac)):
                return None
            claims = json.loads(_b64decode(payload))
            if not isinstance(claims["uid"], int) or claims["exp"] < time.time():
                return None
            return claims["uid"]
        except (ValueError, KeyError, TypeError):
            return None

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def verify(self, ctx):
        """Verify your Berkeley Google account to get the Verified role."""

        if self.config is None or ctx.guild.id != self.config.guild_id:
            await ctx.send("Verification is not set up in this server.", ephemeral=True)
            return

        role = ctx.guild.get_role(self.config.role_id)
        if role is not None and role in ctx.author.roles:
            await ctx.send("You're already verified!", ephemeral=True)
            return

        url = f"{self.config.base_url}/verify?state={self._sign_state(ctx.author.id)}"
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Sign in with Berkeley Google", url=url))
        message = (
            f"Sign in with your **@{self.config.hosted_domain}** Google account to get verified. "
            "This link is tied to your Discord account and expires in 10 minutes."
        )
        if ctx.interaction is not None:
            await ctx.send(message, view=view, ephemeral=True)
        else:
            try:
                await ctx.author.send(message, view=view)
            except discord.Forbidden:
                await ctx.send("I couldn't DM you — enable DMs from server members and retry.")
                return
            await ctx.send("Check your DMs for a verification link!")

    async def handle_verify(self, request: web.Request) -> web.StreamResponse:
        assert self.config is not None
        state = request.query.get("state", "")
        if self._check_state(state) is None:
            return self._page(
                "Link expired",
                "This verification link is invalid or has expired. "
                "Run /verify again in Discord to get a new one.",
                400,
            )
        query = urlencode(
            {
                "client_id": self.config.client_id,
                "redirect_uri": self.config.redirect_uri,
                "response_type": "code",
                "scope": "openid email",
                "hd": self.config.hosted_domain,
                "prompt": "select_account",
                "state": state,
            }
        )
        raise web.HTTPFound(f"{GOOGLE_AUTH_URL}?{query}", headers={"Cache-Control": "no-store"})

    async def handle_callback(self, request: web.Request) -> web.Response:
        assert self.config is not None and self.session is not None

        user_id = self._check_state(request.query.get("state", ""))
        if user_id is None:
            return self._page(
                "Link expired",
                "This verification link is invalid or has expired. "
                "Run /verify again in Discord to get a new one.",
                400,
            )
        code = request.query.get("code")
        if not code or len(code) > 4096:
            return self._page(
                "Sign-in canceled",
                "Google sign-in didn't complete. Run /verify again in Discord to retry.",
                400,
            )

        # The ID token comes straight from Google's token endpoint over TLS,
        # so its claims are trusted without local signature verification.
        async with self.session.post(
            GOOGLE_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                "redirect_uri": self.config.redirect_uri,
            },
        ) as response:
            if not response.ok:
                logger.warning("Token exchange failed: %s", await response.text())
                return self._page(
                    "Verification failed",
                    "Google rejected the sign-in. Run /verify again in Discord to retry.",
                    400,
                )
            token_data = await response.json()

        claims = self._decode_id_token(token_data.get("id_token", ""))
        if claims is None or claims.get("aud") != self.config.client_id:
            logger.error("Received malformed or mismatched id_token from Google")
            return self._page(
                "Verification failed",
                "Something went wrong during sign-in. Run /verify again in Discord to retry.",
                502,
            )

        email = claims.get("email", "(unknown)")
        if (
            claims.get("hd") != self.config.hosted_domain
            or claims.get("email_verified") is not True
        ):
            return self._page(
                "Wrong account",
                f"{email} is not a @{self.config.hosted_domain} account. "
                f"Pick your Berkeley account instead, then run /verify again.",
                403,
            )

        guild = self.bot.get_guild(self.config.guild_id)
        member = guild and guild.get_member(user_id)
        role = guild and guild.get_role(self.config.role_id)
        if not member or not role:
            return self._page(
                "Could not grant role",
                "Your account was verified, but you don't seem to be in the server anymore. "
                "Please contact a moderator.",
                409,
            )
        try:
            await member.add_roles(role, reason=f"Verified Berkeley Google account: {email}")
        except discord.HTTPException:
            logger.exception("Failed to assign verified role to %d", user_id)
            return self._page(
                "Could not grant role",
                "Your account was verified, but assigning the role failed. "
                "Please contact a moderator.",
                500,
            )

        logger.info("Verified %d as %s", user_id, email)
        return self._page(
            "Verified!",
            "Your Berkeley account has been verified and your role has been assigned. "
            "You can close this tab and head back to Discord.",
            200,
        )

    @staticmethod
    def _decode_id_token(id_token: str) -> dict | None:
        try:
            _, payload, _ = id_token.split(".")
            claims = json.loads(_b64decode(payload))
            return claims if isinstance(claims, dict) else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _page(title: str, message: str, status: int) -> web.Response:
        body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} · BMT Discord</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #f5f5f5; display: flex;
           align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
    main {{ background: white; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,.08);
           padding: 2.5rem; max-width: 26rem; text-align: center; }}
    h1 {{ color: #003262; margin-top: 0; }}
    p {{ color: #444; line-height: 1.5; }}
  </style>
</head>
<body><main><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p></main></body>
</html>"""
        return web.Response(
            text=body,
            status=status,
            content_type="text/html",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )


async def setup(bot):
    await bot.add_cog(Verification(bot))
