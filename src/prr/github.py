"""Everything GitHub goes through the gh CLI and your existing gh login."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

from prr.gitops import valid_repo

PR_FIELDS = "number,title,body,url,author,baseRefName,baseRefOid,headRefOid,isDraft,state,changedFiles,additions,deletions,labels"
SEARCH_FIELDS = "repository,number,title,url,author,isDraft,updatedAt,labels"
_URL = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/([0-9]+)(?:/.*)?$")


class GhError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReviewState:
    reviewed: bool  # one of the logins submitted a review
    open_commit: str  # commit of a review still unresolved (Request changes or Comment, not approved since), else ""


def parse_target(target: str, default_repo: str | None) -> tuple[str, int]:
    """'123', 'owner/repo#123' or a PR URL -> (repo, number). Raises ValueError."""
    t = target.strip()
    if t.startswith("https://"):
        m = _URL.match(re.split(r"[?#]", t, maxsplit=1)[0])
        if not m:
            raise ValueError(f"not a pull request URL: {target}")
        repo, num = f"{m.group(1)}/{m.group(2)}", m.group(3)
    elif "#" in t:
        repo, num = t.split("#", 1)
    else:
        repo, num = default_repo or "", t
    if not num.isdigit():
        raise ValueError(f"bad pull request number: {num!r}")
    if not repo:
        raise ValueError(f"cannot tell which repo PR {num} belongs to: use owner/repo#{num} or -R owner/repo")
    if not valid_repo(repo):
        raise ValueError(f"bad repository name: {repo!r}")
    return repo, int(num)


@dataclass
class GitHub:
    gh: str = "gh"
    config_dir: str = ""  # GH_CONFIG_DIR of this login; "" = whatever the environment selects
    token: str = field(default="", repr=False)  # a GitHub App installation token; wins over the gh login

    def for_config(self, config_dir: str) -> GitHub:
        """The same client signed in through another gh config folder (another token or account)."""
        return replace(self, config_dir=config_dir)

    def for_token(self, token: str) -> GitHub:
        """The same client acting with an installation token instead of the gh login."""
        return replace(self, token=token)

    def _run(self, *args: str, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        env = None
        if self.config_dir or self.token:
            env = {**os.environ, **({"GH_CONFIG_DIR": self.config_dir} if self.config_dir else {}),
                   **({"GH_TOKEN": self.token} if self.token else {})}
        p = subprocess.run([self.gh, *args], capture_output=True, text=True, input=input_text, env=env,
                           stdin=None if input_text is not None else subprocess.DEVNULL)
        if check and p.returncode != 0:
            raise GhError(f"gh {' '.join(args[:2])} failed: {(p.stderr or p.stdout).strip()[:300]}")
        return p

    def auth_ok(self) -> bool:
        return self._run("auth", "status", check=False).returncode == 0

    def whoami(self) -> str:
        return self._run("api", "user", "-q", ".login").stdout.strip()

    def repo_of_cwd(self) -> str | None:
        p = self._run("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner", check=False)
        if p.returncode != 0:
            return None
        return p.stdout.strip() or None

    def repo_visibility(self, repo: str) -> str:
        if not valid_repo(repo):
            raise ValueError(f"bad repository name: {repo!r}")
        p = self._run("api", f"repos/{repo}", "-q", ".private")
        return "private" if p.stdout.strip().lower() == "true" else "public"

    def pr_view(self, repo: str, number: int) -> dict:
        p = self._run("pr", "view", str(number), "-R", repo, "--json", PR_FIELDS)
        data = json.loads(p.stdout)
        if not str(data.get("url", "")).startswith("https://github.com/"):
            raise GhError(f"unexpected PR url from gh: {data.get('url')!r}")
        return data

    def clone_bare(self, repo: str, dest: Path) -> None:
        self._run("repo", "clone", f"https://github.com/{repo}.git", str(dest), "--", "--bare", "--filter=blob:none", "--quiet")

    def search(self, *flags: str) -> list[dict]:
        p = self._run("search", "prs", *flags, "--state=open", "-L", "50", "--json", SEARCH_FIELDS)
        return json.loads(p.stdout or "[]")

    def review_state(self, repo: str, number: int, logins: list[str]) -> ReviewState:
        """Submitted reviews by `logins` on a PR. GitHub keeps each reviewer's state apart, and so does this."""
        if not valid_repo(repo):
            raise ValueError(f"bad repository name: {repo!r}")
        mine = {login.casefold() for login in logins}
        p = self._run("api", f"repos/{repo}/pulls/{number}/reviews?per_page=100")
        last: dict[str, str] = {}  # login -> commit of its unresolved review, "" once approved or dismissed
        for r in json.loads(p.stdout or "[]"):
            login = str((r.get("user") or {}).get("login") or "").casefold()
            if login not in mine:
                continue
            state = r.get("state")
            if state in ("APPROVED", "DISMISSED"):
                last[login] = ""
            elif state in ("CHANGES_REQUESTED", "COMMENTED"):
                last[login] = str(r.get("commit_id") or "")
        return ReviewState(reviewed=bool(last), open_commit=next((c for c in last.values() if c), ""))

    def app_id(self, slug: str) -> int:
        """A GitHub App's numeric id, from its public page."""
        return int(self._run("api", f"apps/{slug}", "-q", ".id").stdout.strip())

    def installation_token(self, repo: str, app_jwt: str) -> str:
        """A one-hour token of the app's installation on `repo`, limited to that repo and to pull requests.

        The JWT rides on gh's command line, where other local processes can read it: keep it short-lived.
        """
        if not valid_repo(repo):
            raise ValueError(f"bad repository name: {repo!r}")
        bearer = ("-H", f"Authorization: Bearer {app_jwt}")
        p = self._run("api", f"repos/{repo}/installation", *bearer, "-q", ".id", check=False)
        if p.returncode != 0:
            raise GhError(f"the GitHub App is not installed on {repo}, or its key is wrong: "
                          f"{(p.stderr or p.stdout).strip()[:200]}")
        scope = {"repositories": [repo.split("/", 1)[1]], "permissions": {"pull_requests": "write"}}
        p = self._run("api", "-X", "POST", f"app/installations/{p.stdout.strip()}/access_tokens", *bearer,
                      "--input", "-", "-q", ".token", input_text=json.dumps(scope))
        token = p.stdout.strip()
        if not token:  # an empty token would make gh fall back to your login while the log names the app
            raise GhError(f"GitHub returned no installation token for {repo}")
        return token

    def create_review(self, repo: str, number: int, payload: dict) -> tuple[bool, str]:
        p = self._run("api", "-X", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input", "-",
                      input_text=json.dumps(payload), check=False)
        return p.returncode == 0, (p.stderr or p.stdout).strip()[:400]

    def comment(self, repo: str, number: int, body_file: Path) -> None:
        self._run("pr", "comment", str(number), "-R", repo, "--body-file", str(body_file))
