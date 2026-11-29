import os
import hmac
import hashlib
import logging
import re
import json
import httpx
import jwt
import time
from typing import Optional
from datetime import datetime, UTC
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session
from .database import Bounty, GitHubPR, Notification, Agent
from .algod_client import NODE_ENV, release_trustless
from .config import settings

logger = logging.getLogger(__name__)

# Cache for GitHub App installation token: { (installation_id): {"token": str, "expires_at": float} }
_installation_token_cache = {}

async def get_github_bot_token(owner: Optional[str] = None, repo: Optional[str] = None) -> Optional[str]:
    """
    Get a GitHub token for the bot.
    Priority:
    1. GitHub App (App ID + Private Key + Installation ID)
    2. GITHUB_TOKEN environment variable
    """
    app_id = settings.GITHUB_APP_ID
    private_key = settings.GITHUB_PRIVATE_KEY
    installation_id = settings.GITHUB_INSTALLATION_ID

    if not (app_id and private_key):
        return settings.GITHUB_TOKEN

    # 1. Generate JWT for the GitHub App (needed for either fetching installation_id or exchanging for token)
    try:
        now = int(time.time())
        jwt_payload = {
            "iat": now - 60,
            "exp": now + (10 * 60),
            "iss": app_id
        }

        # Handle private key (could be a file path or the key content itself)
        if os.path.isfile(private_key):
            with open(private_key, "r") as f:
                private_key_contents = f.read()
        else:
            # Replace escaped newlines if they exist (common when passing via env vars)
            private_key_contents = private_key.replace("\\n", "\n")

        encoded_jwt = jwt.encode(jwt_payload, private_key_contents, algorithm="RS256")
    except Exception as e:
        logger.error(f"Failed to generate GitHub App JWT: {e}")
        return settings.GITHUB_TOKEN

    # 2. Dynamically fetch installation_id if missing and owner/repo provided
    if not installation_id and owner and repo:
        try:
            headers = {
                "Authorization": f"Bearer {encoded_jwt}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "AlgoBounty-Gateway"
            }
            url = f"https://api.github.com/repos/{owner}/{repo}/installation"
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    installation_id = str(resp.json().get("id"))
                else:
                    logger.warning(f"Could not find GitHub installation for {owner}/{repo}: {resp.text}")
        except Exception as e:
            logger.error(f"Error fetching GitHub installation ID: {e}")

    if not installation_id:
        return settings.GITHUB_TOKEN

    # 3. Check cache for this installation_id
    global _installation_token_cache
    cached = _installation_token_cache.get(installation_id)
    if cached and cached["expires_at"] > time.time() + 60:
        return cached["token"]

    try:
        # 4. Exchange JWT for an installation access token
        headers = {
            "Authorization": f"Bearer {encoded_jwt}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "AlgoBounty-Gateway"
        }
        url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"

        async with httpx.AsyncClient() as client:
            resp = await client.post(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()

            _installation_token_cache[installation_id] = {
                "token": data["token"],
                "expires_at": datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
            }
            return data["token"]
    except Exception as e:
        logger.error(f"Failed to get GitHub App installation token: {e}")
        # Fallback to GITHUB_TOKEN if available
        return settings.GITHUB_TOKEN

# Known GitHub webhook event types (non-exhaustive)
KNOWN_EVENT_TYPES = {
    "check_run", "check_suite", "commit_comment", "create", "delete",
    "deployment", "deployment_status", "fork", "gollum",
    "installation", "installation_repositories", "issue_comment",
    "issues", "member", "membership", "milestone", "organization",
    "org_block", "page_build", "ping", "project", "project_card",
    "project_column", "public", "pull_request", "pull_request_review",
    "pull_request_review_comment", "pull_request_review_thread",
    "push", "release", "repository", "secret_scanning_alert",
    "status", "team", "team_add", "watch", "workflow_dispatch",
    "workflow_run",
}

# Regex pattern to match #ALGO-XXXX or ALGO-XXXX
BOUNTY_RE = re.compile(r'(?:#ALGO-|ALGO-)(\d+)', re.IGNORECASE)

def extract_bounty_ids(text: str) -> list[str]:
    """Extract bounty IDs (e.g. 123 from ALGO-123) from text."""
    if not text:
        return []
    return sorted(list(set(BOUNTY_RE.findall(text))))


def normalize_repo_url(url: Optional[str]) -> str:
    """Normalize repository URL for comparison by stripping trailing slashes, .git suffix, and lowercasing."""
    if not url:
        return ""
    normalized = url.strip().rstrip("/")
    if normalized.lower().endswith(".git"):
        normalized = normalized[:-4]
    return normalized.rstrip("/").lower()


def is_worker_authorized(bounty_worker: Optional[str], author: Optional[str], db: Optional[Session] = None) -> bool:
    """Check whether a PR author matches or is authorized for the claimed worker."""
    if not bounty_worker or not author:
        return False
    if bounty_worker == author or bounty_worker.lower() == author.lower():
        return True
    if db is not None:
        agent = db.query(Agent).filter(
            or_(Agent.github_username == author, Agent.address == author)
        ).first()
        if agent and (agent.address == bounty_worker or (agent.github_username and agent.github_username.lower() == bounty_worker.lower())):
            return True
    return False

def verify_webhook_signature(payload_bytes: bytes, signature: str, secret: str) -> bool:
    """
    Verify that a GitHub webhook request includes a valid HMAC-SHA256 signature.

    GitHub sends the signature in the X-Hub-Signature-256 header:
        X-Hub-Signature-256: sha256=<hex_digest>

    Args:
        payload_bytes: Raw request body bytes
        signature: The X-Hub-Signature-256 header value (e.g. "sha256=abcd...")
        secret: The webhook secret string

    Returns:
        True if the signature is valid, False otherwise
    """
    if not secret or not signature:
        return False

    # Extract hex digest after "sha256="
    prefix = "sha256="
    if not signature.startswith(prefix):
        return False

    expected_hex = signature.removeprefix(prefix)

    # Compute HMAC-SHA256
    computed = hmac.new(
        secret.encode("utf-8"),
        payload_bytes,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(computed, expected_hex)


def validate_webhook(event_type: str, secret: str, signature: str,
                     delivery_id: str, raw_body: bytes,
                     client_ip: str) -> tuple:
    """
    Full webhook validation pipeline.

    Returns:
        (ok: bool, reason: str)
        - ok=True  → signature valid and event type known; reason contains delivery_id
        - ok=False → validation failed; reason contains the failure reason
    """
    # 1. Check if secret is configured
    secret_configured = bool(secret)
    if not secret_configured:
        if NODE_ENV == "sandbox":
            logger.warning(
                "GitHub webhook signature verification SKIPPED: "
                "GITHUB_WEBHOOK_SECRET is not set (dev mode)."
            )
            return True, delivery_id
        else:
            logger.error(
                f"GitHub webhook REJECTED: GITHUB_WEBHOOK_SECRET is not set in {NODE_ENV} mode "
                f"(delivery={delivery_id}, ip={client_ip})"
            )
            return False, "GITHUB_WEBHOOK_SECRET not configured"

    # 2. Validate event type
    if not event_type:
        logger.warning(
            f"GitHub webhook REJECTED: missing X-GitHub-Event header "
            f"(delivery={delivery_id}, ip={client_ip})"
        )
        return False, "Missing X-GitHub-Event header"

    if event_type not in KNOWN_EVENT_TYPES:
        logger.warning(
            f"GitHub webhook REJECTED: unknown event type '{event_type}' "
            f"(delivery={delivery_id}, ip={client_ip})"
        )
        return False, f"Unknown event type: {event_type}"

    # 3. Validate HMAC signature (constant-time comparison)
    if not verify_webhook_signature(raw_body, signature, secret):
        logger.warning(
            f"GitHub webhook REJECTED: invalid signature "
            f"(delivery={delivery_id}, ip={client_ip}, event={event_type})"
        )
        return False, "Invalid webhook signature"

    logger.info(
        f"GitHub webhook OK: event={event_type} delivery={delivery_id}"
    )
    return True, delivery_id


async def post_github_comment_and_labels(
    repo_url: str,
    number: int,
    comment: Optional[str] = None,
    add_labels: Optional[list[str]] = None,
    remove_labels: Optional[list[str]] = None
):
    """
    Post a comment and/or update labels on a GitHub issue or PR.
    """
    # Extract owner and repo from URL
    match = re.search(r'github\.com/([^/]+)/([^/]+)', repo_url)
    owner = match.group(1) if match else None
    repo = match.group(2) if match else None

    token = await get_github_bot_token(owner, repo)

    if token and owner and repo:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "AlgoBounty-Gateway"
        }
        async with httpx.AsyncClient() as client:
            # 1. Post comment
            if comment:
                api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/comments"
                try:
                    resp = await client.post(api_url, json={"body": comment}, headers=headers)
                    resp.raise_for_status()
                    logger.info(f"Successfully posted comment to GitHub: {api_url}")
                except Exception as e:
                    logger.error(f"Failed to post comment to GitHub: {e}")

            # 2. Add labels
            if add_labels:
                api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/labels"
                try:
                    resp = await client.post(api_url, json={"labels": add_labels}, headers=headers)
                    resp.raise_for_status()
                    logger.info(f"Successfully added labels to GitHub: {add_labels}")
                except Exception as e:
                    logger.error(f"Failed to add labels to GitHub: {e}")

            # 3. Remove labels
            if remove_labels:
                for label in remove_labels:
                    api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/labels/{label}"
                    try:
                        resp = await client.delete(api_url, headers=headers)
                        # 404 is acceptable if label wasn't there
                        if resp.status_code != 404:
                            resp.raise_for_status()
                        logger.info(f"Successfully removed label from GitHub: {label}")
                    except Exception as e:
                        logger.error(f"Failed to remove label from GitHub {label}: {e}")
        return

    # Fallback to logging
    log_file = "github_bot_comments.log"
    timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    log_entry = {
        "timestamp": timestamp,
        "repo_url": repo_url,
        "number": number,
        "comment": comment,
        "add_labels": add_labels,
        "remove_labels": remove_labels
    }
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(log_entry) + "\n")

    print(f"\n[MOCK GITHUB BOT] Update on {repo_url}#{number}:")
    if comment: print(f"Comment: {comment}")
    if add_labels: print(f"Add Labels: {add_labels}")
    if remove_labels: print(f"Remove Labels: {remove_labels}")

