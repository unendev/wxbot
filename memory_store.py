# -*- coding: utf-8 -*-
"""
本地 SQLite 长期记忆存储 (WAL 模式 + 多词相关度检索/上下文定位 + 后台滚动摘要 + 会话长期档案)
特性：
1. 轻量持久化：记录所有私聊与群聊观察消息，重启不丢失；
2. 低 Token 开销：常驻注入精简长期记忆摘要与会话长期档案，历史细节通过 search_memory 按需召回与上下文定位；
3. 后台异步浓缩：每新增 20 条未摘要消息，在守护线程中自动更新摘要，绝不阻塞实时回复。
"""
import logging
import os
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
MESSAGE_CONTENT_MAX_CHARS = 6000
GROUP_NOTE_MAX_CHARS = 2400
SUMMARY_ITEM_SNIPPET_CHARS = 400
SUMMARY_MAX_CHARS = 1200
SEARCH_SNIPPET_MAX_CHARS = 600
AROUND_ITEM_MAX_CHARS = 1200
AROUND_OUTPUT_MAX_CHARS = 4800

_SEARCH_SPLIT_RE = re.compile(r"[\s,，。！？?!、/；;：:()（）\[\]【】\"'“”‘’]+")
_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff]{4,}")

DEFAULT_DIET_NOTE_TEMPLATE = """# 家庭饮食档案（饮食群）

## 家庭成员与健康偏好
- 待记录（如：妈妈口味偏好、忌口、血压/血糖/肠胃注意事项等）

## 厨房设备与常备食材
- 待记录（如：空气炸锅/电饭煲/炒锅、常买食材）

## 近期饮食与改善记录
- 待记录
"""

_db_lock = threading.Lock()
_note_lock = threading.Lock()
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
                (chat_name, role, sender_name or "", content[:MESSAGE_CONTENT_MAX_CHARS], now),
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


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_cjk_bigrams(text: str, max_grams: int = 12) -> List[str]:
    """从长度 >= 4 的连续中文片段中提取去重后的 2 字重叠片段，用于无空格中文长词兜底检索。"""
    seen = set()
    grams: List[str] = []
    for span in _CJK_SPAN_RE.findall(text or ""):
        for i in range(len(span) - 1):
            bg = span[i : i + 2]
            if bg not in seen:
                seen.add(bg)
                grams.append(bg)
                if len(grams) >= max_grams:
                    return grams
    return grams


def _extract_centered_snippet(text: str, keywords: List[str], max_len: int = SEARCH_SNIPPET_MAX_CHARS) -> str:
    """若文本超过 max_len，定位最早命中的关键词并以其为中心截取窗口片段。"""
    if not text or len(text) <= max_len:
        return text or ""
    lower_text = text.lower()
    best_pos = -1
    for kw in keywords:
        if not kw:
            continue
        pos = lower_text.find(kw.lower())
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos = pos
    if best_pos < 0:
        return text[:max_len].rstrip() + "..."
    half_before = max_len // 3
    start = max(0, best_pos - half_before)
    end = start + max_len
    if end > len(text):
        end = len(text)
        start = max(0, end - max_len)
    snippet = text[start:end]
    if start > 0:
        snippet = "..." + snippet.lstrip()
    if end < len(text):
        snippet = snippet.rstrip() + "..."
    return snippet


def _format_around_line(msg_id: int, role: str, sender: str, content: str, ts: int, is_target: bool, max_chars: int) -> str:
    t_str = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "--:--"
    who = "我(机器人)" if role == "assistant" else (sender or "对方")
    body = content or ""
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "..."
    prefix = "* " if is_target else ""
    return f"{prefix}[#{msg_id} {t_str}] {who}: {body}"


