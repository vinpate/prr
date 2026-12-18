"""Read Sentry issues through its REST API with an org-read auth token. Nothing here writes to Sentry."""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

LEVELS = "level:[fatal,error]"
CLOSED = ("resolved", "ignored", "muted")
MAX_PAGES = 10  # 100 issues each; a burst beyond this waits for the next run
_NEXT = re.compile(r'<([^>]+)>;\s*rel="next";\s*results="true"')


class SentryError(RuntimeError):
    pass


class SentryNotFound(SentryError):
    """The issue is gone (deleted or merged away)."""


@dataclass(frozen=True)
class Issue:
    id: str
    short_id: str
    title: str
    level: str
    project: str
    url: str
    status: str
    first_seen: str  # ISO 8601, as Sentry sends it

    @property
    def closed(self) -> bool:
        return self.status in CLOSED


def parse_issue(raw: dict) -> Issue:
    return Issue(
        id=str(raw.get("id", "")),
        short_id=str(raw.get("shortId") or raw.get("id", "")),
        title=str(raw.get("title") or ""),
        level=str(raw.get("level") or ""),
        project=str((raw.get("project") or {}).get("slug") or ""),
        url=str(raw.get("permalink") or ""),
        status=str(raw.get("status") or ""),
        first_seen=str(raw.get("firstSeen") or ""),
    )


def issues_query(projects: list[str], since: str) -> str:
    """Unresolved crashes and errors first seen at or after `since` (ISO 8601), in the given projects or all."""
    scope = f" project:[{','.join(projects)}]" if projects else ""
    return f"is:unresolved {LEVELS} firstSeen:>={since}{scope}"


def next_page(link_header: str) -> str:
    m = _NEXT.search(link_header or "")
    return m.group(1) if m else ""


class Sentry:
    def __init__(self, token: str, org: str, base: str = "https://sentry.io"):
        self.token, self.org, self.base = token, org, base.rstrip("/")

    def _url(self, path: str, params: dict[str, str] | None = None) -> str:
        url = f"{self.base}/api/0/organizations/{urllib.parse.quote(self.org)}/{path}"
        return url + ("?" + urllib.parse.urlencode(params) if params else "")

    def _get(self, url: str) -> tuple[object, str]:
        """(decoded JSON, Link header)."""
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})  # noqa: S310 - https base
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
                return json.loads(r.read().decode()), r.headers.get("Link", "")
        except urllib.error.HTTPError as e:
            cls = SentryNotFound if e.code == 404 else SentryError
            raise cls(f"Sentry answered {e.code}") from e
        except (OSError, http.client.HTTPException, ValueError) as e:  # URLError and timeouts are OSErrors
            raise SentryError(f"could not read Sentry: {type(e).__name__}") from e

    def new_issues(self, projects: list[str], since: str) -> list[Issue]:
        """Oldest first, so a capped run opens the earliest and the rest stay due."""
        url = self._url("issues/", {"query": issues_query(projects, since), "sort": "new", "limit": "100"})
        out: list[Issue] = []
        for _ in range(MAX_PAGES):
            data, link = self._get(url)
            if not isinstance(data, list):
                raise SentryError("Sentry's issue list was not a list")
            out += [parse_issue(x) for x in data if isinstance(x, dict)]
            url = next_page(link)
            if not url:
                break
        return sorted(out, key=lambda i: i.first_seen)

    def issue(self, issue_id: str) -> Issue:
        """By numeric ID or by short ID (PROJECT-1A3), as `steward sentry` accepts either."""
        if issue_id.isdigit():
            data, _ = self._get(self._url(f"issues/{issue_id}/"))
        else:
            found, _ = self._get(self._url(f"shortids/{urllib.parse.quote(issue_id)}/"))
            data = found.get("group") if isinstance(found, dict) else None
        if not isinstance(data, dict):
            raise SentryError(f"Sentry issue {issue_id} was not an object")
        return parse_issue(data)