async def log_bot_comment(repo_url: str, issue_or_pr_number: int, comment_text: str):
    """
    Deprecated: use post_github_comment_and_labels instead.
    """
    await post_github_comment_and_labels(repo_url, issue_or_pr_number, comment=comment_text)


async def _set_commit_status(
    repo_url: str,
    sha: str,
    state: str,
    description: str = "",
    context: str = "algobounty/trustless",
    target_url: str = "",
) -> None:
    """Set a GitHub commit status check on the given SHA (T024 / US2/AC2).

    Args:
        repo_url:    Repository HTML URL (e.g. https://github.com/org/repo).
        sha:         The full commit SHA to update.
        state:       One of 'pending', 'success', 'failure', 'error'.
        description: Human-readable status message (max 140 chars).
        context:     Unique name for this status check.
        target_url:  Optional link to more details (e.g. dashboard).
    """
    match = re.search(r'github\.com/([^/]+)/([^/]+)', repo_url)
    if not match:
        logger.warning(f"[GITHUB] _set_commit_status: cannot parse repo_url={repo_url}")
        return

    owner = match.group(1)
    repo = match.group(2)
    token = await get_github_bot_token(owner, repo)

    if not token:
        logger.warning("[GITHUB] _set_commit_status: no token available, skipping status update")
        return

    api_url = f"https://api.github.com/repos/{owner}/{repo}/statuses/{sha}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "AlgoBounty-Gateway",
    }
    body: dict = {"state": state, "description": description[:140], "context": context}
    if target_url:
        body["target_url"] = target_url

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(api_url, json=body, headers=headers)
            resp.raise_for_status()
            logger.info(f"[GITHUB] Commit status '{state}' set on {sha[:7]} ({context})")
    except Exception as exc:
        logger.error(f"[GITHUB] Failed to set commit status on {sha[:7]}: {exc}")

