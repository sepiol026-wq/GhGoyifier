# CopyLeft 2026 github.com/sepiol026-wq | telegram:@goymods. Licensed under AGPLv3.
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import aiohttp

from GhGoyifier.anti_abuse import SilentDrop
from GhGoyifier.config import Config
from GhGoyifier.db.functions import Chat, EventSetting, Installation, Integration
from GhGoyifier.db.models import AuthSource
from GhGoyifier.goygram_bot import GoyBot, inline_keyboard
from GhGoyifier.utils.github_app import get_installation_token
from GhGoyifier.i18n import event_label

_event_names = {
    "PushEvent": "push",
    "PullRequestEvent": "pull_request",
    "IssuesEvent": "issues",
    "IssueCommentEvent": "issue_comment",
    "PullRequestReviewEvent": "pull_request_review",
    "PullRequestReviewCommentEvent": "pull_request_review_comment",
    "CommitCommentEvent": "commit_comment",
    "ReleaseEvent": "release",
    "CreateEvent": "create",
    "DeleteEvent": "delete",
    "ForkEvent": "fork",
    "WorkflowRunEvent": "workflow_run",
    "DiscussionEvent": "discussion",
    "DiscussionCommentEvent": "discussion_comment",
    "DeploymentEvent": "deployment_status",
    "DeploymentStatusEvent": "deployment_status",
    "MemberEvent": "member",
    "PublicEvent": "public",
    "WatchEvent": "star",
    "PageBuildEvent": "page_build",
    "RepositoryEvent": "repository",
    "TeamEvent": "team",
    "MembershipEvent": "membership",
    "OrganizationEvent": "organization",
    "ProjectEvent": "project",
    "ProjectV2Event": "project",
    "ProjectCardEvent": "project_card",
    "PullRequestReviewThreadEvent": "pull_request_review_thread",
    "PackageEvent": "package",
    "WorkflowJobEvent": "workflow_job",
    "CheckRunEvent": "check_run",
    "CheckSuiteEvent": "check_suite",
    "StatusEvent": "status",
    "CommitStatusEvent": "status",
    "CodeScanningAlertEvent": "code_scanning",
    "SecretScanningAlertEvent": "secret_scanning",
    "RepositoryVulnerabilityAlertEvent": "vulnerability_alert",
    "SecurityAdvisoryEvent": "security_advisory",
    "LabelEvent": "label",
    "MilestoneEvent": "milestone",
    "BranchProtectionRuleEvent": "branch_protection_rule",
}
event_labels = {
    "push": "Push",
    "pull_request": "Pull request",
    "issues": "Issue",
    "issue_comment": "Issue comment",
    "pull_request_comment": "Pull request comment",
    "pull_request_review": "Pull request review",
    "pull_request_review_comment": "Pull request review comment",
    "commit_comment": "Commit comment",
    "release": "Release",
    "workflow_run": "Workflow run",
    "deployment_status": "Deployment",
    "discussion": "Discussion",
    "discussion_comment": "Discussion comment",
    "fork": "Fork",
    "star": "Star",
    "create": "Reference created",
    "delete": "Reference deleted",
    "member": "Repository member",
    "public": "Repository visibility",
    "page_build": "Pages build",
    "repository": "Repository",
    "team": "Team",
    "membership": "Membership",
    "organization": "Organization",
    "project": "Project",
    "project_card": "Project card",
    "pull_request_review_thread": "Pull request review thread",
    "package": "Package",
    "workflow_job": "Workflow job",
    "check_run": "Check run",
    "check_suite": "Check suite",
    "status": "Commit status",
    "code_scanning": "Code scanning alert",
    "secret_scanning": "Secret scanning alert",
    "vulnerability_alert": "Vulnerability alert",
    "security_advisory": "Security advisory",
    "label": "Label",
    "milestone": "Milestone",
    "branch_protection_rule": "Branch protection rule",
}

_api = "https://api.github.com"
_seen: set[str] = set()
_headers: dict[str, dict[str, str]] = {}
_next_notifications: dict[int, float] = {}
_delivery_retry_at: dict[int, float] = {}
_event_watermarks: dict[str, str] = {}
_commit_watermarks: dict[str, str] = {}
_delivered_commit_heads: set[str] = set()
_branches_cache: dict[str, list[dict]] = {}
_event_delivery_attempts: dict[str, int] = defaultdict(int)
_max_new_events_per_repo = 10
_started_at = time.time()
_primed = False
_log = logging.getLogger("goyifi.polling")

_state_file = Path("secrets/polling_state.json")


def _load_state() -> None:
    global _event_watermarks, _commit_watermarks, _delivered_commit_heads
    try:
        if _state_file.exists():
            data = json.loads(_state_file.read_text(encoding="utf-8"))
            _event_watermarks.update(data.get("events", {}))
            _commit_watermarks.update(data.get("commits", {}))
            _delivered_commit_heads.update(data.get("heads", []))
            _log.info(
                "loaded polling state: %s events, %s commits, %s heads",
                len(_event_watermarks),
                len(_commit_watermarks),
                len(_delivered_commit_heads),
            )
    except Exception as exc:
        _log.warning("failed to load polling state: %s", exc)


def _save_state() -> None:
    try:
        _state_file.parent.mkdir(parents=True, exist_ok=True)
        recent_heads = list(_delivered_commit_heads)[-30000:]
        data = {
            "events": _event_watermarks,
            "commits": _commit_watermarks,
            "heads": recent_heads,
        }
        _state_file.write_text(json.dumps(data), encoding="utf-8")
    except Exception as exc:
        _log.warning("failed to save polling state: %s", exc)