def _search_memory_around(chat_name: str, target_id: int) -> str:
    """严格在当前会话内读取指定编号记录及其前后相邻对话（前 2 条 + 目标 + 后 3 条）。"""
    with _db_lock:
        conn = _get_conn()
        try:
            target_row = conn.execute(
                "SELECT id, role, sender_name, content, ts FROM messages_log "
                "WHERE chat_name = ? AND id = ?",
                (chat_name, target_id),
            ).fetchone()
            if not target_row:
                return f"当前会话的历史记忆中未找到编号为 #{target_id} 的记录。"
            before_rows = conn.execute(
                "SELECT id, role, sender_name, content, ts FROM messages_log "
                "WHERE chat_name = ? AND id < ? ORDER BY id DESC LIMIT 2",
                (chat_name, target_id),
            ).fetchall()
            after_rows = conn.execute(
                "SELECT id, role, sender_name, content, ts FROM messages_log "
                "WHERE chat_name = ? AND id > ? ORDER BY id ASC LIMIT 3",
                (chat_name, target_id),
            ).fetchall()
        finally:
            conn.close()

    before_rows.reverse()
    rows = before_rows + [target_row] + after_rows
    lines = [
        _format_around_line(mid, role, sender, content, ts, mid == target_id, AROUND_ITEM_MAX_CHARS)
        for mid, role, sender, content, ts in rows
    ]
    result = "\n".join(lines)
    if len(result) <= AROUND_OUTPUT_MAX_CHARS:
        return result

    # 超出总预算时优先保留目标消息完整度，按比例收缩相邻记录
    target_idx = len(before_rows)
    target_line = lines[target_idx]
    neighbor_count = len(rows) - 1
    if neighbor_count > 0:
        remaining = max(0, AROUND_OUTPUT_MAX_CHARS - len(target_line) - neighbor_count)
        neighbor_cap = max(80, (remaining // neighbor_count) - 40)
        lines = [
            target_line if idx == target_idx
            else _format_around_line(mid, role, sender, content, ts, False, neighbor_cap)
            for idx, (mid, role, sender, content, ts) in enumerate(rows)
        ]
        result = "\n".join(lines)
    if len(result) > AROUND_OUTPUT_MAX_CHARS:
        result = result[:AROUND_OUTPUT_MAX_CHARS - 3].rstrip() + "..."
    return result


def search_memory(chat_name: str, query: str = "", limit: int = 8, around_id: Optional[int] = None) -> str:
    """检索当前会话历史记录：传 around_id 定位完整前后文，否则按多词相关度召回关键词居中片段。"""
    if around_id is not None:
        try:
            target_id = int(around_id)
        except (TypeError, ValueError):
            return "around_id 必须是正整数编号。"
        if target_id <= 0:
            return "around_id 必须是正整数编号。"
        return _search_memory_around(chat_name, target_id)

    raw_query = (query or "").strip()
    if not raw_query:
        return "未提供有效检索关键词或消息编号。"

    seen = set()
    tokens: List[str] = []
    for part in _SEARCH_SPLIT_RE.split(raw_query):
        tok = part.strip()
        if len(tok) >= 2:
            key = tok.lower()
            if key not in seen:
                seen.add(key)
                tokens.append(tok)
                if len(tokens) >= 8:
                    break
    if not tokens:
        tokens = [raw_query]

    try:
        clamped_limit = max(1, min(12, int(limit)))
    except (TypeError, ValueError):
        clamped_limit = 8

    score_terms: List[str] = []
    score_params: List[object] = []
    if len(tokens) > 1:
        score_terms.append("(CASE WHEN content LIKE ? ESCAPE '\\' THEN 3 ELSE 0 END)")
        score_params.append(f"%{_escape_like(raw_query)}%")
    for tok in tokens:
        score_terms.append("(CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)")
        score_params.append(f"%{_escape_like(tok)}%")
    score_expr = " + ".join(score_terms)

    where_clauses = " OR ".join("content LIKE ? ESCAPE '\\'" for _ in tokens)
    where_params = [f"%{_escape_like(tok)}%" for tok in tokens]
    params = score_params + [chat_name] + where_params + [clamped_limit]

    snippet_keywords = tokens
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                f"SELECT id, role, sender_name, content, ts, ({score_expr}) AS score "
                f"FROM messages_log "
                f"WHERE chat_name = ? AND ({where_clauses}) "
                f"ORDER BY score DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            if not rows:
                bigrams = _extract_cjk_bigrams(raw_query)
                if len(bigrams) >= 2:
                    bg_patterns = [f"%{_escape_like(bg)}%" for bg in bigrams]
                    bg_score_expr = " + ".join(
                        "(CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)"
                        for _ in bigrams
                    )
                    bg_where = " OR ".join("content LIKE ? ESCAPE '\\'" for _ in bigrams)
                    bg_params = bg_patterns + [chat_name] + bg_patterns + [clamped_limit]
                    rows = conn.execute(
                        f"SELECT id, role, sender_name, content, ts, score FROM ("
                        f"SELECT id, role, sender_name, content, ts, ({bg_score_expr}) AS score "
                        f"FROM messages_log "
                        f"WHERE chat_name = ? AND ({bg_where})"
                        f") WHERE score >= 2 "
                        f"ORDER BY score DESC, id DESC LIMIT ?",
                        bg_params,
                    ).fetchall()
                    if rows:
                        snippet_keywords = bigrams
        finally:
            conn.close()

    if not rows:
        return f"历史记忆中未找到与「{raw_query}」相关的记录。"

    rows.sort(key=lambda r: r[0])
    any_truncated = False
    lines = []
    for msg_id, role, sender, content, ts, _score in rows:
        t_str = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "--:--"
        who = "我(机器人)" if role == "assistant" else (sender or "对方")
        text = content or ""
        if len(text) > SEARCH_SNIPPET_MAX_CHARS:
            any_truncated = True
        snippet = _extract_centered_snippet(text, snippet_keywords, max_len=SEARCH_SNIPPET_MAX_CHARS)
        lines.append(f"[#{msg_id} {t_str}] {who}: {snippet}")

    if any_truncated:
        lines.append("提示：如需查看某条记录的完整原文及前后对话，可传 around_id=<编号> 再次调用 search_memory。")
    return "\n".join(lines)


def _safe_note_path(chat_name: str) -> Path:
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (chat_name or "default").strip()).strip(".")
    if not safe_name:
        safe_name = "default"
    GROUP_NOTES_DIR.mkdir(parents=True, exist_ok=True)
    return GROUP_NOTES_DIR / f"{safe_name}.md"


def get_group_note(chat_name: str) -> str:
    """读取当前会话专属 Markdown 档案；若为饮食群且首次使用则初始化干净模板"""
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


def save_group_note(chat_name: str, content: str, force: bool = False) -> str:
    """安全更新当前会话专属 Markdown 档案（限制在 group_notes/ 目录内，总长不超过 2400 字）"""
    if not chat_name or not (content or "").strip():
        return "档案内容为空，未更新。"
    p = _safe_note_path(chat_name)
    clean_content = content.strip()[:GROUP_NOTE_MAX_CHARS]
    with _note_lock:
        old_content = ""
        if p.exists():
            try:
                old_content = p.read_text(encoding="utf-8", errors="replace").strip()
            except Exception as e:
                logger.warning("save_group_note read existing error: %s", e)

        if not force and len(old_content) >= 200 and len(clean_content) < int(len(old_content) * 0.45):
            return (
                f"拒绝覆盖：原档案有 {len(old_content)} 字，新内容仅 {len(clean_content)} 字（疑似漏合并已有要点）。"
                "请保留原档案中仍有效的内容后再合并更新；若确需大幅精简或重写，请传 force=true。"
            )

        if old_content and old_content != clean_content:
            bak_p = p.with_suffix(".md.bak")
            bak_tmp = p.with_suffix(".md.bak.tmp")
            try:
                bak_tmp.write_text(old_content + "\n", encoding="utf-8")
                os.replace(bak_tmp, bak_p)
            except Exception as e:
                logger.warning("save_group_note backup error: %s", e)
                try:
                    if bak_tmp.exists():
                        bak_tmp.unlink()
                except Exception:
                    pass

        tmp_p = p.with_suffix(".md.tmp")
        try:
            tmp_p.write_text(clean_content + "\n", encoding="utf-8")
            os.replace(tmp_p, p)
            logger.info("[%s] Group note updated (%s, %d chars)", chat_name, p.name, len(clean_content))
            return f"已更新档案 {p.name}（{len(clean_content)} 字）。"
        except Exception as e:
            try:
                if tmp_p.exists():
                    tmp_p.unlink()
            except Exception:
                pass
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


def maybe_summarize_async(chat_name: str, summarizer_fn: Callable[[str, str], Optional[str]]):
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
                transcript_lines.append(f"{who}: {content[:SUMMARY_ITEM_SNIPPET_CHARS]}")
            transcript = "\n".join(transcript_lines)

            new_summary = summarizer_fn(old_summary, transcript)
            if new_summary is None:
                logger.warning(
                    "[%s] Background memory summarization returned None; watermark kept at #%d",
                    chat_name, last_id,
                )
                return
            saved_summary = (new_summary.strip() or old_summary)[:SUMMARY_MAX_CHARS]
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
                        (chat_name, saved_summary, new_last_id, int(time.time())),
                    )
                    conn.commit()
                    logger.info(
                        "[%s] Long-term memory summary synced to #%d (%d chars)",
                        chat_name, new_last_id, len(saved_summary),
                    )
                finally:
                    conn.close()
        except Exception as e:
            logger.warning("[%s] Background memory summarization failed: %s", chat_name, e)
        finally:
            with _db_lock:
                _summarizing_chats.discard(chat_name)

    threading.Thread(target=_worker, daemon=True).start()
