"""Submit reviews as a GitHub App ("<slug>[bot]") instead of your own login.

The app's private key comes from `github_app_key_cmd` on each post and is never stored by prr. It signs a
short JWT, which buys a one-hour installation token limited to the one repo and to pull requests.
Pending reviews stay on your own login: a pending review is visible only to its author, and nobody can
submit one the app holds.
"""

from __future__ import annotations

import jwt

from prr.github import GitHub

# what signing raises for a key that is not an unencrypted RSA PEM
KeyProblem = (jwt.PyJWTError, TypeError)

JWT_SECONDS = 120  # GitHub allows 10 minutes; the JWT is used at once, and gh's argv shows it


def bot_login(slug: str) -> str:
    return f"{slug}[bot]"


def search_login(slug: str) -> str:
    """How GitHub search names the app in reviewed-by: and author: qualifiers."""
    return f"app/{slug}"


def app_jwt(app_id: int, private_key: str, now: int) -> str:
    # iat 30 s in the past absorbs clock drift between this Mac and GitHub
    claims = {"iat": now - 30, "exp": now + JWT_SECONDS, "iss": str(app_id)}
    return jwt.encode(claims, private_key, algorithm="RS256")


def installation_client(gh: GitHub, slug: str, repo: str, private_key: str, now: int) -> GitHub:
    """`gh` acting as the app's installation on `repo`."""
    token = gh.installation_token(repo, app_jwt(gh.app_id(slug), private_key, now))
    return gh.for_token(token)
