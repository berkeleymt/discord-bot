# bmt-discord-bot

Discord bot for the Berkeley Math Tournament.

## Berkeley verification

The `verification` cog replaces the third-party EmailBot: members run `/verify`
and sign in with their `@berkeley.edu` Google account to receive the Verified
role. Google Workspace membership is checked via the `hd` claim on the ID
token; no database state is used — the verification link carries an
HMAC-signed token tied to the member's Discord ID (10 minute expiry).

Setup:

1. In Google Cloud Console, create an OAuth client ID (type "Web application")
   with authorized redirect URI `$VERIFICATION_BASE_URL/callback`.
2. Expose the bot's web server (default port 8080) at `VERIFICATION_BASE_URL`
   over HTTPS.
3. Set the environment variables below. The cog is disabled if they're unset.

| Variable | Description |
| --- | --- |
| `VERIFICATION_BASE_URL` | Public HTTPS origin of the verification server, no trailing slash |
| `VERIFICATION_GOOGLE_CLIENT_ID` | Google OAuth client ID |
| `VERIFICATION_GOOGLE_CLIENT_SECRET` | Google OAuth client secret |
| `VERIFICATION_STATE_SECRET` | Random secret for signing links (`openssl rand -hex 32`) |
| `VERIFICATION_GUILD_ID` | Discord server ID |
| `VERIFICATION_ROLE_ID` | Role to grant on success |
| `VERIFICATION_HOSTED_DOMAIN` | Workspace domain to require (default `berkeley.edu`) |
| `VERIFICATION_PORT` | Web server port (default `8080`) |
