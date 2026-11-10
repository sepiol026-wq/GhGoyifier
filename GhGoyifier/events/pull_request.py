# CopyLeft 2026 github.com/sepiol026-wq | telegram:@goymods. Licensed under AGPLv3.
# Portions derived from vsecoder/github-notifi-bot; original MIT license is retained in LICENSE.
"""pull_request — PR opened/closed/merged/etc."""

from GhGoyifier.events._base import GitHubUser, PullRequest, Repository, _Base
from GhGoyifier.events._context import EventCtx
from GhGoyifier.events._formatting import _ as _e
from GhGoyifier.events._formatting import repo_link, truncate, user_link
from GhGoyifier.events._registry import register


class PullRequestEvent(_Base):
    action: str
    number: int
    pull_request: PullRequest
    repository: Repository
    sender: GitHubUser


_interesting = {"opened", "closed", "reopened", "ready_for_review", "synchronize"}


def pull_request_message(
    event: PullRequestEvent, ctx: EventCtx
) -> str | None:
    if event.action not in _interesting:
        return None

    pr = event.pull_request
    action = event.action
    if action == "closed" and pr.merged:
        icon, verb = "🟣", "merged"
    elif action == "closed":
        icon, verb = "🔴", "closed"
    elif action == "opened":
        icon, verb = "📝", "opened"
    elif action == "reopened":
        icon, verb = "🔄", "reopened"
    elif action == "synchronize":
        icon, verb = "⚡", "updated"
    elif action == "ready_for_review":
        icon, verb = "👀", "ready for review"
    else:
        icon, verb = "📝", action

    header = f'<b>{icon} On {repo_link(event.repository)} {verb} pull request <a href="{pr.html_url}">#{pr.number}</a>!</b>'
    parts = [header]

    if pr.title:
        parts.append(f"<i>{_e(pr.title)}</i>")

    head_ref = pr.head.ref if pr.head and pr.head.ref else None
    base_ref = pr.base.ref if pr.base and pr.base.ref else "main"
    if head_ref and base_ref:
        parts.append(f"<b>Branch:</b> <code>{_e(head_ref)}</code> → <code>{_e(base_ref)}</code>")

    if pr.user and pr.user.login:
        parts.append(f"<b>Author:</b> {user_link(pr.user)}")

    if pr.body:
        parts.append(f"<blockquote expandable>{_e(truncate(pr.body, 1200))}</blockquote>")

    stats = []
    if pr.additions is not None:
        stats.append(f"➕ {pr.additions}")
    if pr.deletions is not None:
        stats.append(f"➖ {pr.deletions}")
    if pr.changed_files is not None:
        stats.append(f"📁 {pr.changed_files}")
    if pr.commits is not None:
        stats.append(f"⌨️ {pr.commits}")
    if stats:
        parts.append(f"<b>Diff:</b> {' '.join(stats)}")

    parts.append(f'<a href="{pr.html_url}">View pull request #{pr.number}</a>')
    return "\n".join(parts)


register("pull_request", PullRequestEvent, pull_request_message)
