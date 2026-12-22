"""SQLite 原子账本；事务内没有 await，所有应用时间来自注入时钟。"""

import json
import sqlite3
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from threading import Lock
from uuid import uuid4
from weakref import WeakSet

from clytie.plugin_host.material_images import HostedToolResult
from clytie.sdk.types import FeedStats, ProactiveOutcome
from clytie.storage.owner import before_storage_commit

from .projection import capability_origin, redact, visible

SCHEMA_VERSION = 6
EXEC_TERMINAL = {"ok", "error", "denied", "cancelled", "interrupted"}
INTENT_TERMINAL = {"sent", "failed", "unknown"}
TABLES = {"inbound", "inbound_media", "record", "invocation", "intent", "attempt", "dedupe"}
MEDIA_INDEX = """CREATE INDEX media_record ON inbound_media(json_extract(data,'$.record_id'))"""
ACTIVE_RECORD = (
    "(json_extract(data,'$.exec_status') IN ('running','pending') "
    "OR json_extract(data,'$.delivery_status')='pending')"
)
# Follow the two ADR 0043 links together. An expired source keeps its
# historical entry in the replacement's list, but no longer points back.
RETRY_LINEAGE = """
    WITH RECURSIVE lineage(id, data) AS (
        SELECT id, data FROM record WHERE id IN (SELECT value FROM json_each(?))
        UNION ALL
        SELECT prior.id, prior.data
        FROM lineage JOIN json_each(lineage.data,'$.retry_of_trace_ids') AS item
        JOIN record AS prior ON prior.id=item.value
            AND json_extract(prior.data,'$.retry_handled_by')=lineage.id
    )
"""
SCHEMA_SQL = (
    *(
        f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY, data TEXT NOT NULL)'
        for table in sorted(TABLES)
    ),
    "CREATE TABLE audit (id INTEGER PRIMARY KEY, data TEXT NOT NULL)",
    "CREATE UNIQUE INDEX task_id ON \"record\"(json_extract(data,'$.task_id'))",
    "CREATE UNIQUE INDEX source_event ON \"record\"(json_extract(data,'$.source_event_id'))",
    "CREATE UNIQUE INDEX invocation_key ON invocation(json_extract(data,'$.idem_key'))",
    MEDIA_INDEX,
)
HEALTH_SQL = (
    "CREATE INDEX IF NOT EXISTS active_conversation ON record("
    "json_extract(data,'$.conversation_id')) WHERE " + ACTIVE_RECORD,
    "CREATE INDEX IF NOT EXISTS proactive_calls_by_day ON invocation("
    "json_extract(data,'$.proactive_day'),json_extract(data,'$.tool')) "
    "WHERE json_extract(data,'$.proactive_day') IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS plugin_usage_by_day ON audit("
    "json_extract(data,'$.day'), json_extract(data,'$.plugin')) "
    "WHERE json_extract(data,'$.kind')='model.usage' AND json_extract(data,'$.purpose')='plugin'",
    "CREATE INDEX IF NOT EXISTS health_tasks ON record("
    "json_extract(data,'$.kind'),json_extract(data,'$.exec_status'))",
    "CREATE INDEX IF NOT EXISTS health_sending ON intent(json_extract(data,'$.status'))",
    "CREATE INDEX IF NOT EXISTS group_sent ON intent("
    "json_extract(data,'$.conversation_id'),json_extract(data,'$.error_written_at')) "
    "WHERE json_extract(data,'$.kind')='reply' AND json_extract(data,'$.status')='sent'",
    "CREATE INDEX IF NOT EXISTS intent_trace ON intent(json_extract(data,'$.trace_id'))",
    "CREATE INDEX IF NOT EXISTS missed_reply ON record(json_extract(data,'$.channel_id'),"
    "json_extract(data,'$.conversation_id'),json_extract(data,'$.created_at')) "
    "WHERE json_extract(data,'$.delivery_status')='failed' AND json_type(data,'$.retry_handled_by') IS NULL",
    "CREATE INDEX IF NOT EXISTS outage_pending ON record(json_extract(data,'$.conversation_id')) "
    "WHERE json_extract(data,'$.error.code')='model_unreachable' "
    "AND json_type(data,'$.retry_handled_by') IS NULL",
    "CREATE INDEX IF NOT EXISTS invocation_trace ON invocation(json_extract(data,'$.trace_id'))",
    "CREATE INDEX IF NOT EXISTS merged_inbound ON inbound(json_extract(data,'$.merged_into')) "
    "WHERE json_extract(data,'$.merged_into') IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS child_trace ON record(json_extract(data,'$.parent_trace_id'))",
    "CREATE INDEX IF NOT EXISTS belt_trips ON audit(json_extract(data,'$.conversation_id'),id) "
    "WHERE json_extract(data,'$.kind')='safety_belt.tripped'",
    "CREATE INDEX IF NOT EXISTS attention_day ON audit("
    "json_extract(data,'$.day'),json_extract(data,'$.conversation_id')) "
    "WHERE json_extract(data,'$.purpose')='attention'",
    "CREATE INDEX IF NOT EXISTS sent_message_id ON attempt("
    "json_extract(data,'$.receipt.platform_message_id')) "
    "WHERE json_extract(data,'$.receipt.status')='sent'",
)


class ImageSealCancellation(Enum):
    CANCELLED = "cancelled"
    DEADLINE = "deadline"


class _RejectImageSeal(Exception):
    """Abort this transaction only. The command still owns cancellation."""


class ImageTaskWindow:
    """Publish the grant synchronously, even when its ledger write is queued."""

    def __init__(self, clock, token, seconds):
        self.clock, self.token = clock, token
        self.seconds = seconds
        self._lock = Lock()
        self._deadline = None

    def grant(self):
        with self._lock:
            if self._deadline is not None:
                raise RuntimeError("duplicate image task grant")
            at = self.clock.now()
            self._deadline = at + timedelta(seconds=self.seconds)
            return at

    def expired(self, persisted=None):
        with self._lock:
            if persisted is not None and persisted != self._deadline:
                raise LedgerError("image_deadline_mismatch", "inconsistent task deadline")
            return self._deadline is not None and self.clock.now() >= self._deadline


class _ImageBatch:
    """One reversible business registration, independent of earlier deliveries."""

    def __init__(self, window):
        self.window = window
        self.original = None
        self.ids = ()
        self.ack_id = None

    def watch(self, record, intents):
        self.original = record.copy()
        self.ids = tuple(i.intent_id for i in intents)

    def prepare(self):
        if self.original is None:
            return None
        deadline = self.original.get("deadline")
        persisted = datetime.fromisoformat(deadline) if deadline else None

        def decide():
            # Under the storage owner's commit lock. Never do SQL or wait for the loop here.
            if self.original["cancelled"] or self.window.token.cancelled:
                raise _RejectImageSeal(ImageSealCancellation.CANCELLED)
            if self.window.expired(persisted):
                raise _RejectImageSeal(ImageSealCancellation.DEADLINE)

        return decide

    @contextmanager
    def after_rollback(self, ledger):
        if ledger.db.in_transaction:
            raise LedgerError("seal_rollback_unknown", "seal still in transaction") from None
        with ledger.transaction():
            restored = ledger.get("record", self.original["trace_id"])
            if restored != self.original or any(
                ledger.get("intent", k) is not None for k in self.ids
            ):
                raise LedgerError("seal_rollback_unknown", "seal rollback not confirmed") from None
            if (
                self.ack_id is not None
                and ledger.db.execute("SELECT 1 FROM audit WHERE id=?", (self.ack_id,)).fetchone()
            ):
                raise LedgerError("seal_rollback_unknown", "ack rollback not confirmed") from None
            yield restored


