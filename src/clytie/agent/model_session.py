"""Short-lived opaque keys. No ledger content or platform identifiers leave this boundary."""

import hashlib
import hmac
import json
import secrets
from itertools import count

from clytie.sdk.types import ModelSession


class ChatSessions:
    def __init__(self):
        self.salt = secrets.token_bytes(32)
        self.boot = secrets.token_hex(16)
        self.counter = count(1)
        self.versions = {}
        self.scopes = {}
        self.settings = None

    def invalidate(self, conversation_id=None):
        """The global counter also supersedes all older local changes."""
        self.versions[conversation_id] = next(self.counter)

    def digest(self, *fields):
        data = json.dumps(fields, ensure_ascii=False, sort_keys=True, default=str).encode()
        return hmac.new(self.salt, data, hashlib.sha256).hexdigest()

    def describe(self, agent, conversation, snapshot, messages):
        admission = agent.admission
        cid = conversation.conversation_id
        address = (conversation.channel_id, cid)
        head_count = 1 + len(messages) - snapshot.request_length
        purpose = "proactive" if snapshot.proactive else "reply"
        settings = self.digest(
            agent.config,
            agent.persona.sha256,
            admission.mode,
            admission.owner,
            admission.test,
            agent.protection.active,
        )
        if self.settings != settings:
            self.invalidate()
            self.settings = settings
        scope = self.digest(conversation.scene, admission.conversations.get(cid))
        if self.scopes.get(cid) != scope:
            self.invalidate(cid)
            self.scopes[cid] = scope
        version = max(self.versions[None], self.versions[cid])
        return ModelSession(
            key=self.digest(agent.cid, address, conversation.kind, purpose),
            epoch=f"{self.boot}-{version}",
            head_count=head_count,
            stable_count=head_count + len(snapshot.images.lines),
        )