def _headers_for(token: str | None, cache_key: str) -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Goyifier"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cache_key.startswith(("commit-range:", "commit:", "pr:")):
        return headers
    previous = _headers.get(cache_key, {})
    if previous.get("etag"):
        headers["If-None-Match"] = previous["etag"]
    if previous.get("last_modified"):
        headers["If-Modified-Since"] = previous["last_modified"]
    return headers


_moved_repos: dict[str, str] = {}


async def _get(session: aiohttp.ClientSession, path: str, token: str | None, cache_key: str) -> tuple[int, dict, Any]:
    url = f"{_api}{path}"
    redirects = 0
    while redirects < 3:
        async with session.get(url, headers=_headers_for(token, cache_key), allow_redirects=False, timeout=aiohttp.ClientTimeout(total=12)) as response:
            if response.status == 304:
                return 304, dict(response.headers), None
            if response.status in (301, 302, 308):
                location = response.headers.get("Location", "")
                if location:
                    url = location
                    redirects += 1
                    continue
            data = await response.json(content_type=None)
            if response.headers.get("ETag") or response.headers.get("Last-Modified"):
                _headers[cache_key] = {
                    "etag": response.headers.get("ETag", ""),
                    "last_modified": response.headers.get("Last-Modified", ""),
                }
            return response.status, dict(response.headers), data
    return 0, {}, None


def _repository_name(value: dict) -> str:
    return str((value.get("repo") or {}).get("name") or (value.get("repository") or {}).get("full_name") or "")


def _event_subject(event_type: str, payload: dict) -> dict:
    subject_order = {
        "issue_comment": ("comment", "issue"),
        "pull_request_review": ("review", "pull_request"),
        "pull_request_review_comment": ("comment", "pull_request"),
        "commit_comment": ("comment",),
        "discussion_comment": ("comment", "discussion"),
        "discussion": ("discussion",),
        "fork": ("forkee",),
        "member": ("member",),
    }.get(event_type, ("pull_request", "issue", "release", "discussion", "comment", "review", "workflow_run", "deployment_status", "deployment"))
    return next(((payload.get(name) or {}) for name in subject_order if payload.get(name)), {})


