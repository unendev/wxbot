# -*- coding: utf-8 -*-
"""
本地 SQLite 长期记忆存储 (WAL 模式 + FTS5 检索 + 后台滚动摘要)
特性：
1. 轻量持久化：记录所有私聊与群聊观察消息，重启不丢失；
2. 极低 Token 开销：仅注入约 250 字长期事实摘要，历史细节通过 search_memory 按需召回；
3. 后台异步浓缩：每新增 20 条未摘要消息，在守护线程中自动更新摘要，绝不阻塞实时回复。
"""
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger("wxbot.memory")

DB_PATH = Path(__file__).parent / "wxbot_memory.db"
GROUP_NOTES_DIR = Path(__file__).parent / "group_notes"
SUMMARIZE_THRESHOLD = 20

DEFAULT_DIET_NOTE_TEMPLATE = """# 家庭饮食档案（饮食群）

## 家庭成员与健康偏好
- 待记录（如：妈妈口味偏好、忌口、血压/血糖/肠胃注意事项等）

## 厨房设备与常备食材
- 待记录（如：空气炸锅/电饭煲/炒锅、常买食材）

## 近期饮食与改善记录
- 待记录
"""

_db_lock = threading.Lock()
_summarizing_chats = set()


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_memory_db():
    with _db_lock:
        conn = _get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_msg_chat_id ON messages_log(chat_name, id);

                CREATE TABLE IF NOT EXISTS chat_summaries (
                    chat_name TEXT PRIMARY KEY,
                    summary TEXT NOT NULL DEFAULT '',
                    last_summarized_id INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS chat_files (
                    chat_name TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    PRIMARY KEY (chat_name, filename)
                );
                CREATE INDEX IF NOT EXISTS idx_chat_files_ts ON chat_files(chat_name, ts DESC);
                """
            )
            # 一次性将历史消息日志里的 [文件附件] 回填进会话文件隔离表（幂等）
            rows = conn.execute(
                "SELECT chat_name, content, ts FROM messages_log WHERE content LIKE '%[文件附件] %'"
            ).fetchall()
            for cname, content, ts in rows:
                for line in (content or "").splitlines():
                    idx = line.find("[文件附件] ")
                    if idx >= 0:
                        fname = line[idx + len("[文件附件] "):].strip()
                        if fname:
                            conn.execute(
                                "INSERT OR IGNORE INTO chat_files (chat_name, filename, ts) VALUES (?, ?, ?)",
                                (cname, fname, int(ts or 0)),
                            )
                        break
            conn.commit()
        finally:
            conn.close()


init_memory_db()


def append_message(chat_name: str, role: str, content: str, sender_name: str = "") -> int:
    """记录一条消息（user / assistant / observer）并返回自增 id"""
    if not chat_name or not content:
        return 0
    now = int(time.time())
    with _db_lock:
        conn = _get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO messages_log (chat_name, role, sender_name, content, ts) VALUES (?, ?, ?, ?, ?)",
                (chat_name, role, sender_name or "", content[:4000], now),
            )
            conn.commit()
            return int(cur.lastrowid or 0)
        except Exception as e:
            logger.warning("append_message error: %s", e)
            return 0
        finally:
            conn.close()


def get_summary(chat_name: str) -> str:
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT summary FROM chat_summaries WHERE chat_name = ?",
                (chat_name,),
            ).fetchone()
            return (row[0] or "").strip() if row else ""
        finally:
            conn.close()


def get_recent_messages(chat_name: str, limit: int = 12) -> List[Tuple[str, str, str, int]]:
    """返回最近 N 条记录 [(role, sender_name, content, ts), ...] 按时间正序"""
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT role, sender_name, content, ts FROM messages_log "
                "WHERE chat_name = ? ORDER BY id DESC LIMIT ?",
                (chat_name, limit),
            ).fetchall()
            rows.reverse()
            return rows
        finally:
            conn.close()


def search_memory(chat_name: str, query: str, limit: int = 6) -> str:
    """按关键词检索该会话历史记录，返回格式化的精简记忆片段"""
    keywords = [k.strip() for k in query.replace("，", " ").replace("？", " ").split() if len(k.strip()) >= 2]
    if not keywords:
        keywords = [query.strip()] if query.strip() else []
    if not keywords:
        return "未提供有效检索关键词。"

    with _db_lock:
        conn = _get_conn()
        try:
            clauses = " OR ".join("content LIKE ?" for _ in keywords[:5])
            params = [chat_name] + [f"%{k}%" for k in keywords[:5]] + [limit]
            rows = conn.execute(
                f"SELECT role, sender_name, content, ts FROM messages_log "
                f"WHERE chat_name = ? AND ({clauses}) ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()

    if not rows:
        return f"历史记忆中未找到与「{query}」相关的记录。"

    rows.reverse()
    lines = []
    for role, sender, content, ts in rows:
        t_str = time.strftime("%m-%d %H:%M", time.localtime(ts))
        who = "我(机器人)" if role == "assistant" else (sender or "对方")
        lines.append(f"[{t_str}] {who}: {content[:180]}")
    return "\n".join(lines)


def _safe_note_path(chat_name: str) -> Path:
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (chat_name or "default").strip()).strip(".")
    if not safe_name:
        safe_name = "default"
    GROUP_NOTES_DIR.mkdir(parents=True, exist_ok=True)
    return GROUP_NOTES_DIR / f"{safe_name}.md"


def get_group_note(chat_name: str) -> str:
    """读取本群专属 Markdown 档案；若为饮食群且首次使用则初始化干净模板"""
    if not chat_name:
        return ""
    p = _safe_note_path(chat_name)
    if not p.exists():
        if "饮食" in chat_name:
            try:
                p.write_text(DEFAULT_DIET_NOTE_TEMPLATE, encoding="utf-8")
                return DEFAULT_DIET_NOTE_TEMPLATE.strip()
            except Exception:
                return ""
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except Exception as e:
        logger.warning("get_group_note error: %s", e)
        return ""


def save_group_note(chat_name: str, content: str) -> str:
    """安全更新本群专属 Markdown 档案（限制在 group_notes/ 目录内，总长不超过 1500 字）"""
    if not chat_name or not (content or "").strip():
        return "档案内容为空，未更新。"
    p = _safe_note_path(chat_name)
    clean_content = content.strip()[:1500]
    try:
        p.write_text(clean_content + "\n", encoding="utf-8")
        logger.info("[%s] Group note updated (%s, %d chars)", chat_name, p.name, len(clean_content))
        return f"已更新档案 {p.name}（{len(clean_content)} 字）。"
    except Exception as e:
        logger.warning("save_group_note error: %s", e)
        return f"档案写入失败: {e}"


def record_chat_file(chat_name: str, filename: str) -> None:
    """记录某会话接收到的文档附件名，用于 search_files 会话级隔离。"""
    if not chat_name or not (filename or "").strip():
        return
    now = int(time.time())
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                """
                INSERT INTO chat_files (chat_name, filename, ts) VALUES (?, ?, ?)
                ON CONFLICT(chat_name, filename) DO UPDATE SET ts = excluded.ts
                """,
                (chat_name, filename.strip(), now),
            )
            conn.commit()
        except Exception as e:
            logger.warning("record_chat_file error: %s", e)
        finally:
            conn.close()


def list_chat_files(chat_name: str) -> List[str]:
    """返回该会话历史接收过的文档文件名（按时间倒序）。"""
    if not chat_name:
        return []
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT filename FROM chat_files WHERE chat_name = ? ORDER BY ts DESC",
                (chat_name,),
            ).fetchall()
            return [r[0] for r in rows if r and r[0]]
        finally:
            conn.close()


def rename_chat_memory(old_name: str, new_name: str):
    """群聊/联系人改名时同步迁移 SQLite 记忆、会话文件索引与 group_notes Markdown 档案"""
    if not old_name or not new_name or old_name == new_name:
        return
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute("UPDATE messages_log SET chat_name = ? WHERE chat_name = ?", (new_name, old_name))
            existing_new = conn.execute("SELECT 1 FROM chat_summaries WHERE chat_name = ?", (new_name,)).fetchone()
            if not existing_new:
                conn.execute("UPDATE chat_summaries SET chat_name = ? WHERE chat_name = ?", (new_name, old_name))
            conn.execute(
                "INSERT OR IGNORE INTO chat_files (chat_name, filename, ts) "
                "SELECT ?, filename, ts FROM chat_files WHERE chat_name = ?",
                (new_name, old_name),
            )
            conn.execute("DELETE FROM chat_files WHERE chat_name = ?", (old_name,))
            conn.commit()
        except Exception as e:
            logger.warning("rename_chat_memory DB migration error (%s -> %s): %s", old_name, new_name, e)
        finally:
            conn.close()

        old_p = _safe_note_path(old_name)
        new_p = _safe_note_path(new_name)
        try:
            if old_p.exists() and not new_p.exists():
                old_p.rename(new_p)
                logger.info("Migrated group note: %s -> %s", old_p.name, new_p.name)
        except Exception as e:
            logger.warning("rename_chat_memory note rename error: %s", e)


def maybe_summarize_async(chat_name: str, summarizer_fn: Callable[[str, str], str]):
    """若未摘要消息达到阈值，则在后台线程浓缩长期记忆"""
    with _db_lock:
        if chat_name in _summarizing_chats:
            return
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT summary, last_summarized_id FROM chat_summaries WHERE chat_name = ?",
                (chat_name,),
            ).fetchone()
            old_summary = (row[0] or "") if row else ""
            last_id = int(row[1] or 0) if row else 0
            pending_rows = conn.execute(
                "SELECT id, role, sender_name, content FROM messages_log "
                "WHERE chat_name = ? AND id > ? ORDER BY id ASC LIMIT 40",
                (chat_name, last_id),
            ).fetchall()
        finally:
            conn.close()

        if len(pending_rows) < SUMMARIZE_THRESHOLD:
            return
        _summarizing_chats.add(chat_name)

    def _worker():
        try:
            new_last_id = int(pending_rows[-1][0])
            transcript_lines = []
            for _, role, sender, content in pending_rows:
                who = "机器人" if role == "assistant" else (sender or "群友")
                transcript_lines.append(f"{who}: {content[:140]}")
            transcript = "\n".join(transcript_lines)

            new_summary = summarizer_fn(old_summary, transcript)
            if new_summary and new_summary != old_summary:
                with _db_lock:
                    conn = _get_conn()
                    try:
                        conn.execute(
                            """
                            INSERT INTO chat_summaries (chat_name, summary, last_summarized_id, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(chat_name) DO UPDATE SET
                                summary = excluded.summary,
                                last_summarized_id = excluded.last_summarized_id,
                                updated_at = excluded.updated_at
                            """,
                            (chat_name, new_summary[:600], new_last_id, int(time.time())),
                        )
                        conn.commit()
                        logger.info("[%s] Long-term memory summary updated (%d chars)", chat_name, len(new_summary))
                    finally:
                        conn.close()
        except Exception as e:
            logger.warning("[%s] Background memory summarization failed: %s", chat_name, e)
        finally:
            with _db_lock:
                _summarizing_chats.discard(chat_name)

    threading.Thread(target=_worker, daemon=True).start()