class AttemptRejected(Exception):
    """A business veto raised from the last reversible commit check."""


class LedgerError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def dump(value):
    return value.model_dump(mode="json")


def material_image_first_frames(row):
    """First-frame flags in the same order as the verified material images."""
    return tuple(row.get("material_first_frames", ()))


class WebImageReads:
    """One reply's live source records. No database objects cross the owner boundary."""

    def __init__(self):
        self.lock = Lock()
        self.traces = set()
        self.revoked = frozenset()

    def observe(self, record):
        # Only the storage owner adds traces or publishes a cancellation.
        trace = record["trace_id"]
        self.traces.add(trace)
        with self.lock:
            if record["cancelled"]:
                self.revoked |= {trace}
            else:
                # A fresh read also resolves any previously uncertain commit.
                self.revoked -= {trace}

    def revoke(self, cancelled):
        if self.traces.isdisjoint(cancelled):
            return
        with self.lock:
            self.revoked |= self.traces.intersection(cancelled)


def clear_web_part(intent, index):
    images = [p for p in intent["parts"] if p["type"] == "image"]
    if len(images) != len(intent["web_image_sources"]):
        raise ValueError("web_source_mismatch")
    images[index].update(asset=None, raw_ref=None)
    intent["web_image_sources"][index] = None


