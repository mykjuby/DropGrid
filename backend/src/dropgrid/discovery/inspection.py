"""Read-only access evidence and explicit assistant inspection, separate from human labels."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from dropgrid.db.models import CommunityDiscoveryCandidate, utcnow
from dropgrid.integrations.vk.models import VKCommunity
from dropgrid.services.catalog import ConflictError, get_entity


def suggestion_access(group: VKCommunity, account_id: UUID) -> dict[str, Any]:
    return {
        "state": "available"
        if group.can_suggest == 1
        else "blocked"
        if group.can_suggest == 0
        else "unknown",
        "can_suggest": group.can_suggest,
        "is_member": group.is_member,
        "account_id": str(account_id),
        "checked_at": utcnow().isoformat(),
    }


async def record_inspection(
    session: AsyncSession,
    candidate_id: UUID,
    decision: Literal["approved", "rejected", "uncertain"],
    note: str,
    access: dict[str, Any],
) -> None:
    """Explicit operator-delegated inspection; no Grid membership or human training labels."""
    row = await get_entity(session, CommunityDiscoveryCandidate, candidate_id, with_for_update=True)
    if row.human_status is not None or row.status in {"approved", "rejected"}:
        raise ConflictError("Preserve existing operator decisions")
    if (
        decision not in {"approved", "rejected", "uncertain"}
        or not note.strip()
        or len(note) > 2000
    ):
        raise ConflictError("Invalid inspection")
    if decision == "approved" and access.get("state") != "available":
        raise ConflictError("Unverified suggestion access cannot pass inspection")
    reason = dict(row.reason)
    reason["suggestion_access"] = access
    reason["inspection"] = {
        "source": "codex",
        "decision": decision,
        "note": note,
        "checked_at": utcnow().isoformat(),
    }
    if decision == "rejected" and row.status != "duplicate":
        row.status = "unavailable"
        reason["filter"] = "inspection_rejected"
        reason["confidence"] = "needs_review"
    elif decision == "uncertain":
        reason["confidence"] = "needs_review"
    row.reason = reason