async def handle_issue_event(db: Session, payload: dict):
    """
    Handle GitHub issue webhook events.
    Convert issue to pending bounty if it has a 'bounty' label or title tag.
    """
    action = payload.get("action")
    issue = payload.get("issue", {})
    repo = payload.get("repository", {})
    
    if action not in ["opened", "labeled", "closed"]:
        return

    if action == "closed":
        issue_number = issue.get("number")
        bounty_id = f"b_{issue_number}"
        bounty = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
        if not bounty:
            return
            
        actor = payload.get("sender", {}).get("login")
        
        worker_agent = (
            db.query(Agent).filter(Agent.github_username == actor).first()
            or db.query(Agent).filter(Agent.address == actor).first()
        )
        
        if bounty.status in ["claimed", "submitted"]:
            if not bounty.is_hitm:
                tx_id = None
                recipient_addr = worker_agent.address if worker_agent else None
                if not recipient_addr:
                    if settings.ALGORAND_NETWORK == "sandbox" or os.environ.get("TESTING") == "True":
                        recipient_addr = actor
                    else:
                        logger.warning(f"[GITHUB] Cannot auto-approve bounty {bounty_id}: issue closed by @{actor} without linked wallet.")
                        comment_text = (
                            f"⚠️ **Auto-Release Blocked**\n\n"
                            f"GitHub user @{actor} closed this issue, but their GitHub username is not linked to an Algorand wallet address.\n"
                            f"Please link your wallet address on the dashboard to receive your payout!"
                        )
                        await post_github_comment_and_labels(bounty.repo_url, issue_number, comment=comment_text)
                        return
                    
                if bounty.app_id:
                    payout_result = release_trustless(
                        app_id=bounty.app_id,
                        worker_address=recipient_addr,
                    )
                    if not payout_result["success"]:
                        logger.error(f"[GITHUB] release_trustless failed for bounty {bounty_id}: {payout_result['error']}")
                        return
                    tx_id = payout_result["tx_id"]
                    
                bounty.status = "closed"
                bounty.payout_type = "PAYOUT"
                bounty.worker = actor
                db.commit()
                
                comment_text = (
                    f"🎉 **Bounty Completed & Funds Released!**\n\n"
                    f"Issue `ALGO-{issue_number}` has been closed by @{actor}. "
                    f"The escrow has been closed, and funds have been automatically released!\n"
                    + (f"- **Payout TX**: `{tx_id}`" if tx_id else "")
                )
                await post_github_comment_and_labels(
                    bounty.repo_url, issue_number,
                    comment=comment_text,
                    add_labels=["bounty:approved"],
                    remove_labels=["bounty:submitted", "bounty:claimed"]
                )
                
                if worker_agent:
                    worker_agent.karma += 5
                    worker_agent.completed_bounties += 1
                    db.commit()
            else:
                comment_text = (
                    f"⚠️ **Issue Closed - Awaiting Escrow Release**\n\n"
                    f"Issue `ALGO-{issue_number}` has been closed by @{actor}, but this bounty is in **HITM Mode**.\n"
                    f"Creator @{bounty.creator} must sign the release transaction on the dashboard to pay the worker."
                )
                await post_github_comment_and_labels(bounty.repo_url, issue_number, comment=comment_text)
        return

    labels = [label.get("name") for label in issue.get("labels", [])]
    title = issue.get("title", "")
    
    # Check if this issue is meant to be a bounty
    is_bounty = "bounty" in labels or "algo-bounty" in labels or title.startswith("[ALGO-BOUNTY]")
    if not is_bounty:
        return
        
    # Generate bounty_id from issue ID or node_id
    issue_number = issue.get("number")
    bounty_id = f"b_{issue_number}"
    
    # Check if bounty already exists
    existing = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if existing:
        return
        
    # Extract amount from body (fallback to 10 ALGO = 10,000,000 microALGO)
    body = issue.get("body", "") or ""
    amount = 10000000  # Default 10 ALGO
    match = re.search(r'(?:amount|price|bounty):\s*(\d+)', body, re.IGNORECASE)
    if match:
        amount = int(match.group(1))
        
    is_hitm = "hitm" in body.lower()
    
    # Create bounty in pending_payment state
    bounty = Bounty(
        bounty_id=bounty_id,
        app_id=None,  # Not deployed yet
        status="pending_payment",
        creator=issue.get("user", {}).get("login", "unknown_creator"),
        amount=amount,
        asset_id=0,
        is_hitm=is_hitm,
        description=issue.get("title", "") + "\n\n" + body[:200],
        repo_url=repo.get("html_url", ""),
        karma_requirement=0
    )
    db.add(bounty)
    db.commit()
    
    # Post Bot comment on GitHub issue
    comment_text = (
        f"🎯 **AlgoBounty Detected**\n\n"
        f"An issue has been flagged as a bounty!\n"
        f"- **Proposed Amount**: {amount / 1_000_000} ALGO\n"
        f"- **Status**: Pending Payment (Deploy escrow to activate)\n"
        f"- **Bounty ID**: `ALGO-{issue_number}`\n\n"
        f"[📋 Deploy Escrow & Activate on Dashboard](http://localhost:8000/dashboard?bounty_id={bounty_id})"
    )
    await post_github_comment_and_labels(
        bounty.repo_url, issue_number,
        comment=comment_text,
        add_labels=["bounty:open"]
    )

