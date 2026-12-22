"""Translate typed XHS actions to bounded, one-shot SDK calls."""

from fat_fish.external_platform.xhs_interaction import Evidence, InteractionLedger, Page
from fat_fish.external_platform.xhs_interaction_evidence import Detail, native_id
from fat_fish.external_platform.xhs_interaction_policy import fingerprint


def _comment(raw, mentions, timestamps):
    cid = native_id(raw["id"])
    row = dict(id=cid, noteId=raw["note_id"], content=raw["content"],
               userInfo=dict(userId=raw["user_info"]["user_id"]),
               invalid=raw.get("invalid"), status=raw.get("status"))
    parent = raw.get("target_comment")
    if parent:
        row["targetComment"] = dict(id=parent["id"], userInfo=dict(userId=parent["user_info"]["user_id"]))
    for target in raw.get("at_users") or ():
        mentions.add((cid, native_id(target["user_id"])))
    created = raw.get("create_time")
    if type(created) is int:
        timestamps[cid] = created // 1000 if created > 10**12 else created
    return row


def _evidence(account, card, comments):
    note = native_id(card["note_id"])
    author = native_id(card["user"]["user_id"])
    mentions, timestamps, roots = set(), {}, []
    for raw in comments:
        try:
            row = _comment(raw, mentions, timestamps)
        except (ValueError, KeyError, TypeError):
            continue
        subs = []
        for child in raw.get("sub_comments") or ():
            try:
                subs.append(_comment(child, mentions, timestamps))
            except (ValueError, KeyError, TypeError):
                continue
        row["subComments"] = subs
        roots.append(row)
    detail = Detail(dict(note=dict(noteId=note, title=card.get("title", ""), desc=card.get("desc", ""),
                                   user=dict(userId=author), imageList=[]),
                         comments=dict(list=roots)), note)
    state = card.get("interact_info") or {}
    return Evidence(detail, account, public=card.get("public_verified") is True,
                    mentions=frozenset(mentions), liked=state.get("liked"),
                    favorited=state.get("collected")), timestamps


class InteractionTransport:
    """Host supplies identity-checked call(), read(), account and root."""

    def interaction_ledger(self):
        return InteractionLedger(self.root / "xhs-interaction.sqlite3", self.account)

    async def _snapshot(self, task, *, comments=True):
        card = await self.read(task)
        if not comments or card.get("public_verified") is not True:
            return _evidence(self.account, card, ())
        page = await self.call("get_comments", native_id(card["note_id"]),
                               xsec_token=card.get("xsec_token") or "")
        return _evidence(self.account, card, page["comments"])

    async def interaction_evidence(self, task, scope):
        return (await self._snapshot(task))[0]

    async def poll_interactions(self):
        async def fetch(cursor):
            result = await self.call("get_notification_mentions", cursor=cursor or "")
            events = []
            for raw in result["message_list"]:
                note = (raw.get("item_info") or {}).get("id")
                comment = (raw.get("comment_info") or {}).get("id")
                if note and comment:
                    events.append((native_id(note), native_id(comment)))
            if result.get("has_more") and not result.get("cursor"):
                raise ValueError("missing continuation")
            return Page(tuple(events), result["cursor"] if result.get("has_more") else None)
        return await self.interaction_ledger().poll_async("mentions", fetch)

    async def submit_interaction(self, intent):
        note = native_id(intent.note)
        action = intent.action
        if action == "reply":
            # The SDK reply helper retries rate limits even with transport retries disabled.
            result = await self.call("_main_api_post", "/api/sns/web/v1/comment/post",
                                     {"note_id": note, "target_comment_id": native_id(intent.parent),
                                      "content": intent.body, "at_users": []})
        elif action == "comment":
            result = await self.call("post_comment", note, intent.body)
        elif action in ("like", "favorite"):
            await self.call(action + "_note", note)
            return dict(evidence=(await self._snapshot(note, comments=False))[0])
        else:
            raise ValueError("no verified structured mention capability")
        comment_id = (result.get("comment") or {}).get("id") or result.get("comment_id")
        return await self.interaction_receipt(intent.operation, note, expected=comment_id)

    async def interaction_receipt(self, operation, note, *, expected=None):
        db = self.interaction_ledger()
        with db.transaction() as con:
            row = con.execute("SELECT * FROM xhs_action WHERE bot=? AND op=? AND note=?",
                              (self.account, operation, note)).fetchone()
        if not row:
            raise ValueError("unknown operation")
        e, times = await self._snapshot(note, comments=row["action"] not in ("like", "favorite"))
        matches = [c.id for c in e.detail.comments.values()
                   if c.author == self.account and c.parent == row["parent"] and c.target == row["target"]
                   and fingerprint(c.body) == row["body"] and (not expected or expected == c.id)
                   and row["started"] <= times.get(c.id, -1) <= row["started"] + 300]
        if len(matches) == 1:
            return dict(evidence=e, comment_id=matches[0], created=times[matches[0]])
        return dict(evidence=e)
