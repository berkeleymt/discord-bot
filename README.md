# BMT Discord Bot

## Berkeley verification

The `/verify` slash command (or `?verify` prefix command) grants the BMT
`Verified` role after a user signs in through Google OpenID Connect. The flow
uses Authorization Code with PKCE, requires Google's signed `hd=berkeley.edu`
claim and a verified email, and stores only Google's opaque account identifier.

Create an OAuth 2.0 client with application type **Web application** in the
[Google Cloud credentials console](https://console.cloud.google.com/apis/credentials).
Configure the OAuth consent screen, publishing it for production or adding test
users during setup. Add this authorized redirect URI:

```text
https://YOUR_PUBLIC_HOST/oauth/callback
```

The app requests only the `openid` and `email` scopes. The `hd` authorization
parameter is only a sign-in hint; eligibility is enforced from the signed `hd`
claim in the ID token. This proves control of a Berkeley-managed Google account;
it does not distinguish students, employees, or other Berkeley account holders.

Set these environment variables:

| Variable | Description |
| --- | --- |
| `VERIFICATION_BASE_URL` | Public HTTPS origin serving the bot, without a trailing slash |
| `GOOGLE_OIDC_CLIENT_ID` | Google OAuth web client ID |
| `GOOGLE_OIDC_CLIENT_SECRET` | Google OAuth web client secret |
| `GOOGLE_HOSTED_DOMAIN` | Optional; defaults to `berkeley.edu` |
| `VERIFICATION_GUILD_ID` | Optional; defaults to the BMT server |
| `VERIFICATION_ROLE_ID` | Optional; defaults to the BMT `Verified` role |
| `PORT` | Optional HTTP listen port; defaults to `8080` |

The deployment must expose `PORT` at `VERIFICATION_BASE_URL`. A health endpoint
is available at `/healthz`. If `/verify` is not visible, synchronize application
commands in the deployment; `?verify` remains available as a prefix command.