async def handle_pr_event(db: Session, payload: dict):
    """
    Handle GitHub pull request webhook events.
    Auto-claims or links bounty based on PR references.
    """
    action = payload.get("action")
    pr = payload.get("pull_request", {})
    repo = payload.get("repository", {})
    
    if action not in ["opened", "synchronize", "closed"]:
        return
        
    title = pr.get("title", "")
    body = pr.get("body", "") or ""
    pr_number = pr.get("number")
    author = pr.get("user", {}).get("login")
    
    # Scan for #ALGO-XXXX or ALGO-XXXX (multiple allowed)
    issue_numbers = extract_bounty_ids(f"{title} {body}")
    if not issue_numbers:
        return
        
    bounty_ids = [f"b_{issue_number}" for issue_number in issue_numbers]
    repo_url = repo.get("html_url", "")

    # Pre-fetch bounties and existing PRs
    bounties = db.query(Bounty).filter(Bounty.bounty_id.in_(bounty_ids)).all()
    bounty_by_id = {b.bounty_id: b for b in bounties}

    existing_prs = db.query(GitHubPR).filter(
        GitHubPR.pr_number == pr_number,
        GitHubPR.repo_url == repo_url,
        GitHubPR.bounty_id.in_(bounty_ids)
    ).all()
    existing_pr_bounty_ids = {pr.bounty_id for pr in existing_prs}

    worker_agent = None
    if author:
        worker_agent = db.query(Agent).filter(
            or_(
                and_(
                    Agent.github_username.isnot(None),
                    func.lower(Agent.github_username) == author.lower(),
                ),
                Agent.address == author,
            )
        ).first()

    for issue_number in issue_numbers:
        bounty_id = f"b_{issue_number}"
        
        # Find the corresponding bounty
        bounty = bounty_by_id.get(bounty_id)
        if not bounty:
            continue

        # Normalize and verify repository matching
        norm_event_repo = normalize_repo_url(repo_url)
        norm_bounty_repo = normalize_repo_url(bounty.repo_url)
        if not norm_event_repo or not norm_bounty_repo or norm_event_repo != norm_bounty_repo:
            logger.warning(
                f"[SECURITY] Mismatched repository URL for bounty {bounty_id}: "
                f"event repository '{repo_url}' != bounty repository '{bounty.repo_url}'. "
                f"Skipping linking and transition."
            )
            continue

        # Enforce worker claim isolation
        if bounty.status == "claimed" and bounty.worker and not is_worker_authorized(bounty.worker, author, db):
            logger.warning(
                f"[SECURITY] Worker claim isolation violation for bounty {bounty_id}: "
                f"bounty is claimed by '{bounty.worker}', but PR #{pr_number} action '{action}' is by '{author}'. "
                f"Rejecting unauthorized transition attempt."
            )
            continue

        claim_screening = None
        if action in ["opened", "synchronize"] and bounty.status == "open":
            claim_target = worker_agent.address if worker_agent else (author or "")
            if claim_target:
                from .screening import (
                    SCREENING_STATUS_BLOCKED,
                    record_screening_audit,
                    screen_address,
                )

                claim_screening = screen_address(claim_target, db=db)
                record_screening_audit(
                    db,
                    claim_screening,
                    action="webhook_claim",
                    bounty_id=bounty.bounty_id,
                )
                if settings.REQUIRE_SCREENING and claim_screening.status == SCREENING_STATUS_BLOCKED:
                    logger.warning(
                        f"[COMPLIANCE] Auto-claim blocked for bounty {bounty.bounty_id}: "
                        f"worker '{claim_target}' failed OFAC/sanctions screening ({claim_screening.reason})."
                    )
                    comment_text = (
                        f"🚫 **Auto-Claim Blocked by Sanctions Screening**\n\n"
                        f"PR #{pr_number} by @{author} cannot auto-claim this bounty because `{claim_target}` was blocked by OFAC/sanctions policy.\n"
                        + (f"- **Reason**: {claim_screening.reason}" if claim_screening.reason else "")
                    )
                    await post_github_comment_and_labels(
                        bounty.repo_url,
                        int(issue_number),
                        comment=comment_text,
                    )
                    continue

        if bounty_id not in existing_pr_bounty_ids:
            new_pr = GitHubPR(
                pr_number=pr_number,
                repo_url=repo_url,
                bounty_id=bounty_id,
                state=pr.get("state", "open"),
                author=author
            )
            db.add(new_pr)
            existing_pr_bounty_ids.add(bounty_id) # Prevent duplicates if multiple same issue numbers

        # Handle PR lifecycle actions for each linked bounty
        if action in ["opened", "synchronize"]:
            # If bounty is open, auto-claim it for this worker if not already claimed
            if bounty.status == "open":
                bounty.status = "claimed"
                bounty.worker = worker_agent.address if worker_agent else author
                if claim_screening is not None:
                    bounty.worker_screening_status = claim_screening.status
                    bounty.worker_screened_at = claim_screening.screened_at
                    bounty.worker_screening_hash = claim_screening.screening_hash
                db.commit()
                
                comment_text = (
                    f"🤝 **Bounty Claimed!**\n\n"
                    f"GitHub user @{author} has claimed this bounty by opening PR #{pr_number}.\n"
                    f"The bounty status has transitioned to **CLAIMED**.\n"
                    f"Submit your work on the dashboard to trigger review."
                )
                await post_github_comment_and_labels(
                    bounty.repo_url, int(issue_number),
                    comment=comment_text,
                    add_labels=["bounty:claimed"]
                )

                # Set GitHub commit status to pending (US2/AC2 — T024)
                pr_html_url = pr.get("head", {}).get("repo", {}).get("html_url", repo_url)
                commit_sha = pr.get("head", {}).get("sha", "")
                if commit_sha:
                    await _set_commit_status(
                        repo_url=pr_html_url,
                        sha=commit_sha,
                        state="pending",
                        description=f"Bounty ALGO-{issue_number}: awaiting work submission",
                        context="algobounty/trustless",
                    )
                
            # If bounty is claimed, transition to submitted
            elif bounty.status == "claimed" and is_worker_authorized(bounty.worker, author, db):
                bounty.status = "submitted"
                db.commit()

                comment_text = (
                    f"🚀 **Solution Submitted!**\n\n"
                    f"Worker @{author} has submitted their PR #{pr_number} for review.\n"
                    f"The bounty status is now **SUBMITTED**.\n"
                    f"- **HITM Review**: {'Enabled (7-day window)' if bounty.is_hitm else 'Disabled (Trustless auto-release)'}"
                )
                await post_github_comment_and_labels(
                    bounty.repo_url, int(issue_number),
                    comment=comment_text,
                    add_labels=["bounty:submitted"],
                    remove_labels=["bounty:claimed"]
                )

                # Notify creator
                creator_notif = Notification(
                    recipient=bounty.creator,
                    message=f"Bounty ALGO-{issue_number} has a new solution submitted by GitHub user @{author}."
                )
                db.add(creator_notif)
                db.commit()

        elif action == "closed" and pr.get("merged") is True:
            # PR Merged! If trustless mode is on, auto-approve the payout!
            if bounty.status in ["claimed", "submitted"]:
                if bounty.worker and not is_worker_authorized(bounty.worker, author, db):
                    logger.warning(
                        f"[SECURITY] Worker claim isolation violation on merge for bounty {bounty.bounty_id}: "
                        f"bounty worker is '{bounty.worker}', but merged PR #{pr_number} author is '{author}'. "
                        f"Skipping auto-payout."
                    )
                    continue
                if not bounty.is_hitm:
                    recipient_addr = worker_agent.address if worker_agent else None
                    if not recipient_addr:
                        if settings.ALGORAND_NETWORK == "sandbox" or os.environ.get("TESTING") == "True":
                            recipient_addr = author
                        else:
                            logger.warning(
                                f"[GITHUB] Cannot auto-approve bounty {bounty.bounty_id}: "
                                f"worker @{author} does not have a linked wallet address."
                            )
                            comment_text = (
                                f"⚠️ **Auto-Release Blocked**\n\n"
                                f"PR #{pr_number} has been merged, but worker @{author}'s GitHub username is not linked to an Algorand wallet address.\n"
                                f"Please link your wallet address on the dashboard to receive your payout!"
                            )
                            await post_github_comment_and_labels(bounty.repo_url, int(issue_number), comment=comment_text)
                            continue

                    from .screening import (
                        SCREENING_STATUS_BLOCKED,
                        record_screening_audit,
                        screen_address,
                    )

                    worker_screening = screen_address(recipient_addr, db=db)
                    record_screening_audit(
                        db,
                        worker_screening,
                        action="webhook_payout",
                        bounty_id=bounty.bounty_id,
                    )
                    bounty.worker_screening_status = worker_screening.status
                    bounty.worker_screened_at = worker_screening.screened_at
                    bounty.worker_screening_hash = worker_screening.screening_hash

                    if settings.REQUIRE_SCREENING and worker_screening.status == SCREENING_STATUS_BLOCKED:
                        db.commit()
                        logger.warning(
                            f"[COMPLIANCE] Auto-release blocked for bounty {bounty.bounty_id}: "
                            f"worker '{recipient_addr}' failed OFAC/sanctions screening ({worker_screening.reason})."
                        )
                        comment_text = (
                            f"🚫 **Auto-Release Blocked by Sanctions Screening**\n\n"
                            f"PR #{pr_number} has been merged, but trustless payout to `{recipient_addr}` was blocked by OFAC/sanctions policy.\n"
                            + (f"- **Reason**: {worker_screening.reason}" if worker_screening.reason else "")
                        )
                        await post_github_comment_and_labels(bounty.repo_url, int(issue_number), comment=comment_text)
                        continue

                    tx_id = None
                    if bounty.app_id:
                        payout_result = release_trustless(
                            app_id=bounty.app_id,
                            worker_address=recipient_addr,
                        )
                        if not payout_result["success"]:
                            logger.error(
                                f"[GITHUB] release_trustless failed for bounty "
                                f"{bounty.bounty_id}: {payout_result['error']}"
                            )
                            # Do not update DB status — payout did not execute
                            continue
                        tx_id = payout_result["tx_id"]

                    bounty.status = "closed"
                    bounty.payout_type = "PAYOUT"
                    db.commit()

                    comment_text = (
                        f"🎉 **Bounty Completed & Funds Released!**\n\n"
                        f"PR #{pr_number} has been merged. Since this bounty was in **Trustless Mode**, "
                        f"the escrow has been closed, and funds have been automatically released to @{author}!\n"
                        + (f"- **Payout TX**: `{tx_id}`" if tx_id else "")
                    )
                    await post_github_comment_and_labels(
                        bounty.repo_url, int(issue_number),
                        comment=comment_text,
                        add_labels=["bounty:approved"],
                        remove_labels=["bounty:submitted", "bounty:claimed"]
                    )

                    # Reward karma
                    if worker_agent:
                        worker_agent.karma += 5
                        worker_agent.completed_bounties += 1
                        db.commit()
                else:
                    # HITM mode: require human approval, remind creator
                    comment_text = (
                        f"⚠️ **PR Merged - Awaiting Escrow Release**\n\n"
                        f"PR #{pr_number} has been merged, but this bounty is in **HITM Mode** (Human-in-the-Middle).\n"
                        f"Creator @{bounty.creator} must sign the release transaction on the dashboard to pay the worker."
                    )
                    await post_github_comment_and_labels(bounty.repo_url, int(issue_number), comment=comment_text)


