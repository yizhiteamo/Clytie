"""私聊首次展示顺序，只保留本次运行中最近窗口的消息键。"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class PrivateWindow:
    revision: int
    receipt_revision: int
    keys: tuple
    # 已裁剪部分只留排序边界，不保留消息、收据或历次请求。
    retired_through: tuple | None


class PrivateOrder:
    def __init__(self, ledger, rows, batch, previous, snapshot_at, *, retry):
        records = ledger.by_id["record"]
        sources = {r["source_event_id"]: r for r in records.values() if r.get("source_event_id")}
        for row in ledger.rows("inbound"):
            if record := records.get(row.get("merged_into")):
                sources[row["event_id"]] = record
        intent_order = {key: i for i, key in enumerate(ledger.by_id["intent"])}
        sent = {}
        for attempt in ledger.rows("attempt"):
            if attempt["status"] in {"sent", "unknown"}:
                receipt = attempt.get("receipt") or {}
                sent[attempt["intent_id"]] = receipt.get("at") or attempt.get("receipt_written_at")

        self.previous = previous
        self.receipt_revision = ledger.tables["receipt_revision"]
        self.new_receipts = ledger.tables["new_receipts"]
        self.position = {}
        self.retry_keys = set()
        batch_keys = {line.key for line in batch}
        for line in (*rows, *batch):
            record = sources.get(line.key, {})
            order = ledger.history_order(line.key)
            ledger_order = (0, order, 0)
            if retry and line.key in batch_keys and record.get("retry_handled_by"):
                self.retry_keys.add(line.key)
            if line.role == "assistant":
                at = sent.get(line.key)
                record = records[ledger.get("intent", line.key)["trace_id"]]
                # 无来源的主动消息也要有确定的次序，之后增加入站不能改变其裁剪边界。
                ledger_order = (
                    (0, order, intent_order[line.key])
                    if record.get("source_event_id")
                    else (1, 0, intent_order[line.key])
                )
            elif line.key in batch_keys and line.key not in self.retry_keys:
                at = snapshot_at
            elif record.get("exec_status") == "pending":
                # 排队中的另一批可能已可见。若在这里首次出现，它与本次快照同刻。
                at = snapshot_at
            else:
                at = (
                    record.get("execution_started_at")
                    or record.get("started_at")
                    or record.get("created_at")
                )
            self.position[line.key] = (
                datetime.fromisoformat((at or line.at).replace("Z", "+00:00")),
                datetime.fromisoformat(line.at),
                ledger_order,
            )
        self.ranks = {key: i for i, key in enumerate(previous.keys)} if previous else {}

    def sort_key(self, line):
        key = line.key
        if key in self.ranks:
            return 1, self.ranks[key]
        position = self.position[key]
        if key in self.new_receipts:
            return 2, position
        floor = self.previous.retired_through if self.previous else None
        return (0 if floor is not None and position <= floor else 2), position

    def remember(self, rows, batch, shown, limit, revision):
        # 已在别的批次出现的排队入站、重提的旧失败消息，只在本次暂时放到末尾。
        returning = {
            line.key for line in batch if line.key in self.ranks or line.key in self.retry_keys
        }
        if returning:
            history = [*rows, *(line for line in batch if line.key in returning)]
            canonical = sorted(history, key=self.sort_key)
            canonical.extend(line for line in batch if line.key not in returning)
        else:
            canonical = [*rows, *batch]
        kept = tuple(line.key for line in canonical if line.key in shown)[-limit:]
        retained = set(kept)
        floor = self.previous.retired_through if self.previous else None
        for line in canonical:
            if line.key not in retained:
                position = self.position[line.key]
                if floor is None or position > floor:
                    floor = position
        return PrivateWindow(revision, self.receipt_revision, kept, floor)
