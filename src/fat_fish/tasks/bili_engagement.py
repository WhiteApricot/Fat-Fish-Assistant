"""Select and submit one authorized Bilibili interaction."""

import asyncio

from fat_fish.tasks.executor import ReadSlice


MIN_EXPLORATION_VIDEO_VIEWS = 300
PRIVATE_RECOMMENDATION_SUBTITLE_CHARS = 2200
PRIVATE_RECOMMENDATION_SUBTITLE_LINES = 36



def engagement_revisions(self, owner, evidence):
    from fat_fish.external_platform.autonomous_comments import public_video_commentable

    options = {}
    if (self.card_indexed is not None and self.autonomous_comments is not None
            and not self.autonomous_comments.target_allowed(evidence.get("metadata", {}).get("author_id"))):
        return options
    if self.autonomous_likes is not None:
        revision = self.autonomous_likes.revision(owner, evidence)
        if revision is not None:
            options["like"] = revision
    if self.autonomous_favorites is not None:
        revision = self.autonomous_favorites.revision(owner, evidence)
        if revision is not None:
            options["favorite"] = revision
    coords = evidence.get("metadata", {}).get("comment_target") or {}
    if self.autonomous_comments is not None and (
            (coords.get("oid") and coords.get("type") in {11, 17}) or public_video_commentable(evidence)):
        revision = self.autonomous_comments.revision()
        if revision is not None:
            options["comment"] = revision
    return options


async def engagement_slice(self, lease, message, scope, authorize):
    seed = lease.payload
    checkpoint = lease.checkpoint
    evidence = checkpoint["engagement_evidence"]
    allowed = checkpoint["engagement_revisions"]
    owner = seed["principal"]

    def live():
        return authorize() and self.store.authorizes_effect(lease)

    async def current_actions():
        if not await asyncio.to_thread(live):
            return {}
        if self.card_indexed is not None and not await self.card_indexed(
            message, owner, evidence["source"]["url"], checkpoint.get("engagement_card"), exploration=True,
        ):
            return {}
        current = await asyncio.to_thread(self._engagement_revisions, owner, evidence)
        return {name: revision for name, revision in allowed.items() if current.get(name) == revision}

    if not (permitted := await current_actions()):
        return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
    if proposal := checkpoint.get("engagement_proposal"):
        if self.public_text is not None and not checkpoint.get("chat_core_draft"):
            return ReadSlice({**evidence, "interaction": {"state": "proposal_superseded"}})
        action = proposal["action"]
        if action not in permitted:
            return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
        revision = permitted[action]
        if action in {"like", "favorite"}:
            service = self.autonomous_likes if action == "like" else self.autonomous_favorites
            outcome = await service.submit(owner, lease.task_id, evidence, proposal["text"], revision, live)
            result = {**outcome, "state": outcome["status"]}
            result.pop("status")
        else:
            result = await self.autonomous_comments.submit(message, owner, lease.task_id, evidence, proposal["text"],
                                                           revision, live)
        return ReadSlice({**evidence, "interaction": {"action": action, **result}})
    run = getattr(self._public_writer(message), "suggest_engagement", None)
    if not callable(run):
        return ReadSlice({**evidence, "interaction": {"state": "skipped"}})

    async def may_propose():
        return bool(await current_actions())

    proposal = await run(scope, evidence, seed["exploration"]["topic"], tuple(permitted), may_propose)
    if (not isinstance(proposal, dict) or set(proposal) != {"action", "text"}
            or not isinstance(proposal["action"], str) or proposal["action"] not in permitted
            or not isinstance(proposal["text"], str) or proposal["action"] not in await current_actions()):
        return ReadSlice({**evidence, "interaction": {"state": "skipped"}})
    return ReadSlice(self._draft_checkpoint(checkpoint, engagement_proposal=proposal), resume_after=0)
