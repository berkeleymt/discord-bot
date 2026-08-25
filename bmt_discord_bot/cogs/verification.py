import asyncio
import html
import logging
import os
import secrets
import time
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands
from google.auth.exceptions import GoogleAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from bmt_discord_bot import Bot, Context

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
STATE_TTL = 600  # seconds

BASE_URL = os.environ["VERIFICATION_BASE_URL"].rstrip("/")
GOOGLE_CLIENT_ID = os.environ["VERIFICATION_GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET = os.environ["VERIFICATION_GOOGLE_CLIENT_SECRET"]
GUILD_ID = int(os.environ["VERIFICATION_GUILD_ID"])
ROLE_ID = int(os.environ["VERIFICATION_ROLE_ID"])
HOSTED_DOMAIN = os.environ.get("VERIFICATION_HOSTED_DOMAIN", "berkeley.edu")
PORT = int(os.environ.get("VERIFICATION_PORT", "8080"))
REDIRECT_URI = f"{BASE_URL}/callback"


class Verification(commands.Cog):
    """Verifies Berkeley affiliation via Google Sign-In and grants a role."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.pending: dict[str, tuple[int, float]] = {}  # state -> (user_id, expires_at)
        self.session: aiohttp.ClientSession | None = None
        self.runner: web.AppRunner | None = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

        app = web.Application()
        app.add_routes([web.get("/callback", self.handle_callback)])
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "0.0.0.0", PORT)
        await site.start()
        logger.info("Verification web server listening on port %d", PORT)

    async def cog_unload(self):
        if self.runner is not None:
            await self.runner.cleanup()
        if self.session is not None:
            await self.session.close()

    def _new_state(self, user_id: int) -> str:
        now = time.time()
        self.pending = {s: v for s, v in self.pending.items() if v[1] > now}
        state = secrets.token_urlsafe(32)
        self.pending[state] = (user_id, now + STATE_TTL)
        return state

    def _pop_state(self, state: str) -> int | None:
        user_id, expires_at = self.pending.pop(state, (None, 0.0))
        return user_id if expires_at > time.time() else None

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.cooldown(2, 60, commands.BucketType.user)
    async def verify(self, ctx: Context):
        """Verify your Berkeley Google account to get the Verified role."""

        if ctx.guild.id != GUILD_ID:
            await ctx.send("Verification is not set up in this server.", ephemeral=True)
            return

        role = ctx.guild.get_role(ROLE_ID)
        if role is not None and role in ctx.author.roles:
            await ctx.send("You're already verified!", ephemeral=True)
            return

        query = urlencode(
            {
                "client_id": GOOGLE_CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "scope": "openid email",
                "hd": HOSTED_DOMAIN,
                "prompt": "select_account",
                "state": self._new_state(ctx.author.id),
            }
        )
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label="Sign in with Berkeley Google", url=f"{GOOGLE_AUTH_URL}?{query}"
            )
        )
        message = (
            f"Sign in with your **@{HOSTED_DOMAIN}** Google account to get verified. "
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

    async def handle_callback(self, request: web.Request) -> web.Response:
        assert self.session is not None

        user_id = self._pop_state(request.query.get("state", ""))
        if user_id is None:
            return self._page(
                "Link expired",
                "This verification link is invalid or has expired. "
                "Run /verify again in Discord to get a new one.",
                400,
            )
        code = request.query.get("code")
        if not code:
            return self._page(
                "Sign-in canceled",
                "Google sign-in didn't complete. Run /verify again in Discord to retry.",
                400,
            )

        async with self.session.post(
            GOOGLE_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": REDIRECT_URI,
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

        try:
            claims = await asyncio.to_thread(
                google_id_token.verify_oauth2_token,
                token_data.get("id_token", ""),
                google_requests.Request(),
                audience=GOOGLE_CLIENT_ID,
            )
        except (ValueError, GoogleAuthError):
            logger.exception("Received invalid id_token from Google")
            return self._page(
                "Verification failed",
                "Something went wrong during sign-in. Run /verify again in Discord to retry.",
                502,
            )

        email = claims.get("email", "(unknown)")
        if claims.get("hd") != HOSTED_DOMAIN or claims.get("email_verified") is not True:
            return self._page(
                "Wrong account",
                f"{email} is not a @{HOSTED_DOMAIN} account. "
                f"Pick your Berkeley account instead, then run /verify again.",
                403,
            )

        guild = self.bot.get_guild(GUILD_ID)
        member = guild and guild.get_member(user_id)
        role = guild and guild.get_role(ROLE_ID)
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
