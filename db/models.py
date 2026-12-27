"""Database operations encapsulating CRUD for tasks and message_map."""
from db.database import Database


async def create_task(db: Database, task_type: str, source_chat_id: int,
                      target_chat_id: int, mode: str = "copy",
                      source_topic_id: int | None = None,
                      target_topic_id: int | None = None) -> int:
    cursor = await db.db.execute(
        """INSERT INTO tasks (type, source_chat_id, source_topic_id,
           target_chat_id, target_topic_id, mode)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (task_type, source_chat_id, source_topic_id,
         target_chat_id, target_topic_id, mode),
    )
    await db.db.commit()
    return cursor.lastrowid


async def update_task_status(db: Database, task_id: int, status: str):
    await db.db.execute(
        "UPDATE tasks SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (status, task_id),
    )
    await db.db.commit()


async def update_last_synced(db: Database, task_id: int, msg_id: int):
    await db.db.execute(
        "UPDATE tasks SET last_synced_msg_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (msg_id, task_id),
    )
    await db.db.commit()


async def get_task(db: Database, task_id: int) -> dict | None:
    cursor = await db.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def get_tasks_by_status(db: Database, status: str) -> list[dict]:
    cursor = await db.db.execute("SELECT * FROM tasks WHERE status=?", (status,))
    return [dict(r) for r in await cursor.fetchall()]


async def save_message_map(db: Database, task_id: int,
                           source_msg_id: int, target_msg_id: int):
    await db.db.execute(
        "INSERT INTO message_map (task_id, source_msg_id, target_msg_id) VALUES (?,?,?)",
        (task_id, source_msg_id, target_msg_id))
    await db.db.commit()


async def get_all_active_tasks(db: Database) -> list[dict]:
    cursor = await db.db.execute(
        "SELECT * FROM tasks WHERE status IN ('running', 'paused', 'failed') ORDER BY id DESC"
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_forwarded_source_ids(
    db: Database, source_chat_id: int, target_chat_id: int
) -> set[int]:
    """Return all source_msg_ids already forwarded from source_chat_id to target_chat_id."""
    cursor = await db.db.execute(
        """SELECT m.source_msg_id
           FROM message_map m
           JOIN tasks t ON m.task_id = t.id
           WHERE t.source_chat_id = ? AND t.target_chat_id = ?""",
        (source_chat_id, target_chat_id),
    )
    return {row[0] for row in await cursor.fetchall()}


async def is_message_forwarded(
    db: Database, source_chat_id: int, target_chat_id: int, source_msg_id: int
) -> bool:
    """Check whether source_msg_id was already forwarded to target_chat_id."""
    cursor = await db.db.execute(
        """SELECT 1
           FROM message_map m
           JOIN tasks t ON m.task_id = t.id
           WHERE t.source_chat_id = ? AND t.target_chat_id = ? AND m.source_msg_id = ?
           LIMIT 1""",
        (source_chat_id, target_chat_id, source_msg_id),
    )
    return (await cursor.fetchone()) is not None