class Ledger:
    """运行期间由上层持有 ledger/.lock；只读实例不修正或创建任何文件。"""

    def __init__(self, path, companion_id, clock, *, readonly=False, coordination=None):
        self._visible_receipts = {}
        self._receipt_revision = 0
        self._web_readers = WeakSet()
        self._web_observer = None
        self._cancellations = set()
        # In-memory only. A fresh process cannot reuse the old model sessions.
        self.on_visibility_change = None
        self.path, self.companion_id, self.clock = path, companion_id, clock
        self.readonly = readonly
        self.coordination = coordination
        if readonly and (path.parent / ".migration.json").exists():
            raise LedgerError("ledger_unavailable", "迁移中或待迁移")
        if readonly and not path.is_file():
            raise LedgerError("ledger_missing", "ledger does not exist")
        if not readonly:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc"), uri=True
        )
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise LedgerError("schema_too_new", "ledger schema newer than code")
            if readonly and version < SCHEMA_VERSION:
                raise LedgerError("ledger_unavailable", "迁移中或待迁移")
            if not readonly and 0 < version < SCHEMA_VERSION:
                raise LedgerError("ledger_unavailable", "migration requires LedgerRuntime")
            if not readonly:
                if self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise LedgerError("ledger_unavailable", "WAL unavailable")
            if not readonly and version == 0:
                with self.db:
                    for statement in SCHEMA_SQL:
                        self.db.execute(statement)
                    self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if not readonly:
                with self.db:
                    for statement in HEALTH_SQL:
                        self.db.execute(statement)
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def now(self):
        return self.clock.now().isoformat()

    @contextmanager
    def transaction(self, *, prepare_commit=None):
        if self.readonly:
            raise LedgerError("read_only", "ledger is read-only")
        with self.coordination.commit() if self.coordination else nullcontext(), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._cancellations.clear()
            yield
            if prepare_commit is None:
                before_storage_commit()
            else:
                before_storage_commit(check=prepare_commit())
            # Order grants against the commit, not its future on the event loop.
            # No lock spans SQLite I/O. An uncertain commit blocks old evidence
            # until another owner read. A rollback before this point does nothing.
            if self._cancellations:
                for reader in self._web_readers:
                    reader.revoke(self._cancellations)

    def watch_web_reads(self, reader, record):
        self._web_readers.add(reader)
        reader.observe(record)

    def get(self, table, key):
        assert table in TABLES
        row = self.db.execute(f'SELECT data FROM "{table}" WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def rows(self, table):
        assert table in TABLES | {"audit"}
        return [
            json.loads(r[0]) for r in self.db.execute(f'SELECT data FROM "{table}" ORDER BY rowid')
        ]

    def history_watermark(self, conversation_id):
        inbound, intent = self.db.execute(
            "SELECT (SELECT coalesce(max(rowid),0) FROM inbound),"
            "(SELECT coalesce(max(rowid),0) FROM intent)"
        ).fetchone()
        # A reply already registered may first become visible after this instant.
        pending = tuple(
            row[0]
            for row in self.db.execute(
                """SELECT id FROM intent WHERE json_extract(data,'$.conversation_id')=?
               AND NOT json_extract(data,'$.status_reaction')
               AND json_extract(data,'$.status') IN ('pending','sending','retry_wait')""",
                (conversation_id,),
            )
        )
        return inbound, intent, pending

    def new_history_keys(self, conversation_id, trace, watermark):
        inbound, intent, pending = watermark
        return {
            row[0]
            for row in self.db.execute(
                """SELECT id FROM inbound WHERE rowid>? AND json_extract(data,'$.conversation_id')=?
                 AND json_extract(data,'$.state') IN ('processing','ignored','merged')
                 AND json_extract(data,'$.reason') IS NOT 'boundary_paused'
               UNION ALL
               SELECT id FROM intent WHERE (rowid>? OR id IN (SELECT value FROM json_each(?)))
                 AND json_extract(data,'$.conversation_id')=?
                 AND json_extract(data,'$.trace_id')!=?
                 AND NOT json_extract(data,'$.status_reaction')
                 AND json_extract(data,'$.status') IN ('sent','unknown')""",
                (inbound, conversation_id, intent, encode(pending), conversation_id, trace),
            )
        }

    def health_counts(self):
        chats = dict(running=0, queued=0)
        tasks = dict(running=0, queued=0)
        inflight_tasks = 0
        groups = self.db.execute(
            """SELECT json_extract(data,'$.kind') AS kind,
                      json_extract(data,'$.exec_status') AS status,
                      json_extract(data,'$.deadline') IS NULL AS no_deadline, count(*)
               FROM record WHERE """
            + ACTIVE_RECORD
            + " GROUP BY kind, status, no_deadline"
        )
        for kind, status, no_deadline, count in groups:
            if kind == "task":
                tasks["queued" if no_deadline else "running"] += count
                if status not in EXEC_TERMINAL:
                    inflight_tasks += count
            else:
                chats["queued" if status == "pending" else "running"] += count
        sending = self.db.execute(
            "SELECT count(*) FROM intent WHERE json_extract(data,'$.status')='sending'"
        ).fetchone()[0]
        return dict(inflight_tasks=inflight_tasks, sending=sending, chats=chats, tasks=tasks)

    def invalidate_visibility(self, conversation_id):
        if self.on_visibility_change:
            self.on_visibility_change(conversation_id)

    def watch_web_references(self, observer):
        self._web_observer = observer

    def put(self, table, key, value):
        assert table in TABLES
        self.db.execute(
            f'INSERT INTO "{table}" VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
            (key, encode(value)),
        )
        if self._web_observer:
            self._web_observer(table, value)
        if table == "record" and value.get("cancelled"):
            self._cancellations.add(key)
        if table == "inbound" and value.get("reason") == "boundary_paused":
            self.invalidate_visibility(value.get("conversation_id"))

    def audit(self, kind, *, trace_id=None, **data):
        if self._web_observer:
            self._web_observer("audit", dict(kind=kind, **data))
        self.db.execute(
            "INSERT INTO audit(data) VALUES (?)",
            (encode(dict(kind=kind, trace_id=trace_id, at=self.now(), **data)),),
        )

    def claim_inbound(self, event, *, historical=False, audio_indices=()):
        if event.companion_id != self.companion_id or not event.dedupable:
            raise ValueError("wrong companion or non-dedupable event")
        key = encode(
            [self.companion_id, event.channel_id, event.event_id[len(event.channel_id) + 1 :]]
        )
        with self.transaction():
            existing = self.get("dedupe", key)
            if existing:
                return existing["event_id"], False
            self.put("dedupe", key, dict(event_id=event.event_id, first_seen_at=self.now()))
            data = dump(event)
            if historical:
                data["historical"] = True
            data["content_written_at"] = self.now()
            data.update(
                state="received",
                scene=event.conversation.scene,
                conversation_id=event.conversation.conversation_id,
            )
            self.put("inbound", event.event_id, data)
            for index in audio_indices:
                self._store_media(event.event_id, index, "pending")
            if event.message and event.message.sender.role == "owner":
                self._supersede_proactive(event.conversation.conversation_id)
        return event.event_id, True

    def _supersede_proactive(self, conversation_id):
        # The inbound claim, capability start, and first send attempt are ordered
        # by the ledger writer. Once execution or transmission starts, let it finish.
        row = self.db.execute(
            "SELECT data FROM record WHERE "
            + ACTIVE_RECORD
            + " AND json_extract(data,'$.conversation_id')=? AND json_extract(data,'$.proactive')=1"
            + " AND json_extract(data,'$.kind')='chat' AND json_extract(data,'$.feed_share_of') IS NULL",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return
        record = json.loads(row[0])
        trace = record["trace_id"]
        if (
            record.get("proactive_result")
            or record.get("started_at")
            or self.db.execute(
                "SELECT 1 FROM intent WHERE json_extract(data,'$.trace_id')=? "
                "AND json_extract(data,'$.attempts')>0 LIMIT 1",
                (trace,),
            ).fetchone()
        ):
            return
        record.update(
            proactive_result="superseded",
            cancelled=True,
            exec_status="cancelled",
            finished_at=self.now(),
            error={"code": "superseded", "message": ""},
        )
        self.put("record", trace, record)
        self.audit("proactive.superseded", trace_id=trace)

    def feed_result(self, plugin_id, trace):
        record = self.get("record", trace) if isinstance(trace, str) else None
        if not record or not record.get("feed"):
            return ProactiveOutcome(status="not_found")
        return self._submission_result(plugin_id, record)

    def proactive_result(self, plugin_id, trace):
        record = self.get("record", trace) if isinstance(trace, str) else None
        if record and record.get("feed"):
            return ProactiveOutcome(status="not_found")
        return self._submission_result(plugin_id, record)

    def _submission_result(self, plugin_id, record):
        if not plugin_id or not record or record.get("proactive_plugin") != plugin_id:
            return ProactiveOutcome(status="not_found")
        if first_sent := record.get("proactive_sent_at"):
            return ProactiveOutcome(status="sent", sent_at=first_sent)
        delivery = record["delivery_status"]
        if delivery == "unknown":
            return ProactiveOutcome(status="unknown")
        if outcome := record.get("proactive_result"):
            return ProactiveOutcome(status=outcome)
        if record["exec_status"] == "interrupted":
            return ProactiveOutcome(status="interrupted")
        if record["exec_status"] not in EXEC_TERMINAL or delivery == "pending":
            return ProactiveOutcome(status="pending")
        return ProactiveOutcome(status="failed")

    def feed_stats(self):
        tz = self.clock.local_tz
        day = self.clock.now().astimezone(tz).date()
        start, end = (
            datetime.combine(day + timedelta(days=offset), time(), tz)
            .astimezone(timezone.utc)
            .isoformat()
            for offset in (0, 1)
        )
        count, last = self.db.execute(
            """SELECT count(*) FILTER (WHERE at >= ? AND at < ?), max(at)
               FROM (SELECT json_extract(data,'$.feed_at') AS at FROM intent
               WHERE json_extract(data,'$.kind')='feed'
               AND json_extract(data,'$.status') IN ('sent','unknown')
               AND json_extract(data,'$.delete_target') IS NULL)""",
            (start, end),
        ).fetchone()
        return FeedStats(sent_today=count, last_sent_at=last)

    def _store_media(
        self,
        record_id,
        part_index,
        status,
        asset=None,
        *,
        sub_index=-1,
        first_frame=False,
        transcript=None,
        duration_s=None,
    ):
        key = encode([record_id, part_index, sub_index])
        self.put(
            "inbound_media",
            key,
            dict(
                record_id=record_id,
                part_index=part_index,
                sub_index=sub_index,
                asset_id=asset.asset_id if asset else None,
                asset=dump(asset) if asset else None,
                status=status,
                fetched_at=self.now() if status != "pending" else None,
                first_frame=first_frame,
                transcript=transcript[:1000] if transcript is not None else None,
                duration_s=duration_s,
            ),
        )

    def update_media(
        self,
        record_id,
        part_index,
        status,
        asset=None,
        *,
        sub_index=-1,
        first_frame=False,
        transcript=None,
        duration_s=None,
        audio_metrics=None,
    ):
        with self.transaction():
            event = self.get("inbound", record_id)
            if not event or not (event.get("message") or {}).get("parts"):
                return False
            self._store_media(
                record_id,
                part_index,
                status,
                asset,
                sub_index=sub_index,
                first_frame=first_frame,
                transcript=transcript,
                duration_s=duration_s,
            )
            if audio_metrics is not None:
                self.audit(
                    "audio.transcribed",
                    status=status,
                    duration_s=duration_s,
                    size_bytes=audio_metrics["size_bytes"],
                    elapsed_ms=audio_metrics["elapsed_ms"],
                )
            return True

    def record_opened_since(self, conversation_id, watermark):
        return (
            self.db.execute(
                """SELECT 1 FROM record WHERE rowid>? AND json_extract(data,'$.conversation_id')=? LIMIT 1""",
                (watermark, conversation_id),
            ).fetchone()
            is not None
        )

    def prepare_watermark(self, conversation_id):
        """Capture the start of a draft only while no chat or task is in flight."""
        busy = self.db.execute(
            """SELECT 1 FROM record WHERE json_extract(data,'$.kind') IN ('chat','task')
               AND json_extract(data,'$.exec_status') IN ('running','pending')
               AND json_extract(data,'$.conversation_id')=? LIMIT 1""",
            (conversation_id,),
        ).fetchone()
        if busy:
            return None
        return self.db.execute("SELECT coalesce(max(rowid),0) FROM record").fetchone()[0]

    def open_record(
        self,
        *,
        event_id=None,
        invocation=None,
        parent_trace_id=None,
        conversation=None,
        prepared_trace=None,
        watermark=None,
        proactive=False,
        proactive_plugin=None,
        feed=None,
        feed_share_of=None,
        retry_of_trace_ids=(),
    ):
        with self.transaction():
            event = self.get("inbound", event_id) if event_id else None
            if event_id and event is None:
                raise ValueError("unknown inbound")
            retry_event = event is not None and event["state"] != "received"
            if retry_event:
                linked = (
                    retry_of_trace_ids
                    and self.db.execute(
                        RETRY_LINEAGE
                        + """SELECT 1 FROM lineage
                             WHERE json_extract(data,'$.source_event_id')=? OR id=? LIMIT 1""",
                        (encode(retry_of_trace_ids), event_id, event.get("merged_into")),
                    ).fetchone()
                )
                if not linked:
                    raise ValueError("inbound already consumed")
            if not event and invocation is None and conversation is None and feed is None:
                raise ValueError("explicit invocation required without inbound")
            if feed is not None:
                source = dict(conversation_id=None, channel_id=feed["account"], scene=feed["scene"])
            else:
                source = (
                    event["conversation"]
                    if event
                    else dump(conversation or invocation.conversation)
                )
            if (
                proactive
                and feed_share_of is None
                and self.db.execute(
                    "SELECT 1 FROM record WHERE "
                    + ACTIVE_RECORD
                    + " AND json_extract(data,'$.kind')='chat' AND json_extract(data,'$.conversation_id') IS ? LIMIT 1",
                    (source["conversation_id"],),
                ).fetchone()
            ):
                return None
            actor = (
                event["message"]["sender"]
                if event and event.get("message")
                else (
                    dump(invocation.actor)
                    if invocation and invocation.actor and not proactive
                    else None
                )
            )
            if prepared_trace and self.record_opened_since(source["conversation_id"], watermark):
                prepared_trace = None
            trace = invocation.trace_id if invocation else prepared_trace or uuid4().hex
            record = dict(
                trace_id=trace,
                companion_id=self.companion_id,
                # The original inbound keeps its unique source record.
                source_event_id=None if retry_event else event_id,
                conversation_id=source["conversation_id"],
                channel_id=source["channel_id"],
                scene=source["scene"],
                requester=actor,
                kind="chat",
                task_id=None,
                tool=None,
                parent_trace_id=parent_trace_id,
                exec_status="pending",
                delivery_status="none",
                deadline=None,
                created_at=self.now(),
                started_at=None,
                finished_at=None,
                cancelled=False,
                notified=False,
                error=None,
            )
            if proactive:
                record["proactive"] = True
                record["proactive_plugin"] = proactive_plugin
            if feed_share_of is not None:
                record.update(origin="proactive", feed_share_of=feed_share_of)
            if feed is not None:
                record["feed"] = True
                record["origin"] = "proactive"
            if prepared_trace:
                record["model_calls"] = 1
            if self.get("record", trace):
                raise ValueError("duplicate trace")
            if retry_of_trace_ids:
                if not self._mark_retries(retry_of_trace_ids, trace):
                    return None
                record["retry_of_trace_ids"] = list(retry_of_trace_ids)
            self.put("record", trace, record)
            if event and not retry_event:
                event["state"] = "processing"
                self.put("inbound", event_id, event)
        return record

    def mark_partial_groups(self, partial_groups):
        with self.transaction():
            for group in partial_groups:
                self.audit("partial_group_context", group_id=group)

    def failed_reply_inputs(self, channel_id, conversation_id, since, restored):
        rows = self.db.execute(
            """WITH eligible AS (
                SELECT id, rowid AS seq, json_extract(data,'$.source_event_id') AS source FROM record
                WHERE json_extract(data,'$.channel_id')=?
                  AND json_extract(data,'$.conversation_id')=?
                  AND json_extract(data,'$.created_at')>=?
                  AND json_extract(data,'$.created_at')<?
                  AND json_extract(data,'$.delivery_status')='failed'
                  AND json_extract(data,'$.error.code') IS NOT 'model_unreachable'
                  AND json_extract(data,'$.kind')='chat'
                  AND json_extract(data,'$.exec_status')!='interrupted'
                  AND json_extract(data,'$.proactive') IS NOT 1
                  AND json_type(data,'$.retry_handled_by') IS NULL
                  AND json_type(data,'$.retry_of_trace_ids') IS NULL
                  AND NOT EXISTS (SELECT 1 FROM invocation
                      WHERE json_extract(invocation.data,'$.trace_id')=record.id)
                  AND EXISTS (SELECT 1 FROM intent WHERE json_extract(intent.data,'$.trace_id')=record.id
                      AND json_extract(intent.data,'$.kind')='reply')
                  AND NOT EXISTS (SELECT 1 FROM intent WHERE json_extract(intent.data,'$.trace_id')=record.id
                      AND (json_extract(intent.data,'$.status') IS NOT 'failed'
                        OR json_extract(intent.data,'$.error.code') IS NOT 'transient'))
            )
            SELECT e.id, i.data FROM eligible e JOIN inbound i
                ON i.id=e.source OR json_extract(i.data,'$.merged_into')=e.id
            ORDER BY e.seq, i.rowid
            """,
            (channel_id, conversation_id, since.isoformat(), restored.isoformat()),
        )
        for trace, data in rows:
            yield trace, json.loads(data)

    def outage_reply_inputs(
        self, now, private_hours, group_hours, *, conversation_id=None, project=None
    ):
        """Return (pending trace, inbound, original creation time, visible notice).

        Only direct inputs age with their record. A replacement with new
        messages therefore keeps those even when its inherited inputs expire.
        The optional synchronous projection removes unaddressed group inputs
        before counting or expiring them. No cursor crosses an await.
        """
        cutoffs = {
            "private": now - timedelta(hours=private_hours),
            "group": now - timedelta(hours=group_hours),
        }
        eligible = """SELECT id FROM record
            WHERE json_extract(data,'$.error.code')='model_unreachable'
              AND json_type(data,'$.retry_handled_by') IS NULL
              AND json_extract(data,'$.exec_status')='error'
              AND json_extract(data,'$.cancelled') IS NOT 1
              AND json_extract(data,'$.proactive') IS NOT 1
              AND json_extract(data,'$.feed') IS NOT 1
              AND NOT EXISTS (SELECT 1 FROM invocation
                  WHERE json_extract(invocation.data,'$.trace_id')=record.id)"""
        params = ()
        if conversation_id is not None:
            eligible += " AND json_extract(data,'$.conversation_id')=?"
            params = (conversation_id,)
        result = []
        expired = set()
        expired_messages = 0
        exhausted = set()
        skipped = set()
        with self.transaction():
            for (trace,) in self.db.execute(eligible + " ORDER BY rowid", params).fetchall():
                sources = self.db.execute(
                    RETRY_LINEAGE
                    + """SELECT l.id, json_extract(l.data,'$.created_at'), i.data,
                            EXISTS (SELECT 1 FROM lineage AS notified JOIN intent
                                ON json_extract(intent.data,'$.trace_id')=notified.id
                                WHERE json_extract(notified.data,'$.error.code')='model_unreachable'
                                  AND json_extract(intent.data,'$.kind')='reply'
                                  AND json_extract(intent.data,'$.status')='sent')
                         FROM lineage AS l JOIN inbound AS i
                            ON i.id=json_extract(l.data,'$.source_event_id')
                                OR json_extract(i.data,'$.merged_into')=l.id
                         WHERE json_extract(i.data,'$.type')='conversation.message'
                         ORDER BY i.rowid""",
                    (encode([trace]),),
                )
                has_expired = has_current = has_excluded = False
                for origin, created, raw, notice in sources:
                    inbound = json.loads(raw)
                    cutoff = cutoffs.get(inbound["conversation"]["kind"])
                    event = project(inbound) if project else inbound
                    if event is None:
                        has_excluded = True
                        continue
                    if cutoff is None:
                        continue
                    if datetime.fromisoformat(created) <= cutoff:
                        expired.add(origin)
                        expired_messages += 1
                        has_expired = True
                    else:
                        has_current = True
                        result.append((trace, event, created, bool(notice)))
                if has_current:
                    continue
                if has_expired:
                    exhausted.add(trace)
                elif has_excluded:
                    skipped.add(trace)
            for trace in expired | exhausted | skipped:
                record = self.get("record", trace)
                record["retry_handled_by"] = None
                self.put("record", trace, record)
            if expired:
                self.audit("model_outage.re_reply", result="expired", count=expired_messages)
            if skipped:
                self.audit("model_outage.re_reply", result="skipped", count=len(skipped))
        return result

    def source_inbound(self, record):
        while record:
            if source := record.get("source_event_id"):
                return self.get("inbound", source)
            originals = record.get("retry_of_trace_ids")
            record = self.get("record", originals[-1]) if originals else None
        return None

    def _mark_retries(self, traces, replacement):
        sources = [self.get("record", trace) for trace in traces]
        if replacement and any("retry_handled_by" in source for source in sources):
            return False
        for source in sources:
            if "retry_handled_by" not in source:
                source["retry_handled_by"] = replacement
                self.put("record", source["trace_id"], source)
        return True

    def skip_catch_up(self, event_ids, traces, *, outage=False):
        with self.transaction():
            if outage:
                traces = [t for t in traces if "retry_handled_by" not in self.get("record", t)]
            self._mark_retries(traces, None)
            for key in event_ids:
                self._ignore(key, "catch_up")
            self.audit("catch_up.skipped", reason="catch_up", failed_replies=len(traces))
            if outage and traces:
                self.audit(
                    "model_outage.re_reply",
                    conversation_kind="group",
                    count=len(traces),
                    result="skipped",
                )

    def ignore(self, event_id, reason=None):
        with self.transaction():
            self._ignore(event_id, reason)

    def _ignore(self, event_id, reason):
        event = self.get("inbound", event_id)
        if event["state"] != "received":
            raise ValueError("inbound already consumed")
        event.update(state="ignored", reason=reason)
        self.put("inbound", event_id, event)

    def merge(self, event_ids, trace):
        with self.transaction():
            self._merge(event_ids, trace)

    def _merge(self, event_ids, trace):
        for event_id in event_ids:
            event = self.get("inbound", event_id)
            if event["state"] != "received":
                raise ValueError("inbound already consumed")
            event.update(state="merged", merged_into=trace)
            self.put("inbound", event_id, event)

    def merge_queued(self, trace, event_ids, retries, *, discard_prewrite):
        """Serialize absorption with the queue's pending → running transition."""
        with self.transaction():
            record = self.get("record", trace)
            if record["exec_status"] != "pending" or record["cancelled"]:
                return False
            if retries:
                if not self._mark_retries(retries, trace):
                    return None
                record.setdefault("retry_of_trace_ids", []).extend(retries)
                self.put("record", trace, record)
            self._merge(event_ids, trace)
            # Keep source_event_id unique, including its recoverable processing state.
            if source := record["source_event_id"]:
                inbound = self.get("inbound", source)
                if inbound.get("merged_into") != trace:
                    inbound["merged_into"] = trace
                    self.put("inbound", source, inbound)
            if discard_prewrite:
                self.audit(
                    "prepare_discarded",
                    trace_id=trace,
                    conversation_id=record["conversation_id"],
                    reason="merged_rewrite",
                )
            return True

    def has_other_tool(self, trace, tool):
        return (
            self.db.execute(
                "SELECT 1 FROM invocation WHERE json_extract(data,'$.trace_id')=? "
                "AND json_extract(data,'$.tool')<>? LIMIT 1",
                (trace, tool),
            ).fetchone()
            is not None
        )

    def find_invocation(self, key):
        encoded = encode(key)
        return next((r for r in self.rows("invocation") if r["idem_key"] == encoded), None)

    def proactive_counts(self):
        day = self.clock.now().astimezone(self.clock.local_tz).date().isoformat()
        return dict(
            self.db.execute(
                "SELECT json_extract(data,'$.tool'), count(*) FROM invocation "
                "WHERE json_extract(data,'$.proactive_day')=? GROUP BY json_extract(data,'$.tool')",
                (day,),
            )
        )

    def claim_invocation(
        self,
        trace,
        plugin_id,
        call,
        plugin_key,
        *,
        timeout,
        schema,
        invocation_id=None,
        proactive_limit=None,
        light=False,
    ):
        with self.transaction():
            r = self.get("record", trace)
            key = [
                self.companion_id,
                plugin_id,
                call.tool,
                r["source_event_id"] or trace,
                plugin_key,
            ]
            found = self.find_invocation(key)
            if found:
                return found, False
            if r["exec_status"] in EXEC_TERMINAL or r["cancelled"]:
                raise ValueError("record closed")
            proactive_day = None
            if proactive_limit is not None:
                proactive_day = self.clock.now().astimezone(self.clock.local_tz).date().isoformat()
                used = self.db.execute(
                    "SELECT count(*) FROM invocation WHERE json_extract(data,'$.proactive_day')=? "
                    "AND json_extract(data,'$.tool')=?",
                    (proactive_day, call.tool),
                ).fetchone()[0]
                if used >= proactive_limit:
                    return None, False
            first = not light and r["kind"] == "chat"
            if first:
                ids = {x["task_id"] for x in self.rows("record")}
                task_id = uuid4().hex[:8]
                while task_id in ids:
                    task_id = uuid4().hex[:8]
                r.update(
                    kind="task",
                    task_id=task_id,
                    tool=call.tool,
                    task_timeout_seconds=timeout,
                    claimed_at=self.now(),
                )
            r["exec_status"] = "running"
            self.put("record", trace, r)
            invocation = dict(
                invocation_id=invocation_id or uuid4().hex,
                origin=capability_origin(r),
                trace_id=trace,
                plugin_id=plugin_id,
                tool=call.tool,
                idem_key=encode(key),
                call_id=call.call_id,
                args=redact(dump(call)["arguments"], schema),
                status="pending",
                result=None,
                error=None,
                asset_ids=[],
                material_first_frames=[],
                claimed_at=self.now(),
                started_at=None,
                finished_at=None,
            )
            if proactive_day is not None:
                invocation["proactive_day"] = proactive_day
            if light:
                self.audit(
                    "tool.light",
                    trace_id=trace,
                    tool=call.tool,
                    invocation_id=invocation["invocation_id"],
                )
            if r.get("proactive"):
                self.audit(
                    "proactive.tool", trace_id=trace, tool=call.tool, origin=capability_origin(r)
                )
            self.put("invocation", invocation["invocation_id"], invocation)
        return invocation, first

    def acquire_task_slot(self, trace, at, wait_seconds):
        with self.transaction():
            record = self.get("record", trace)
            if record["cancelled"] or record["exec_status"] in EXEC_TERMINAL:
                return False
            record["slot_acquired_at"] = at.isoformat()
            record["deadline"] = (
                at + timedelta(seconds=record["task_timeout_seconds"])
            ).isoformat()
            self.put("record", trace, record)
            self.audit("task.slot_acquired", trace_id=trace, wait_seconds=wait_seconds)
            return True

    def start_invocation(self, invocation_id):
        with self.transaction():
            inv = self.get("invocation", invocation_id)
            if inv["status"] != "pending":
                return False
            r = self.get("record", inv["trace_id"])
            if r.get("proactive_result") == "superseded":
                inv.update(status="cancelled", finished_at=self.now())
                self.put("invocation", invocation_id, inv)
                return False
            inv.update(status="running", started_at=self.now())
            self.put("invocation", invocation_id, inv)
            r["started_at"] = r["started_at"] or self.now()
            self.put("record", r["trace_id"], r)
        return True

    def finish_invocation(
        self, invocation_id, result, *, web_images_shareable=False, redact_late=False
    ):
        with self.transaction():
            inv = self.get("invocation", invocation_id)
            first_frames = ()
            if isinstance(result, HostedToolResult):
                first_frames = result.first_frames
                self.audit(
                    "tool.material_images",
                    trace_id=inv["trace_id"],
                    accepted=len(first_frames),
                    rejected=result.rejected_images,
                    source_bytes=result.source_image_bytes,
                    first_frames=sum(first_frames),
                )
            if inv["status"] in EXEC_TERMINAL:
                if (
                    redact_late
                    or isinstance(result, HostedToolResult)
                    or (result.material and result.material.images)
                ):
                    # Only delivery products still need references after a late page read.
                    content = result.model_dump(mode="json", include={"status", "assets"})
                else:
                    content = dump(result)
                self.audit("late_result", trace_id=inv["trace_id"], content=content)
                return False
            if (
                isinstance(result, HostedToolResult)
                and result.web_images_acquired_at
                and result.material
                and result.material.images
            ):
                inv["web_images_acquired_at"] = result.web_images_acquired_at.isoformat()
            if (
                web_images_shareable
                and isinstance(result, HostedToolResult)
                and result.status == "ok"
                and result.material
                and result.material.url
                and not result.material.sources
                and result.material.images
                and not self.get("record", inv["trace_id"])["cancelled"]
            ):
                inv["web_images_shareable"] = True
            inv.update(
                status=result.status,
                result=dump(result),
                error=dump(result.error) if result.error else None,
                asset_ids=[a.asset_id for a in result.assets],
                material_first_frames=list(first_frames),
                finished_at=self.now(),
            )
            self.put("invocation", invocation_id, inv)
        return True

    def _register(self, r, intents, *, reaction=None, web_sources=None):
        if (r["exec_status"] in EXEC_TERMINAL or r["cancelled"]) and reaction is None:
            raise ValueError("record closed")
        for intent in intents:
            if intent.trace_id != r["trace_id"] or intent.companion_id != self.companion_id:
                raise ValueError("intent record mismatch")
            if self.get("intent", intent.intent_id):
                raise ValueError("duplicate intent")
            if reaction is not None and intent.kind != "react":
                raise ValueError("status reaction must be react")
            data = dump(intent)
            if sources := (web_sources or {}).get(intent.intent_id):
                data["web_image_sources"] = sources
            if intent.kind == "feed":
                data["feed_image_count"] = sum(p.type == "image" for p in intent.parts)
            data.update(
                status="pending",
                status_reaction=reaction is not None,
                reaction_state=reaction,
                created_at=self.now(),
                error=None,
                attempts=0,
            )
            self.put("intent", intent.intent_id, data)

    def register_intents(self, trace, intents, *, reaction=None, task_ack=False, image_window=None):
        batch = _ImageBatch(image_window) if image_window and reaction is None else None
        try:
            with self.transaction(prepare_commit=batch.prepare if batch else None):
                r = self.get("record", trace)
                if batch:
                    if r["exec_status"] in EXEC_TERMINAL or r["cancelled"]:
                        if task_ack:
                            self.audit("task.ack", trace_id=trace, reason="not_accepted")
                        return ImageSealCancellation.CANCELLED
                    batch.watch(r, intents)
                self._register(r, intents, reaction=reaction)
                self._aggregate(trace)
                if task_ack:
                    self.audit(
                        "task.ack",
                        trace_id=trace,
                        reason="sent",
                        intent_ids=[i.intent_id for i in intents],
                    )
                    if batch:
                        batch.ack_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        except _RejectImageSeal as rejection:
            with batch.after_rollback(self):
                if task_ack:
                    self.audit("task.ack", trace_id=trace, reason="not_accepted")
            return rejection.args[0]

    def _valid_web_sources(self, record, intents, associations):
        for intent in intents:
            if intent.intent_id not in associations:
                continue
            sources = associations[intent.intent_id]
            if not sources or len(sources) != len(intent.parts):
                return False
            for source, part in zip(sources, intent.parts, strict=True):
                if part.type != "image" or not self.web_image_matches(source, part.asset, record):
                    return False
        return True

    def web_image_matches(self, source, asset, target, *, sharing=True):
        row = self.get("invocation", source["invocation_id"])
        if not row or (sharing and not row.get("web_images_shareable")) or row["status"] != "ok":
            return False
        record = self.get("record", row["trace_id"])
        material = (row.get("result") or {}).get("material") or {}
        photos = material.get("images") or []
        index = source["source_offset"]
        return bool(
            record
            and not record["cancelled"]
            and material.get("url")
            and all(record[k] == target[k] for k in ("channel_id", "conversation_id"))
            and type(index) is int
            and 0 <= index < len(photos)
            and photos[index] == dump(asset)
        )

    def _end_execution(self, record, status, error):
        if status == "cancelled":
            record["cancelled"] = True
        record.update(exec_status=status, finished_at=self.now(), error=error)
        trace = record["trace_id"]
        self.put("record", trace, record)
        self._aggregate(trace)

    def seal(
        self,
        trace,
        status,
        intents=(),
        error=None,
        *,
        web_sources=None,
        web_guarded=(),
        image_window=None,
    ):
        if status not in EXEC_TERMINAL:
            raise ValueError("execution must end in terminal state")
        batch = _ImageBatch(image_window) if image_window and (status == "ok" or intents) else None
        try:
            with self.transaction(prepare_commit=batch.prepare if batch else None):
                r = self.get("record", trace)
                if r["exec_status"] in EXEC_TERMINAL:
                    self.audit("late_execution", trace_id=trace, status=status)
                    return False
                if batch:
                    batch.watch(r, intents)
                if status != "cancelled" and not r["cancelled"]:
                    if web_sources:
                        # Retention may have run between the agent's read and this transaction.
                        # Never register a claim without its pictures. Keep other products.
                        if not self._valid_web_sources(r, intents, web_sources):
                            if not web_guarded:
                                raise ValueError("invalid web image source")
                            intents = [
                                i
                                for i in intents
                                if i.intent_id not in web_guarded and i.intent_id not in web_sources
                            ]
                    self._register(r, intents, web_sources=web_sources)
                self._end_execution(r, status, error)
            return True
        except _RejectImageSeal as rejection:
            reason = rejection.args[0]
            with batch.after_rollback(self) as restored:
                # Time alone vetoes the fallback, not the already known failure.
                if (
                    status == "error"
                    and reason == ImageSealCancellation.DEADLINE
                    and not image_window.token.cancelled
                ):
                    self._end_execution(restored, status, error)
                    return True
                self._end_execution(restored, "cancelled", {"code": "cancelled", "message": ""})
            return reason

    def intents(self, trace):
        return [r for r in self.rows("intent") if r["trace_id"] == trace]

    def _aggregate(self, trace):
        values = [r["status"] for r in self.intents(trace) if not r["status_reaction"]]
        status = (
            "none"
            if not values
            else "pending"
            if any(v not in INTENT_TERMINAL for v in values)
            else "sent"
            if all(v == "sent" for v in values)
            else "unknown"
            if "unknown" in values
            else "partial"
            if "sent" in values
            else "failed"
        )
        r = self.get("record", trace)
        r["delivery_status"] = status
        self.put("record", trace, r)

    @contextmanager
    def _attempt_transaction(self, intent_id, prepare_commit):
        try:
            with self.transaction(prepare_commit=prepare_commit):
                yield
        except AttemptRejected:
            # sqlite3.Connection.__exit__ has rolled back. A failed rollback
            # propagates its own exception. Never turn uncertainty into "unsent".
            row = self.get("intent", intent_id)
            if (
                self.db.in_transaction
                or row["status"] != "pending"
                or row["attempts"]
                or self.get("attempt", encode([intent_id, 1])) is not None
            ):
                raise LedgerError(
                    "attempt_rollback_unknown", "attempt rollback not confirmed"
                ) from None
            raise

    def begin_attempt(self, intent_id, *, prepare_commit=None):
        with self._attempt_transaction(intent_id, prepare_commit):
            intent = self.get("intent", intent_id)
            if intent["status"] not in {"pending", "retry_wait"}:
                raise ValueError("intent cannot be attempted")
            n = intent["attempts"] + 1
            intent.update(status="sending", attempts=n)
            self.put("intent", intent_id, intent)
            self.put(
                "attempt",
                encode([intent_id, n]),
                dict(
                    intent_id=intent_id, n=n, status="sending", started_at=self.now(), receipt=None
                ),
            )
            self._aggregate(intent["trace_id"])
        return n

    def visible_receipts_since(self, conversation_id, revision, limit):
        """同一时钟刻度内首次进入历史的收据。只在当前进程记住已订阅会话的新变化。"""
        recent = self._visible_receipts.get(conversation_id)
        if recent is None or recent.maxlen != limit:
            recent = self._visible_receipts[conversation_id] = deque(recent or (), maxlen=limit)
        while recent and recent[0][0] <= revision:
            recent.popleft()
        return self._receipt_revision, {key for _, key in recent}

    def record_receipt(self, intent_id, n, receipt, *, retry=False, on_confirmed=None):
        became_visible = False
        with self.transaction():
            key = encode([intent_id, n])
            attempt = self.get("attempt", key)
            intent = self.get("intent", intent_id)
            if attempt is None:
                raise ValueError("unknown attempt")
            value = dump(receipt)
            late = attempt["status"] == "unknown"
            if receipt.intent_id != intent_id:
                self.audit("mismatched_receipt", trace_id=intent["trace_id"], intent_id=intent_id)
                if attempt["status"] != "sending":
                    return False
                value = None
                status = "unknown"
            else:
                status = receipt.status
            if attempt["receipt"] is not None and not (late and status in {"sent", "failed"}):
                if attempt["receipt"] != value:
                    self.audit("conflicting_receipt", trace_id=intent["trace_id"], content=value)
                return False
            if attempt["status"] in {"sent", "failed"}:
                return False
            attempt.update(status=status, receipt=value, receipt_written_at=self.now())
            self.put("attempt", key, attempt)
            if n == intent["attempts"]:
                became_visible = (
                    not intent["status_reaction"]
                    and status in {"sent", "unknown"}
                    and intent["status"] not in {"sent", "unknown"}
                )
                intent["status"] = (
                    "retry_wait"
                    if retry and not late and not intent["status_reaction"] and status == "failed"
                    else status
                )
                intent["error"] = (
                    value.get("error") if value else {"code": "mismatched_receipt", "message": ""}
                )
                intent["error_written_at"] = self.now()
                if intent["kind"] == "feed":
                    if status in {"sent", "unknown"}:
                        intent["feed_at"] = (
                            receipt.at.isoformat() if value else attempt["started_at"]
                        )
                    if status == "sent" and not intent.get("delete_target"):
                        intent["post_id"] = value["platform_message_id"]
                    if status == "sent" and intent.get("delete_target"):
                        original = self.get("intent", intent["delete_target"])
                        original["deleted_at"] = intent["feed_at"]
                        self.put("intent", original["intent_id"], original)
                    self.audit(
                        "feed.deleted"
                        if status == "sent" and intent.get("delete_target")
                        else "feed." + status,
                        trace_id=intent["trace_id"],
                        count=intent["feed_image_count"],
                    )
                self.put("intent", intent_id, intent)
                if status == "sent" and not intent["status_reaction"]:
                    record = self.get("record", intent["trace_id"])
                    if record.get("proactive") and not record.get("proactive_sent_at"):
                        record["proactive_sent_at"] = value["at"]
                        self.put("record", record["trace_id"], record)
                self._aggregate(intent["trace_id"])
                if status == "sent" and on_confirmed:
                    on_confirmed(intent)
            if late:
                self.audit("late_receipt", trace_id=intent["trace_id"], content=value)
        # SQLite 提交成功后才公布；账本所有者串行执行收据写入与上下文快照。
        recent = self._visible_receipts.get(intent["conversation_id"])
        if became_visible and recent is not None:
            self._receipt_revision += 1
            recent.append((self._receipt_revision, intent_id))
        return not late

    def fail_intent(self, intent_id, code):
        with self.transaction():
            intent = self.get("intent", intent_id)
            if intent["status"] not in {"pending", "retry_wait"}:
                return
            intent.update(status="failed", error={"code": code, "message": ""})
            self.put("intent", intent_id, intent)
            if intent["kind"] == "feed":
                self.audit("feed.failed", trace_id=intent["trace_id"], reason=code)
            self._aggregate(intent["trace_id"])

    def restart(self):
        interrupted = []
        with self.transaction():
            self.db.execute(
                """UPDATE inbound_media SET data=json_set(data,'$.status','failed','$.fetched_at',?)
                   WHERE json_extract(data,'$.status')='pending'""",
                (self.now(),),
            )
            for r in self.rows("record"):
                r["notified"] = True
                self.put("record", r["trace_id"], r)
                if r["exec_status"] not in EXEC_TERMINAL:
                    r.update(
                        exec_status="interrupted",
                        finished_at=self.now(),
                        error={"code": "interrupted", "message": ""},
                    )
                    self.put("record", r["trace_id"], r)
                    self.audit("restart_interrupted", trace_id=r["trace_id"])
                    if r["kind"] == "task":
                        interrupted.append(r["trace_id"])
            for inv in self.rows("invocation"):
                if inv["status"] not in EXEC_TERMINAL:
                    inv.update(status="interrupted", finished_at=self.now())
                    self.put("invocation", inv["invocation_id"], inv)
            for a in self.rows("attempt"):
                if a["status"] == "sending":
                    a["status"] = "unknown"
                    self.put("attempt", encode([a["intent_id"], a["n"]]), a)
            for i in self.rows("intent"):
                if i["status"] not in INTENT_TERMINAL:
                    if i["kind"] == "feed" and i["status"] == "sending":
                        a = self.get("attempt", encode([i["intent_id"], i["attempts"]]))
                        i["feed_at"] = a["started_at"]
                    i.update(
                        status="unknown" if i["status"] == "sending" else "failed",
                        error={
                            "code": "receipt_unknown_on_restart"
                            if i["status"] == "sending"
                            else "not_sent_before_restart",
                            "message": "",
                        },
                    )
                    self.put("intent", i["intent_id"], i)
                    self.audit(
                        "restart_delivery",
                        trace_id=i["trace_id"],
                        intent_id=i["intent_id"],
                        status=i["status"],
                    )
                    self._aggregate(i["trace_id"])
            for e in self.rows("inbound"):
                if e["state"] == "received":
                    e["state"] = "dropped_on_restart"
                    self.put("inbound", e["event_id"], e)
                    self.audit("restart_inbound_dropped", event_id=e["event_id"])
        return interrupted

    def project(self, *, scene, conversation_id, private_scenes=("owner_private",)):
        return [
            r
            for r in self.rows("record")
            if visible(
                r, scene=scene, conversation_id=conversation_id, private_scenes=private_scenes
            )
        ]

    def expire_content(self, days):
        if days is None:
            return
        from datetime import datetime

        cutoff = self.clock.now() - timedelta(days=days)

        def expired(value):
            return value and datetime.fromisoformat(value) <= cutoff

        changed = 0
        with self.transaction():
            for event in self.rows("inbound"):
                if (
                    expired(event.get("content_written_at"))
                    and event.get("message")
                    and event["message"]["parts"] is not None
                ):
                    event["message"]["parts"] = None
                    self.invalidate_visibility(event.get("conversation_id"))
                    self.put("inbound", event["event_id"], event)
                    self.db.execute(
                        "DELETE FROM inbound_media WHERE json_extract(data,'$.record_id')=?",
                        (event["event_id"],),
                    )
                    changed += 1
            for intent in self.rows("intent"):
                dirty = False
                if expired(intent["created_at"]) and intent["parts"] is not None:
                    intent["parts"] = None
                    intent.pop("web_image_sources", None)
                    self.invalidate_visibility(intent.get("conversation_id"))
                    dirty = True
                if (
                    expired(intent.get("error_written_at"))
                    and intent["error"]
                    and intent["error"].get("message") is not None
                ):
                    intent["error"]["message"] = None
                    dirty = True
                for n, source in enumerate(intent.get("web_image_sources", ())):
                    if source:
                        invocation = self.get("invocation", source["invocation_id"])
                        if (
                            not invocation
                            or not invocation["result"]
                            or expired(invocation["finished_at"])
                        ):
                            if intent["status"] in INTENT_TERMINAL:
                                clear_web_part(intent, n)
                                dirty = True
                if dirty:
                    self.put("intent", intent["intent_id"], intent)
                    changed += 1
            for inv in self.rows("invocation"):
                dirty = False
                if expired(inv["claimed_at"]) and inv.get("plan") is not None:
                    inv["plan"], dirty = None, True
                if expired(inv["claimed_at"]) and inv["args"] is not None:
                    inv["args"], dirty = None, True
                if expired(inv["finished_at"]) and inv["result"] is not None:
                    inv["result"], dirty = None, True
                    inv["material_first_frames"] = []
                    inv.pop("web_images_shareable", None)
                    if inv["error"]:
                        inv["error"]["message"] = None
                if dirty:
                    self.put("invocation", inv["invocation_id"], inv)
                    changed += 1
            for attempt in self.rows("attempt"):
                receipt = attempt["receipt"]
                if (
                    expired(attempt.get("receipt_written_at"))
                    and receipt
                    and receipt.get("error")
                    and receipt["error"].get("message") is not None
                ):
                    receipt["error"]["message"] = None
                    self.put("attempt", encode([attempt["intent_id"], attempt["n"]]), attempt)
                    changed += 1
            for key, raw in self.db.execute("SELECT id,data FROM audit").fetchall():
                audit = json.loads(raw)
                if not expired(audit["at"]) or audit.get("content") is None:
                    continue
                if audit["kind"] in {"late_result", "model.late_result"}:
                    audit["content"] = None
                elif (
                    audit["kind"] in {"late_receipt", "conflicting_receipt"}
                    and audit["content"].get("error")
                    and audit["content"]["error"].get("message") is not None
                ):
                    audit["content"]["error"]["message"] = None
                else:
                    continue
                self.db.execute("UPDATE audit SET data=? WHERE id=?", (encode(audit), key))
                changed += 1
            if changed:
                self.audit("content_expired", count=changed)