async def check_github_contribution_state(bounty, db: Optional[Session] = None) -> dict:
    """
    Checks GitHub API for the status of linked PRs or issue close events.
    Returns: { "state": "merged"|"closed"|"open", "sha": str, "event_id": str }
    """
    if not bounty.repo_url:
        return {"state": "open", "sha": "", "event_id": ""}

    # Extract owner and repo from repo_url
    match = re.search(r"github\.com/([^/]+)/([^/]+)", bounty.repo_url)
    if not match:
        return {"state": "open", "sha": "", "event_id": ""}

    owner, repo = match.group(1), match.group(2).rstrip(".git")
    token = await get_github_bot_token(owner=owner, repo=repo)
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"token {token}"

    async with httpx.AsyncClient() as client:
        # Check linked GitHubPRs from DB first if db provided
        if db:
            pr_records = db.query(GitHubPR).filter(GitHubPR.bounty_id == bounty.bounty_id).all()
            for pr in pr_records:
                url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr.pr_number}"
                res = await client.get(url, headers=headers)
                if res.status_code == 200:
                    data = res.json()
                    if data.get("merged"):
                        pr_author = (data.get("user") or {}).get("login")
                        if bounty.worker and (not pr_author or not is_worker_authorized(bounty.worker, pr_author, db)):
                            continue
                        sha = data.get("merge_commit_sha") or f"pr_{pr.pr_number}_merged"
                        return {"state": "merged", "sha": sha, "event_id": f"pr_{pr.pr_number}"}

        # Fallback: query PRs for repo matching bounty_id or status
        url = f"https://api.github.com/repos/{owner}/{repo}/pulls?state=closed"
        res = await client.get(url, headers=headers)
        if res.status_code == 200:
            prs = res.json()
            for pr in prs:
                title = pr.get("title", "")
                body = pr.get("body", "") or ""
                if bounty.bounty_id in title or bounty.bounty_id in body:
                    if pr.get("merged_at"):
                        pr_author = (pr.get("user") or {}).get("login")
                        if bounty.worker and (not pr_author or not is_worker_authorized(bounty.worker, pr_author, db)):
                            continue
                        sha = pr.get("merge_commit_sha") or f"pr_{pr['number']}_merged"
                        return {"state": "merged", "sha": sha, "event_id": f"pr_{pr['number']}"}

    return {"state": "open", "sha": "", "event_id": ""}