def _web_url_from_api(url: str, repo: str) -> str:
    if not url:
        return f"https://github.com/{repo}"
    if url.startswith("https://github.com/"):
        return url
    m = re.match(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/pulls/(\d+)", url)
    if m:
        return f"https://github.com/{m.group(1)}/{m.group(2)}/pull/{m.group(3)}"
    m = re.match(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/issues/(\d+)", url)
    if m:
        return f"https://github.com/{m.group(1)}/{m.group(2)}/issues/{m.group(3)}"
    m = re.match(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/commits/([0-9a-fA-F]+)", url)
    if m:
        return f"https://github.com/{m.group(1)}/{m.group(2)}/commit/{m.group(3)}"
    m = re.match(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/releases/(\d+)", url)
    if m:
        return f"https://github.com/{m.group(1)}/{m.group(2)}/releases"
    return f"https://github.com/{repo}"


async def _event_text(session: aiohttp.ClientSession, repo: str, event: dict, token: str | None, lang: str = "en") -> tuple[str, str, str]:
    event_type = _event_names.get(str(event.get("type")), "github")
    payload = event.get("payload") or {}
    actor = html.escape(str((event.get("actor") or {}).get("display_login") or (event.get("actor") or {}).get("login") or "GitHub"))
    action = html.escape(str(payload.get("action") or "updated"))

    if event_type == "push":
        branch = str(payload.get("ref") or "refs/heads/main").removeprefix("refs/heads/")
        commits = list(payload.get("commits") or [])
        before = payload.get("before")
        head = payload.get("head") or payload.get("after")
        blocks = []
        for commit in commits:
            sha = str(commit.get("sha") or commit.get("id") or "")
            detail = commit
            if sha:
                status, _, fetched = await _get(session, f"/repos/{repo}/commits/{sha}", token, f"commit:{repo}:{sha}")
                if status == 200 and isinstance(fetched, dict):
                    detail = {**commit, **fetched}
            commit_data = detail.get("commit") or {}
            commit_author = commit_data.get("author") or {}
            author_data = detail.get("author") or {}
            author_name = html.escape(str(commit_author.get("name") or author_data.get("name") or author_data.get("login") or "Unknown"))
            username = author_data.get("login")
            author = f"@{html.escape(str(username))}" if username else f"<i>{author_name}</i>"
            message = html.escape(str(detail.get("message") or commit_data.get("message") or "").split("\n", 1)[0][:500])
            url = detail.get("html_url") or f"https://github.com/{repo}/commit/{sha}"
            files = detail.get("files") or []
            added = [str(x.get("filename")) for x in files if x.get("status") == "added"]
            removed = [str(x.get("filename")) for x in files if x.get("status") == "removed"]
            modified = [str(x.get("filename")) for x in files if x.get("status") not in {"added", "removed"} and x.get("filename")]
            block = f'<blockquote expandable><b><a href="{url}">Commit #{html.escape(sha[:7])}</a> by {author_name} ({author})</b>\n<i>{message}</i>\n'
            if added:
                block += f"\n<b>🖊 Created files:</b>\n<code>{html.escape(chr(10).join(added))}</code>\n"
            if removed:
                block += f"\n<b>🗑 Removed files:</b>\n<code>{html.escape(chr(10).join(removed))}</code>\n"
            if modified:
                block += f"\n<b>🖊 Modified files:</b>\n<code>{html.escape(chr(10).join(modified))}</code>\n"
            stats = detail.get("stats") or {}
            if stats or files:
                added_lines = stats.get("additions", sum(int(x.get("additions") or 0) for x in files))
                deleted_lines = stats.get("deletions", sum(int(x.get("deletions") or 0) for x in files))
                block += f"\n<b>⌨️ Diff:</b>\n➕ {added_lines}\n➖ {deleted_lines}\n"
            blocks.append(block + "</blockquote>")
        if len(commits) == 1 and commits[0].get("html_url"):
            btn_url = commits[0].get("html_url") or f"https://github.com/{repo}/commit/{commits[0].get('sha') or commits[0].get('id')}"
            btn_label = "Открыть коммит" if lang == "ru" else "Open commit"
        else:
            btn_url = f"https://github.com/{repo}/compare/{before}...{head}" if before and head else f"https://github.com/{repo}/commits/{branch}"
            btn_label = "Сравнить изменения" if lang == "ru" else "Compare changes"
        return f'<b>📏 On <a href="https://github.com/{html.escape(repo)}"><code>{html.escape(repo)}</code></a>:<a href="https://github.com/{html.escape(repo)}/tree/{html.escape(branch)}"><code>{html.escape(branch)}</code></a> new commits!</b>\n{len(commits)} commits pushed.\n\n' + "\n".join(blocks), btn_url, btn_label

    if event_type == "pull_request":
        pr_raw = payload.get("pull_request") or {}
        number = payload.get("number") or pr_raw.get("number")
        pr_url = f"https://github.com/{repo}/pull/{number}" if number else f"https://github.com/{repo}/pulls"
        pr_detail = None
        if number:
            status, _, pr_detail = await _get(session, f"/repos/{repo}/pulls/{number}", token, f"pr:{repo}:{number}")
        pr = {**pr_raw, **(pr_detail if status == 200 and isinstance(pr_detail, dict) else {})}
        is_merged = bool(action == "merged" or pr.get("merged"))

        if (action == "closed" or action == "merged") and is_merged:
            icon, verb = "🟣", "слил" if lang == "ru" else "merged"
        elif action == "closed":
            icon, verb = "🔴", "закрыл" if lang == "ru" else "closed"
        elif action == "opened":
            icon, verb = "📝", "открыл" if lang == "ru" else "opened"
        elif action == "reopened":
            icon, verb = "🔄", "переоткрыл" if lang == "ru" else "reopened"
        elif action == "synchronize":
            icon, verb = "⚡", "обновил" if lang == "ru" else "updated"
        elif action == "ready_for_review":
            icon, verb = "👀", "подготовил к проверке" if lang == "ru" else "ready for review"
        else:
            icon, verb = "📝", action

        pr_num_str = f"#{number}" if number else ""
        header = f"<b>{icon} На <code>{html.escape(repo)}</code> {actor} {verb} запрос <a href=\"{pr_url}\">{pr_num_str}</a>!</b>" if lang == "ru" else f"<b>{icon} On <code>{html.escape(repo)}</code> {actor} {verb} pull request <a href=\"{pr_url}\">{pr_num_str}</a>!</b>"
        parts = [header]

        pr_title = html.escape(str(pr.get("title") or ""))
        if pr_title:
            parts.append(f"<i>{pr_title}</i>")

        head_ref = html.escape(str((pr.get("head") or {}).get("ref") or ""))
        base_ref = html.escape(str((pr.get("base") or {}).get("ref") or "main"))
        if head_ref and base_ref:
            parts.append(f"<b>Ветка:</b> <code>{head_ref}</code> → <code>{base_ref}</code>" if lang == "ru" else f"<b>Branch:</b> <code>{head_ref}</code> → <code>{base_ref}</code>")

        pr_author = (pr.get("user") or {}).get("login")
        if pr_author and pr_author != actor:
            parts.append(f"<b>Автор:</b> @{html.escape(str(pr_author))}" if lang == "ru" else f"<b>Author:</b> @{html.escape(str(pr_author))}")

        pr_body = pr.get("body")
        if pr_body:
            parts.append(f"<blockquote expandable>{html.escape(str(pr_body)[:1200])}</blockquote>")

        additions = pr.get("additions")
        deletions = pr.get("deletions")
        changed_files = pr.get("changed_files")
        commits_cnt = pr.get("commits")
        stats_items = []
        if additions is not None: stats_items.append(f"➕ {additions}")
        if deletions is not None: stats_items.append(f"➖ {deletions}")
        if changed_files is not None: stats_items.append(f"📁 {changed_files}")
        if commits_cnt is not None: stats_items.append(f"⌨️ {commits_cnt}")
        if stats_items:
            parts.append(("<b>Дифф:</b> " if lang == "ru" else "<b>Diff:</b> ") + " ".join(stats_items))

        btn_url = pr.get("html_url") or pr_url
        btn_label = "Открыть запрос" if lang == "ru" else "Open pull request"
        return "\n".join(parts), btn_url, btn_label

    if event_type == "issue_comment":
        issue = payload.get("issue") or {}
        comment = payload.get("comment") or {}
        is_pr = bool(issue.get("pull_request") or "/pull/" in str(issue.get("html_url") or ""))
        number = issue.get("number")
        num_str = f"#{number}" if number else ""
        issue_url = issue.get("html_url") or f"https://github.com/{repo}/{'pull' if is_pr else 'issues'}/{number}"
        comment_url = comment.get("html_url") or f"{issue_url}#issuecomment-{comment.get('id') or ''}"
        comment_author = html.escape(str((comment.get("user") or {}).get("login") or actor))

        if is_pr:
            header = f"<b>💬 На <code>{html.escape(repo)}</code> @{comment_author} оставил комментарий к <a href=\"{issue_url}\">PR {num_str}</a>:</b>" if lang == "ru" else f"<b>💬 On <code>{html.escape(repo)}</code> @{comment_author} commented on <a href=\"{issue_url}\">PR {num_str}</a>:</b>"
        else:
            header = f"<b>💬 На <code>{html.escape(repo)}</code> @{comment_author} оставил комментарий к <a href=\"{issue_url}\">задаче {num_str}</a>:</b>" if lang == "ru" else f"<b>💬 On <code>{html.escape(repo)}</code> @{comment_author} commented on <a href=\"{issue_url}\">Issue {num_str}</a>:</b>"

        parts = [header]
        issue_title = html.escape(str(issue.get("title") or ""))
        if issue_title:
            parts.append(f"<i>{issue_title}</i>")
        comment_body = comment.get("body")
        if comment_body:
            parts.append(f"<blockquote expandable>{html.escape(str(comment_body)[:1200])}</blockquote>")

        btn_label = "Открыть комментарий" if lang == "ru" else "Open comment"
        return "\n".join(parts), comment_url, btn_label

    if event_type == "pull_request_review":
        pr = payload.get("pull_request") or {}
        review = payload.get("review") or {}
        number = pr.get("number") or payload.get("number")
        pr_url = f"https://github.com/{repo}/pull/{number}" if number else f"https://github.com/{repo}/pulls"
        review_url = review.get("html_url") or pr_url
        pr_detail = None
        if number:
            status, _, pr_detail = await _get(session, f"/repos/{repo}/pulls/{number}", token, f"pr:{repo}:{number}")
        pr_title = html.escape(str((pr_detail if status == 200 and isinstance(pr_detail, dict) else {}).get("title") or pr.get("title") or ""))
        state = str(review.get("state") or payload.get("action") or "").lower()
        state_labels = {
            "approved": "✅ Одобрено" if lang == "ru" else "✅ Approved",
            "changes_requested": "⚠️ Запрошены изменения" if lang == "ru" else "⚠️ Changes requested",
            "commented": "💬 Комментарий" if lang == "ru" else "💬 Commented",
            "dismissed": "⚪ Отклонено" if lang == "ru" else "⚪ Dismissed",
        }
        state_str = state_labels.get(state, state.title())
        review_author = html.escape(str((review.get("user") or {}).get("login") or actor))

        header = f"<b>🔍 На <code>{html.escape(repo)}</code> @{review_author} проверил <a href=\"{pr_url}\">PR #{number}</a>:</b>" if lang == "ru" else f"<b>🔍 On <code>{html.escape(repo)}</code> @{review_author} reviewed <a href=\"{pr_url}\">PR #{number}</a>:</b>"
        parts = [header]
        if pr_title:
            parts.append(f"<i>{pr_title}</i>")
        parts.append(f"<b>Статус:</b> {state_str}" if lang == "ru" else f"<b>Status:</b> {state_str}")
        review_body = review.get("body")
        if review_body:
            parts.append(f"<blockquote expandable>{html.escape(str(review_body)[:1200])}</blockquote>")

        btn_label = "Открыть проверку" if lang == "ru" else "Open review"
        return "\n".join(parts), review_url, btn_label

    if event_type == "pull_request_review_comment":
        pr = payload.get("pull_request") or {}
        comment = payload.get("comment") or {}
        number = pr.get("number") or payload.get("number")
        pr_url = f"https://github.com/{repo}/pull/{number}" if number else f"https://github.com/{repo}/pulls"
        comment_url = comment.get("html_url") or pr_url
        pr_detail = None
        if number:
            status, _, pr_detail = await _get(session, f"/repos/{repo}/pulls/{number}", token, f"pr:{repo}:{number}")
        pr_title = html.escape(str((pr_detail if status == 200 and isinstance(pr_detail, dict) else {}).get("title") or pr.get("title") or ""))
        comment_author = html.escape(str((comment.get("user") or {}).get("login") or actor))
        path = html.escape(str(comment.get("path") or ""))
        diff_hunk = str(comment.get("diff_hunk") or "")

        header = f"<b>💬 На <code>{html.escape(repo)}</code> @{comment_author} оставил комментарий к коду в <a href=\"{pr_url}\">PR #{number}</a>:</b>" if lang == "ru" else f"<b>💬 On <code>{html.escape(repo)}</code> @{comment_author} inline review on <a href=\"{pr_url}\">PR #{number}</a>:</b>"
        parts = [header]
        if pr_title:
            parts.append(f"<i>{pr_title}</i>")
        if path:
            parts.append(f"<b>Файл:</b> <code>{path}</code>" if lang == "ru" else f"<b>File:</b> <code>{path}</code>")
        if diff_hunk:
            parts.append(f"<pre><code>{html.escape(diff_hunk[:300])}</code></pre>")
        comment_body = comment.get("body")
        if comment_body:
            parts.append(f"<blockquote expandable>{html.escape(str(comment_body)[:1200])}</blockquote>")

        btn_label = "Открыть комментарий" if lang == "ru" else "Open comment"
        return "\n".join(parts), comment_url, btn_label

    if event_type == "issues":
        issue = payload.get("issue") or {}
        number = issue.get("number") or payload.get("number")
        issue_url = issue.get("html_url") or f"https://github.com/{repo}/issues/{number}"
        action_verbs = {
            "opened": "открыл задачу" if lang == "ru" else "opened issue",
            "closed": "закрыл задачу" if lang == "ru" else "closed issue",
            "reopened": "переоткрыл задачу" if lang == "ru" else "reopened issue",
        }
        verb = action_verbs.get(action, f"{action} задачу" if lang == "ru" else f"{action} issue")
        header = f"<b>⚠️ На <code>{html.escape(repo)}</code> @{actor} {verb} <a href=\"{issue_url}\">#{number}</a>!</b>" if lang == "ru" else f"<b>⚠️ On <code>{html.escape(repo)}</code> @{actor} {verb} <a href=\"{issue_url}\">#{number}</a>!</b>"
        parts = [header]
        issue_title = html.escape(str(issue.get("title") or ""))
        if issue_title:
            parts.append(f"<i>{issue_title}</i>")
        body = issue.get("body")
        if body:
            parts.append(f"<blockquote expandable>{html.escape(str(body)[:1200])}</blockquote>")

        btn_label = "Открыть задачу" if lang == "ru" else "Open issue"
        return "\n".join(parts), issue_url, btn_label

    label = event_label(lang, event_type)
    title = html.escape(str((payload.get("release") or {}).get("name") or (payload.get("issue") or {}).get("title") or ""))
    parts = [f"<b>{html.escape(label)}</b>", f"<code>{html.escape(repo)}</code>", f"{actor} {action}"]
    if title:
        parts.append(f"<i>{title}</i>")
    subject = _event_subject(event_type, payload)
    if not title:
        title = html.escape(str(subject.get("title") or subject.get("name") or subject.get("display_title") or ""))
        if title:
            parts.append(f"<i>{title}</i>")
    body = subject.get("body")
    if body:
        parts.append(f"<blockquote expandable>{html.escape(str(body)[:1500])}</blockquote>")
    if event_type in {"create", "delete"} and payload.get("ref"):
        parts.append(f"Reference: <code>{html.escape(str(payload['ref']))}</code> ({html.escape(str(payload.get('ref_type') or 'ref'))})")
    if event_type == "fork" and payload.get("forkee"):
        parts.append(f"Forked to <code>{html.escape(str((payload.get('forkee') or {}).get('full_name') or 'unknown'))}</code>")
    if event_type == "member" and payload.get("member"):
        parts.append(f"Member: <code>{html.escape(str((payload.get('member') or {}).get('login') or 'unknown'))}</code>")
    if event_type == "public":
        changes = (payload.get("changes") or {}).get("visibility") or {}
        old_visibility = changes.get("from") or "private"
        parts.append(f"Visibility: <code>{html.escape(str(old_visibility))}</code> → <code>public</code>")
    if event_type in {"workflow_run", "workflow_job"}:
        parts.append(f"Workflow: <code>{html.escape(str(subject.get('name') or subject.get('workflow_name') or 'unknown'))}</code>")
        if subject.get("head_branch"):
            parts.append(f"Branch: <code>{html.escape(str(subject['head_branch']))}</code>")
        if subject.get("conclusion") or subject.get("status"):
            parts.append(f"Status: <code>{html.escape(str(subject.get('conclusion') or subject.get('status')))}</code>")
    if event_type == "deployment_status":
        parts.append(f"Environment: <code>{html.escape(str(subject.get('environment') or 'unknown'))}</code>")
        parts.append(f"State: <code>{html.escape(str(subject.get('state') or subject.get('status') or 'unknown'))}</code>")
    if event_type in {"create", "delete"} and payload.get("ref"):
        ref_type = str(payload.get("ref_type") or "branch")
        url = f"https://github.com/{repo}/{('tree' if ref_type == 'branch' else 'releases/tag' if ref_type == 'tag' else 'blob')}/{payload['ref']}"
    else:
        url = subject.get("html_url") or f"https://github.com/{repo}"
    btn_label = {
        "release": "Open release" if lang != "ru" else "Открыть релиз",
        "discussion": "Open discussion" if lang != "ru" else "Открыть обсуждение",
        "commit_comment": "Open comment" if lang != "ru" else "Открыть комментарий",
        "workflow_run": "Open workflow" if lang != "ru" else "Открыть workflow",
        "deployment_status": "Open deployment" if lang != "ru" else "Открыть деплой",
    }.get(event_type, "Open on GitHub" if lang != "ru" else "Открыть на GitHub")
    return "\n".join(parts), str(url), btn_label


def _event_key(repo: str, event: dict) -> str:
    payload = event.get("payload") or {}
    event_type = str(event.get("type") or "")
    if event_type == "PushEvent":
        marker = [
            payload.get("ref"),
            payload.get("before"),
            payload.get("head") or payload.get("after") or event.get("id"),
            payload.get("size"),
        ]
    elif event_type in {"IssuesEvent", "IssueCommentEvent", "PullRequestEvent", "PullRequestReviewEvent", "PullRequestReviewCommentEvent", "CommitCommentEvent", "DiscussionEvent", "DiscussionCommentEvent", "ForkEvent", "MemberEvent"}:
        mapped_type = _event_names.get(event_type, "github")
        subject = _event_subject(mapped_type, payload)
        marker = [payload.get("action"), subject.get("id"), subject.get("updated_at"), subject.get("html_url"), event.get("id")]
    else:
        marker = [payload.get("action"), payload.get("ref"), payload.get("ref_type"), payload.get("id"), event.get("created_at")]
    raw = json.dumps([repo, event_type, marker], ensure_ascii=True, sort_keys=True, default=str).encode()
    return "event:" + hashlib.sha256(raw).hexdigest()


def _notification_text(item: dict, repo: str, lang: str = "en") -> tuple[str, str, str]:
    subject = item.get("subject") or {}
    subject_type = str(subject.get("type") or "").lower()
    raw_url = subject.get("latest_comment_html_url") or subject.get("html_url") or subject.get("url") or subject.get("latest_comment_url") or ""
    url = _web_url_from_api(raw_url, repo)
    kind = html.escape(event_label(lang, subject_type))
    title = html.escape(str(subject.get("title") or "GitHub notification"))
    reason = html.escape(str(item.get("reason") or "subscribed"))
    btn_label = "Открыть на GitHub" if lang == "ru" else "Open on GitHub"
    m = re.search(r"/(?:pull|issues)/(\d+)", url)
    target = f' <a href="{url}">#{m.group(1)}</a>' if m else ""
    return f'<b>GitHub {kind}{target}</b>\n<code>{html.escape(repo)}</code>\n<i>{title}</i>\nReason: {reason}', str(url), btn_label


async def _send(bot: GoyBot, integration: Integration, rendered: tuple[str, str, str]) -> bool:
    chat = integration.chat
    if chat is None or time.monotonic() < _delivery_retry_at.get(integration.id, 0):
        return False
    kwargs = {"message_thread_id": chat.topic_id} if chat.topic_id else {}
    text, url, label = rendered
    try:
        await bot.send_message(chat.chat_id, text, reply_markup=inline_keyboard([[(f"🔗 {label}", "url", url)]]), **kwargs)
    except SilentDrop:
        return False
    except Exception as exc:
        reason = re.search(r"(?:Bad Request|Forbidden|Too Many Requests):[^'\"\n}]*", str(exc))
        detail = reason.group(0)[:180] if reason else type(exc).__name__
        is_dead_chat = any(value in detail.lower() for value in ("chat not found", "thread not found", "bot was kicked", "bot was blocked", "chat is deactivated", "user is deactivated"))
        if is_dead_chat:
            _delivery_retry_at[integration.id] = time.monotonic() + 86400 * 30
            _log.warning("dead destination integration=%s chat=%s topic=%s reason=%s, deleting integration", integration.id, chat.chat_id, chat.topic_id, detail)
            try:
                await Integration.filter(id=integration.id).delete()
            except Exception:
                pass
            return False
        delay = 30
        _delivery_retry_at[integration.id] = time.monotonic() + delay
        _log.warning("delivery failed integration=%s chat=%s topic=%s error=%s reason=%s retry_in=%s", integration.id, chat.chat_id, chat.topic_id, type(exc).__name__, detail, delay)
        return False
    _delivery_retry_at.pop(integration.id, None)
    return True


def _destination_key(integration: Integration) -> str:
    return f"integration:{integration.id}:chat:{integration.chat.chat_id}:topic:{integration.chat.topic_id}"


async def _send_push(session: aiohttp.ClientSession, bot: GoyBot, integration: Integration, repo: str, event: dict, token: str | None) -> bool:
    payload = event.get("payload") or {}
    ref = str(payload.get("ref") or "refs/heads/main")
    head = str(payload.get("head") or payload.get("after") or "")
    dest = _destination_key(integration)
    head_key = f"{dest}:{repo}:head:{head}:before:{payload.get('before') or ''}"
    if head and head_key in _delivered_commit_heads:
        return True
    commits = list(payload.get("commits") or [])
    expected_count = max(int(payload.get("size") or 0), int(payload.get("distinct_size") or 0))
    if not commits or len(commits) < expected_count:
        before = payload.get("before")
        if not before or not head or before == "0000000000000000000000000000000000000000":
            if head:
                status, _, head_commit = await _get(session, f"/repos/{repo}/commits/{head}", token, f"commit:{repo}:{head}")
                if status == 200 and isinstance(head_commit, dict):
                    commits = [head_commit]
        else:
            status, _, compared = await _get(session, f"/repos/{repo}/compare/{before}...{head}", token, f"commit-range:{repo}:{before}:{head}")
            if status == 200 and isinstance(compared, dict):
                commits = compared.get("commits") or []

    # Filter out invalid commits
    commits = [c for c in commits if c.get("sha") or c.get("id")]

    # Deduplicate commits per destination: once a commit SHA has been delivered to this destination for this repo, NEVER send it again!
    commits = [c for c in commits if f"{dest}:{repo}:commit:{c.get('sha') or c.get('id')}" not in _delivered_commit_heads]

    # Filter out non-distinct commits
    commits = [c for c in commits if c.get("distinct") is not False]

    # Filter out pure merge commits if no code commits:
    def _is_merge_commit(c: dict) -> bool:
        msg = str((c.get("commit") or {}).get("message") or c.get("message") or "").strip()
        parents = c.get("parents") or []
        return len(parents) > 1 or msg.startswith("Merge pull request #") or msg.startswith("Merge branch ")

    code_commits = [c for c in commits if not _is_merge_commit(c)]
    if commits and not code_commits:
        has_file_changes = any(bool(c.get("files") or (c.get("stats") or {}).get("total")) for c in commits)
        if not has_file_changes:
            if head:
                _delivered_commit_heads.add(head_key)
            return True

    if commits:
        event = {**event, "payload": {**payload, "commits": commits, "size": len(commits), "distinct_size": len(commits)}}
        rendered = await _event_text(session, repo, event, token, await Chat.get_language(integration.chat.chat_id))
        if not await _send(bot, integration, rendered):
            return False
        _delivered_commit_heads.update(f"{dest}:{repo}:commit:{c.get('sha') or c.get('id')}" for c in commits)
    if head:
        _delivered_commit_heads.add(head_key)
        _commit_watermarks[f"{dest}:{repo}:{ref}"] = head
    return True


async def _poll_notifications(session: aiohttp.ClientSession, bot: GoyBot, integrations: list[Integration]) -> None:
    by_user: dict[int, list[Integration]] = defaultdict(list)
    for item in integrations:
        if item.user and item.user.token:
            by_user[item.user.id].append(item)
    now = time.time()
    for user_id, items in by_user.items():
        if _next_notifications.get(user_id, 0) > now:
            continue
        token = items[0].user.token
        status, headers, data = await _get(session, "/notifications?all=false&participating=false&per_page=50", token, f"notifications:{user_id}")
        _log.info("notifications fetch user=%s status=%s items=%s", user_id, status, len(data) if isinstance(data, list) else 0)
        try:
            _next_notifications[user_id] = now + max(15, int(headers.get("X-Poll-Interval", "60")))
        except ValueError:
            _next_notifications[user_id] = now + 60
        if status != 200 or not isinstance(data, list):
            continue
        for item in data:
            key = f"notification:{user_id}:{item.get('id')}:{item.get('updated_at')}"
            repo = str((item.get("repository") or {}).get("full_name") or "")
            matches = [x for x in items if x.repository_name == repo]
            if not matches or key in _seen:
                continue
            if not _primed:
                _seen.add(key)
                continue
            notification_type = str((item.get("subject") or {}).get("type") or "").lower()
            event_type = {"issue": "issues", "pullrequest": "pull_request", "pull_request": "pull_request", "release": "release", "discussion": "discussion", "commit": "push"}.get(notification_type, "issues")
            for integration in matches:
                delivery_key = f"{key}:{_destination_key(integration)}"
                if delivery_key in _seen or not await EventSetting.is_enabled(integration.chat.chat_id, event_type):
                    continue
                if await _send(bot, integration, _notification_text(item, repo, await Chat.get_language(integration.chat.chat_id))):
                    _seen.add(delivery_key)
            all_delivered = True
            for integration in matches:
                delivery_key = f"{key}:{_destination_key(integration)}"
                enabled = await EventSetting.is_enabled(integration.chat.chat_id, event_type)
                if enabled and delivery_key not in _seen:
                    all_delivered = False
            if all_delivered:
                _seen.add(key)


async def _auth_token(item: Integration, config: Config) -> str | None:
    """App installations have their own hourly quota, the account's is shared,
    so an App integration prefers the installation token, PAT is the fallback."""
    if (
        item.auth_source == AuthSource.app.value
        and item.installation_id
        and config.github_app.is_configured
    ):
        try:
            row = await Installation.get_or_none(id=item.installation_id)
            if row is None:
                return item.user.token if item.user else None
            return await asyncio.to_thread(get_installation_token, config, row.installation_id)
        except Exception:
            _log.warning(
                "app token failed for %s, falling back to user token",
                item.repository_name, exc_info=True,
            )
    return item.user.token if item.user else None


async def _resolve_repo_redirect(session: aiohttp.ClientSession, repo: str, token: str | None) -> str:
    try:
        url = f"{_api}/repos/{repo}"
        async with session.get(url, headers=_headers_for(token, f"resolve:{repo}"), allow_redirects=False, timeout=aiohttp.ClientTimeout(total=8)) as response:
            if response.status in (301, 302, 308):
                location = response.headers.get("Location", "")
                m = re.search(r"github\.com/repos/([a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+)", location, re.IGNORECASE)
                if m:
                    return m.group(1)
    except Exception:
        pass
    return repo


async def _auto_fix_moved_repo(session: aiohttp.ClientSession, old_repo: str, token: str | None) -> str:
    new_repo = await _resolve_repo_redirect(session, old_repo, token)
    if new_repo == old_repo:
        return old_repo
    key = f"{old_repo}:{token or ''}"
    if _moved_repos.get(key) == new_repo:
        return new_repo
    updated = await Integration.filter(repository_name=old_repo).update(repository_name=new_repo)
    _moved_repos[key] = new_repo
    _log.warning("repo moved: %s -> %s (updated %s integrations)", old_repo, new_repo, updated)
    return new_repo


async def _poll_events(session: aiohttp.ClientSession, bot: GoyBot, integrations: list[Integration], config: Config) -> None:
    by_repo: dict[tuple[str, str], list[Integration]] = defaultdict(list)
    for item in integrations:
        token = await _auth_token(item, config)
        if token is None and not config.notifications.none_auth_perm:
            continue
        by_repo[(item.repository_name, token or "")].append(item)
    for (repo, token), items in by_repo.items():
        key = f"events:{repo}:{hash(token)}"
        status, _, data = await _get(session, f"/repos/{repo}/events?per_page=100", token or None, key)
        _log.info("events fetch repo=%s status=%s items=%s", repo, status, len(data) if isinstance(data, list) else 0)
        if status != 200 or not isinstance(data, list):
            if status in (301, 302, 308):
                await _auto_fix_moved_repo(session, repo, token or None)
            continue
        watermark = _event_watermarks.get(key)
        ordered = sorted(data, key=lambda event: (str(event.get("created_at") or ""), str(event.get("id") or "")))
        if watermark is None:
            if ordered:
                newest = ordered[-1]
                _event_watermarks[key] = f"{newest.get('created_at') or ''}:{newest.get('id') or ''}"
            continue
        delivered = 0
        newest_marker = watermark
        for event in ordered:
            marker = f"{event.get('created_at') or ''}:{event.get('id') or ''}"
            if marker <= watermark:
                continue
            event_key = f"{_event_key(repo, event)}:{key}"
            if event_key in _seen:
                newest_marker = max(newest_marker, marker)
                continue
            event_type = _event_names.get(str(event.get("type")))
            if not event_type:
                newest_marker = max(newest_marker, marker)
                continue
            enabled = [integration for integration in items if await EventSetting.is_enabled(integration.chat.chat_id, event_type)]
            delivery_failed = False
            for integration in enabled:
                delivery_key = f"{event_key}:{_destination_key(integration)}"
                if delivery_key in _seen:
                    continue
                if event_type == "push":
                    sent = await _send_push(session, bot, integration, repo, event, token or None)
                else:
                    sent = await _send(bot, integration, await _event_text(session, repo, event, token or None, await Chat.get_language(integration.chat.chat_id)))
                if sent:
                    _seen.add(delivery_key)
                else:
                    delivery_failed = True
            if delivery_failed:
                _event_delivery_attempts[event_key] += 1
                if _event_delivery_attempts[event_key] < 3:
                    break
                _log.warning("dropping stalled event %s on %s after 3 failed attempts", event_key, repo)
            if not enabled or all(f"{event_key}:{_destination_key(integration)}" in _seen for integration in enabled):
                _seen.add(event_key)
            newest_marker = max(newest_marker, marker)
            delivered += 1
            if delivered >= _max_new_events_per_repo:
                break
        _event_watermarks[key] = newest_marker
        _log.info("events processed repo=%s new=%s", repo, delivered)


async def _poll_commits(session: aiohttp.ClientSession, bot: GoyBot, integrations: list[Integration], config: Config) -> None:
    by_repo: dict[tuple[str, str], list[Integration]] = defaultdict(list)
    for item in integrations:
        token = await _auth_token(item, config)
        if token is None and not config.notifications.none_auth_perm:
            continue
        by_repo[(item.repository_name, token or "")].append(item)
    for (repo, token), items in by_repo.items():
        cache_key = f"branches:{repo}:{hash(token)}"
        branch_status, _, branches = await _get(session, f"/repos/{repo}/branches?per_page=100", token or None, cache_key)
        if branch_status == 304:
            branches = _branches_cache.get(cache_key, [])
        elif branch_status == 200 and isinstance(branches, list):
            _branches_cache[cache_key] = branches
        else:
            _log.info("branches fetch repo=%s status=%s items=%s", repo, branch_status, len(branches) if isinstance(branches, list) else 0)
            if branch_status in (301, 302, 308):
                await _auto_fix_moved_repo(session, repo, token or None)
            continue
        for branch_data in branches:
            branch = str(branch_data.get("name") or "")
            if not branch:
                continue
            key = f"commits:{repo}:{hash(token)}:{branch}"
            status, _, commits = await _get(session, f"/repos/{repo}/commits?sha={branch}&per_page=20", token or None, key)
            if status == 304:
                continue
            if status != 200 or not isinstance(commits, list) or not commits:
                _log.info("commits fetch repo=%s branch=%s status=%s items=%s", repo, branch, status, len(commits) if isinstance(commits, list) else 0)
                continue
            latest = str(commits[0].get("sha") or "")
            for integration in items:
                cursor_key = f"{_destination_key(integration)}:{repo}:refs/heads/{branch}"
                previous = _commit_watermarks.get(cursor_key)
                if previous is None or not await EventSetting.is_enabled(integration.chat.chat_id, "push"):
                    _commit_watermarks[cursor_key] = latest
                    continue
                if latest == previous:
                    continue
                dest = _destination_key(integration)
                if f"{dest}:{repo}:head:{latest}:before:{previous}" in _delivered_commit_heads:
                    _commit_watermarks[cursor_key] = latest
                    continue
                status, _, compared = await _get(session, f"/repos/{repo}/compare/{previous}...{latest}", token or None, f"commit-range:{repo}:{branch}:{previous}:{latest}")
                new_commits = compared.get("commits") if status == 200 and isinstance(compared, dict) else None
                if new_commits and len(new_commits) < int(compared.get("total_commits") or 0):
                    new_commits = None
                if not new_commits:
                    new_commits = []
                    for commit in commits:
                        if str(commit.get("sha") or "") == previous:
                            new_commits.reverse()
                            break
                        new_commits.append(commit)
                    else:
                        _log.warning("previous commit %s not found for %s:%s, advancing cursor", previous[:7], repo, branch)
                        _commit_watermarks[cursor_key] = latest
                        continue
                if not new_commits:
                    _commit_watermarks[cursor_key] = latest
                    continue
                event = {"type": "PushEvent", "repo": {"name": repo}, "payload": {"ref": f"refs/heads/{branch}", "before": previous, "head": latest, "size": len(new_commits), "commits": new_commits}}
                if await _send_push(session, bot, integration, repo, event, token or None):
                    _commit_watermarks[cursor_key] = latest
                    _log.info("commits processed repo=%s branch=%s new=%s", repo, branch, len(new_commits))


async def poll_once(bot: GoyBot, config: Config) -> None:
    integrations = await Integration.all().prefetch_related("chat", "user")
    async with aiohttp.ClientSession() as session:
        await _poll_notifications(session, bot, integrations)
        await _poll_events(session, bot, integrations, config)
        await _poll_commits(session, bot, integrations, config)


def _cleanup() -> None:
    if len(_seen) > 100000:
        keep = list(_seen)[-50000:]
        _seen.clear()
        _seen.update(keep)


async def poll_loop(bot: GoyBot, config: Config) -> None:
    global _primed
    _load_state()
    while True:
        try:
            await poll_once(bot, config)
            _primed = True
            _cleanup()
            _save_state()
        except asyncio.CancelledError:
            raise
        except Exception:
            import logging
            logging.getLogger("goyifi").exception("GitHub polling cycle failed")
        await asyncio.sleep(max(15, config.notifications.poll_interval))
