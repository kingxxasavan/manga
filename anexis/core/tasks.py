"""Work the agent does, written down as it happens so it survives anything.

A turn that uses tools becomes a task: one row with the objective and status,
one row per step (each tool call: arguments, outcome, output preview, time),
and a checkpoint of the conversation after every finished step. A plain answer
with no tools writes nothing here.

Why: the brain restarts on every code save, voice barge-in and STOP cancel
turns, a provider can fail mid-task. Before this, finished steps were simply
lost. Now a task that was cut off is marked `interrupted` on the next start
and `Agent.resume()` carries on from its last checkpoint, telling the model
which steps are done so they are not done twice.

Statuses: running, awaiting_approval, succeeded, failed, cancelled, interrupted.
"""

from __future__ import annotations

import json
import time
import uuid

RUNNING, AWAITING, SUCCEEDED, FAILED, CANCELLED, INTERRUPTED = (
    "running", "awaiting_approval", "succeeded", "failed", "cancelled", "interrupted")
OPEN = (RUNNING, AWAITING)
RESUMABLE = (INTERRUPTED, FAILED, CANCELLED)
CHECKPOINT_LIMIT = 400_000  # characters; older tool output is trimmed past this


def _trim(messages: list[dict]) -> list[dict]:
    """Keeps a checkpoint bounded: long tool outputs from early steps are cut first."""
    out = [dict(m) for m in messages]
    size = sum(len(str(m.get("content") or "")) for m in out)
    for m in out:
        if size <= CHECKPOINT_LIMIT:
            break
        if m.get("role") == "tool" and len(m.get("content") or "") > 600:
            size -= len(m["content"]) - 400
            m["content"] = m["content"][:400] + "\n... (cut from the saved copy)"
    return out


class TaskStore:
    def __init__(self, memory, publish=None, clock=time.time):
        self.memory = memory
        self.db = memory.db
        self.publish = publish or (lambda event: None)
        self.clock = clock

    # ---- tasks -------------------------------------------------------------

    def create(self, objective: str, session_id: str | None = None, kind: str = "turn", meta: dict | None = None) -> str:
        task_id = uuid.uuid4().hex[:12]
        now = self.clock()
        self.db.execute(
            "INSERT INTO tasks (id, session_id, objective, kind, status, created_at, updated_at, meta) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, session_id, objective[:2000], kind, RUNNING, now, now, json.dumps(meta or {})),
        )
        self.db.commit()
        self.publish({"type": "task", "id": task_id, "status": RUNNING, "objective": objective[:200], "session_id": session_id})
        return task_id

    def set_status(self, task_id: str, status: str, *, result: str | None = None, error: str | None = None) -> None:
        now = self.clock()
        finished = now if status not in OPEN else None
        self.db.execute(
            "UPDATE tasks SET status=?, updated_at=?, finished_at=?, result=COALESCE(?, result), error=COALESCE(?, error) WHERE id=?",
            (status, now, finished, None if result is None else result[:20000], None if error is None else error[:2000], task_id),
        )
        self.db.commit()
        self.publish({"type": "task", "id": task_id, "status": status, **({"error": error[:300]} if error else {})})

    def checkpoint(self, task_id: str, messages: list[dict]) -> None:
        self.db.execute("UPDATE tasks SET checkpoint=?, updated_at=? WHERE id=?",
                        (json.dumps(_trim(messages)), self.clock(), task_id))
        self.db.commit()

    def load_checkpoint(self, task_id: str) -> list[dict] | None:
        row = self.db.execute("SELECT checkpoint FROM tasks WHERE id=?", (task_id,)).fetchone()
        return json.loads(row["checkpoint"]) if row and row["checkpoint"] else None

    # ---- steps -------------------------------------------------------------

    def step_start(self, task_id: str, kind: str, name: str, args: dict) -> int:
        n = self.db.execute("SELECT COUNT(*) FROM task_steps WHERE task_id=?", (task_id,)).fetchone()[0] + 1
        cur = self.db.execute(
            "INSERT INTO task_steps (task_id, n, kind, name, args, status, started_at) VALUES (?,?,?,?,?,?,?)",
            (task_id, n, kind, name, json.dumps(args)[:8000], RUNNING, self.clock()),
        )
        self.db.commit()
        return cur.lastrowid

    def step_end(self, step_id: int, status: str, output: str = "", ms: float | None = None) -> None:
        self.db.execute("UPDATE task_steps SET status=?, output=?, finished_at=?, ms=? WHERE id=?",
                        (status, output[:2000], self.clock(), ms, step_id))
        self.db.execute("UPDATE tasks SET steps_done=steps_done+1, updated_at=? WHERE id=(SELECT task_id FROM task_steps WHERE id=?)",
                        (self.clock(), step_id))
        self.db.commit()

    # ---- reading -----------------------------------------------------------

    def get(self, task_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return None
        task = {k: v for k, v in dict(row).items() if k != "checkpoint"}
        task["meta"] = json.loads(task["meta"] or "{}")
        task["resumable"] = task["status"] in RESUMABLE and bool(row["checkpoint"])
        steps = self.db.execute("SELECT * FROM task_steps WHERE task_id=? ORDER BY n", (task_id,)).fetchall()
        task["steps"] = [{**dict(s), "args": json.loads(s["args"] or "{}")} for s in steps]
        return task

    def list(self, status: str | None = None, limit: int = 50) -> list[dict]:
        sql, args = "SELECT id, session_id, objective, kind, status, created_at, updated_at, finished_at, steps_done, error FROM tasks", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY updated_at DESC LIMIT ?", (*args, limit))]

    def done_steps(self, task_id: str) -> list[dict]:
        rows = self.db.execute("SELECT n, name, args, status, output FROM task_steps WHERE task_id=? ORDER BY n", (task_id,))
        return [dict(r) for r in rows]

    # ---- after a restart ---------------------------------------------------

    def recover(self) -> list[str]:
        """Tasks that were running when the brain stopped are interrupted, not
        running. Their unfinished steps say so too. Returns their ids."""
        rows = self.db.execute("SELECT id FROM tasks WHERE status IN (?,?)", OPEN).fetchall()
        ids = [r["id"] for r in rows]
        now = self.clock()
        for task_id in ids:
            self.db.execute("UPDATE task_steps SET status=?, finished_at=? WHERE task_id=? AND status=?",
                            (INTERRUPTED, now, task_id, RUNNING))
            self.db.execute("UPDATE tasks SET status=?, updated_at=?, error=? WHERE id=?",
                            (INTERRUPTED, now, "Anexis stopped before this finished.", task_id))
        self.db.commit()
        return ids
