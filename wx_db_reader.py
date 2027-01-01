# -*- coding: utf-8 -*-
"""
微信 4.x 本地 SQLCipher 只读消息引擎 (Zero-UIA / Zero-Lock / WAL-Aware)
核心机制：
1. 优先从 db_keys.json 读取已提取的各分库密钥；缺失或出现新分库时，自动调用
   wechatauto.db.WeChatDB 做一次纯被动 ReadProcessMemory 扫描并缓存；
2. 每轮仅通过 os.stat 监测 message_*.db 与 -wal 的 (mtime_ns, size) 变化，
   无新消息时零磁盘拷贝、零 SQLite 开销；
3. 有变化时将 ~2MB 的 (.db, -wal, -shm) 复制到临时目录并用 sqlcipher3 原生 WAL
   恢复只读查询，绝不触碰微信正在使用的原库文件锁；
4. 原生解析文本、Zstd 压缩内容、群聊发言人、<atuserlist> 精准 @、引用回复与链接卡片。
"""
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
import sqlcipher3
import zstandard
from PIL import Image, ImageStat

logger = logging.getLogger("wxbot.db")


def _import_wechatauto_safely():
    """导入 wechatauto 时隔离其 logger.py 对全局 root logging 与 stdout 的副作用。"""
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    saved_stdout = sys.stdout
    try:
        import wechatauto.db as wadb
        import wechatauto.media as wamedia
        from wechatauto.param import WxParam

        WxParam.ENABLE_FILE_LOGGER = False
        logging.getLogger("wechatauto").setLevel(logging.WARNING)
        return wadb, wamedia
    finally:
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
        if sys.stdout is not saved_stdout:
            try:
                if hasattr(sys.stdout, "detach"):
                    sys.stdout.detach()
            except Exception:
                pass
            sys.stdout = saved_stdout

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZSTD_DCTX = zstandard.ZstdDecompressor()


@dataclass
class InboundMessage:
    chat_username: str
    chat_name: str
    is_group: bool
    local_id: int
    create_time: int
    local_type: int
    sender_wxid: str
    sender_name: str
    is_self: bool
    text: str
    is_image: bool
    at_self: bool
    raw_source: str = ""
    raw_content_xml: str = ""


def _decompress_value(val) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        raw = bytes(val)
        if raw[:4] == ZSTD_MAGIC:
            try:
                return _ZSTD_DCTX.decompress(raw).decode("utf-8", errors="replace")
            except Exception:
                pass
        return raw.decode("utf-8", errors="replace")
    return str(val)


def _strip_group_sender_prefix(content: str, is_group: bool) -> Tuple[str, str]:
    """剥离群消息头部的 `wxid_xxx:\n` 前缀，返回 (embedded_sender_wxid, body)"""
    if not is_group or not content:
        return "", content
    m = re.match(r"^([A-Za-z0-9_\-@]+):\r?\n([\s\S]*)$", content)
    if m:
        return m.group(1), m.group(2)
    return "", content


def _extract_at_user_list(source_xml: str) -> List[str]:
    if not source_xml or "atuserlist" not in source_xml:
        return []
    m = re.search(r"<atuserlist>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</atuserlist>", source_xml, re.DOTALL)
    if not m:
        return []
    return [u.strip() for u in m.group(1).split(",") if u.strip()]


_SUPPORTED_DOC_EXTS = (".docx", ".pdf", ".txt", ".md")


def match_same_doc_name(disk_name: str, logical_name: str) -> bool:
    """匹配同名文件及微信重名自动加后缀版本（如 报价.docx 匹配 报价.docx / 报价(1).docx / 报价(2).docx）。"""
    if not disk_name or not logical_name:
        return False
    if disk_name == logical_name:
        return True
    dp, lp = Path(disk_name), Path(logical_name)
    if dp.suffix.lower() != lp.suffix.lower():
        return False
    return bool(re.fullmatch(rf"{re.escape(lp.stem)}(?:\(\d+\))?", dp.stem))


def _extract_document_text(file_path: Path, max_chars: int = 6000, offset: int = 0) -> str:
    """提取常见文档（.docx / .pdf / .txt / .md）纯文本内容，支持 offset 分段与长度截断。"""
    ext = file_path.suffix.lower()
    start = max(0, int(offset or 0))
    end = start + max_chars
    if ext == ".docx":
        import zipfile
        with zipfile.ZipFile(file_path) as z:
            xml_data = z.read("word/document.xml")
        tree = ET.fromstring(xml_data)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paras = []
        for p in tree.findall(".//w:p", ns):
            txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
            if txt:
                paras.append(txt)
        return "\n".join(paras)[start:end].strip()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(file_path))
        chunks = []
        total = 0
        for pg in reader.pages:
            t = (pg.extract_text() or "").strip()
            if t:
                chunks.append(t)
                total += len(t)
                if total >= end:
                    break
        return "\n".join(chunks)[start:end].strip()
    if ext in (".txt", ".md"):
        for enc in ("utf-8", "utf-8-sig", "gb18030"):
            try:
                return file_path.read_text(encoding=enc)[start:end].strip()
            except UnicodeDecodeError:
                continue
    return ""


def _parse_appmsg_xml(xml_text: str, sub_type: int, self_wxid: str = "") -> Tuple[str, bool, bool]:
    """解析 local_type 低 32 位为 49 的 XML（引用回复、文件附件、链接卡片等） -> (text, is_image, quoted_self)"""
    xml_clean = xml_text.strip()
    xml_start = xml_clean.find("<msg")
    if xml_start > 0:
        xml_clean = xml_clean[xml_start:]
    try:
        root = ET.fromstring(xml_clean)
    except Exception:
        return "", False, False

    appmsg = root.find("appmsg")
    if appmsg is None:
        return "", False, False

    title = (appmsg.findtext("title") or "").strip()
    des = (appmsg.findtext("des") or "").strip()
    url = (appmsg.findtext("url") or "").strip()
    msg_type_str = (appmsg.findtext("type") or "").strip()
    xml_type = int(msg_type_str) if msg_type_str.isdigit() else 0
    effective_sub = sub_type or xml_type

    # 文件附件（微信 4.x 常见 xml_type=6/74，或含 appattach 且标题带文档扩展名）
    if title and (
        xml_type in (6, 74)
        or effective_sub in (6, 74)
        or (appmsg.find("appattach") is not None and Path(title).suffix.lower() in _SUPPORTED_DOC_EXTS)
    ):
        return f"[文件附件] {title}", False, False

    # 引用回复 (sub_type == 57)
    if effective_sub == 57:
        refer = appmsg.find("refermsg")
        if refer is not None:
            ref_name = (refer.findtext("displayname") or "").strip()
            ref_usr = (refer.findtext("chatusr") or "").strip()
            quoted_self = bool(self_wxid and ref_usr == self_wxid)
            ref_type = (refer.findtext("type") or "").strip()
            ref_content = (refer.findtext("content") or "").strip()
            if ref_type == "3":
                ref_summary = "[图片]"
            elif ref_type == "43":
                ref_summary = "[视频]"
            elif ref_content.startswith("<?xml") or ref_content.startswith("<msg"):
                ref_summary = "[引用卡片]"
            else:
                ref_summary = ref_content[:120]
            if ref_summary:
                prefix = f"「引用 {ref_name}: {ref_summary}」\n" if ref_name else f"「引用: {ref_summary}」\n"
                return f"{prefix}{title}".strip(), False, quoted_self
            return title, False, quoted_self
        return title, False, False

    # 链接 / 视频 / 公众号卡片
    parts = []
    if title:
        parts.append(f"[分享卡片] {title}")
    if des:
        parts.append(des[:200])
    if url:
        parts.append(url[:300])
    return "\n".join(parts).strip(), False, False


class WeChatDBReader:
    """微信 4.x 本地加密数据库只读增量监听器"""

    def __init__(self, key_file: Path, on_chat_renamed=None):
        self.key_file = Path(key_file)
        self.on_chat_renamed = on_chat_renamed
        self.account_dir: Optional[Path] = None
        self.db_storage: Optional[Path] = None
        self.self_wxid: str = ""
        self.keys: Dict[str, str] = {}
        self.contacts: Dict[str, str] = {}          # username -> display_name (remark or nick_name)
        self.contact_aliases: Dict[str, Tuple[str, str]] = {}  # username -> (remark, nick_name)
        self.chatroom_auto_titles: Dict[str, List[str]] = {}   # unnamed @chatroom -> member-joined title candidates
        self.chat_prev_names: Dict[str, List[str]] = {}        # renamed chat -> previous display names (for old HWND title match)
        self._file_sigs: Dict[str, Tuple[int, int, int, int]] = {}
        self._contact_sig: Optional[Tuple[int, int, int, int]] = None
        self._table_to_chat: Dict[str, str] = {}    # Msg_<md5> -> username
        self._cursors: Dict[Tuple[str, str], int] = {}  # (rel_db, table_name) -> last local_id
        self._initialized = False
        self._snap_dir = Path(tempfile.gettempdir()) / "wxbot_db_snap"
        self._snap_dir.mkdir(parents=True, exist_ok=True)
        self._img_cache_dir = Path(tempfile.gettempdir()) / "wxbot_img_cache"
        self._img_cache_dir.mkdir(parents=True, exist_ok=True)
        self._claimed_dats: Dict[str, Tuple[int, float]] = {}
        self.image_aes_key: str = ""
        self.image_xor_key: Optional[int] = None
        self._media_dl = None

        self._load_or_extract_keys()
        self._refresh_contacts(force=True)
        self._establish_baseline()

    # ---------------------------------------------------------
    # 密钥管理：优先读本地缓存，缺失时纯只读扫描一次
    # ---------------------------------------------------------
    def _load_or_extract_keys(self, force_extract: bool = False):
        if not force_extract and self.key_file.exists():
            try:
                data = json.loads(self.key_file.read_text(encoding="utf-8"))
                self.account_dir = Path(data["account_dir"])
                self.db_storage = Path(data["db_storage"])
                self.keys = dict(data.get("keys", {}))
                self.self_wxid = self._infer_self_wxid(self.account_dir)
                self.image_aes_key = str(data.get("image_aes_key") or "")
                self.image_xor_key = data.get("image_xor_key")
                if self.db_storage.exists() and self.keys:
                    logger.info(
                        "Loaded %d DB keys from %s (self_wxid=%s, img_key=%s)",
                        len(self.keys), self.key_file.name, self.self_wxid, bool(self.image_aes_key)
                    )
                    return
            except Exception as e:
                logger.warning("Failed to load %s (%s), will re-extract passively", self.key_file, e)

        logger.info("Extracting WeChat 4.x DB keys passively (read-only ReadProcessMemory)...")
        wadb, _ = _import_wechatauto_safely()

        wdb = wadb.WeChatDB()
        self.account_dir = Path(wdb.account_dir)
        self.db_storage = self.account_dir / "db_storage"
        self.self_wxid = self._infer_self_wxid(self.account_dir)
        self.keys = {
            k: (v.hex() if isinstance(v, (bytes, bytearray)) else str(v))
            for k, v in wdb._keys.items()
        }
        payload = {
            "account_dir": str(self.account_dir),
            "db_storage": str(self.db_storage),
            "self_wxid": self.self_wxid,
            "image_aes_key": self.image_aes_key,
            "image_xor_key": self.image_xor_key,
            "keys": self.keys,
        }
        self.key_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("Extracted & cached %d DB keys to %s (self_wxid=%s)", len(self.keys), self.key_file.name, self.self_wxid)

    def _ensure_media_downloader(self):
        if self._media_dl is None:
            wadb, wamedia = _import_wechatauto_safely()
            self._media_dl = wamedia.MediaDownloader(wadb.WeChatDB())
        if not self.image_aes_key or self.image_xor_key is None:
            res = self._media_dl.detect_image_key()
            if res:
                self.image_aes_key, self.image_xor_key = res
                if self.key_file.exists():
                    try:
                        data = json.loads(self.key_file.read_text(encoding="utf-8"))
                        data["image_aes_key"] = self.image_aes_key
                        data["image_xor_key"] = self.image_xor_key
                        self.key_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                logger.info("Extracted & cached WeChat image key (xor=%s)", self.image_xor_key)
        return self._media_dl

    @staticmethod
    def _infer_self_wxid(account_dir: Path) -> str:
        """从目录名 wxid_c5iecgxs85ib22_61f1 还原真实 wxid_c5iecgxs85ib22"""
        name = account_dir.name
        m = re.match(r"^(wxid_[A-Za-z0-9]+)_[0-9a-fA-F]{4}$", name)
        if m:
            return m.group(1)
        m2 = re.match(r"^(.+)_[0-9a-fA-F]{4}$", name)
        return m2.group(1) if m2 else name

    # ---------------------------------------------------------
    # 快照只读打开 (不触碰原库文件锁，完整包含 -wal 实时帧)
    # ---------------------------------------------------------
    @staticmethod
    def _get_file_sig(db_path: Path) -> Tuple[int, int, int, int]:
        st_db = db_path.stat()
        wal = Path(str(db_path) + "-wal")
        if wal.exists():
            st_wal = wal.stat()
            return (st_db.st_mtime_ns, st_db.st_size, st_wal.st_mtime_ns, st_wal.st_size)
        return (st_db.st_mtime_ns, st_db.st_size, 0, 0)

    def _open_snapshot(self, rel_db: str) -> Optional[sqlcipher3.Connection]:
        src = self.db_storage / rel_db
        if not src.exists():
            return None

        raw_hex = self.keys.get(rel_db) or self.keys.get(rel_db.replace("/", "\\"))
        if not raw_hex:
            logger.warning("Missing key for %s, triggering passive key refresh...", rel_db)
            self._load_or_extract_keys(force_extract=True)
            raw_hex = self.keys.get(rel_db) or self.keys.get(rel_db.replace("/", "\\"))
            if not raw_hex:
                return None

        with open(src, "rb") as f:
            salt_hex = f.read(16).hex()

        safe_name = rel_db.replace("\\", "_").replace("/", "_")
        self._snap_dir.mkdir(parents=True, exist_ok=True)
        dst = self._snap_dir / safe_name

        # 清理旧快照辅助文件后拷贝最新 (.db + -wal + -shm)
        for ext in ("", "-wal", "-shm"):
            p = Path(str(dst) + ext)
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

        shutil.copy2(src, dst)
        for ext in ("-wal", "-shm"):
            s_ext = Path(str(src) + ext)
            if s_ext.exists():
                shutil.copy2(s_ext, Path(str(dst) + ext))

        conn = sqlcipher3.connect(str(dst))
        conn.execute("PRAGMA cipher_compatibility = 4")
        conn.execute(f"PRAGMA key = \"x'{raw_hex}{salt_hex}'\"")
        # 快速校验解密可用
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn

    # ---------------------------------------------------------
    # 联系人与表名映射缓存
    # ---------------------------------------------------------
    def _refresh_contacts(self, force: bool = False):
        rel = r"contact\contact.db"
        src = self.db_storage / rel
        if not src.exists():
            return
        sig = self._get_file_sig(src)
        if not force and sig == self._contact_sig:
            return

        conn = None
        prev_contacts = dict(self.contacts)
        try:
            conn = self._open_snapshot(rel)
            if not conn:
                return
            for table in ("contact", "stranger"):
                try:
                    rows = conn.execute(f"SELECT username, remark, nick_name FROM {table}").fetchall()
                except Exception:
                    continue
                for username, remark, nick in rows:
                    if not username:
                        continue
                    r_str = (remark or "").strip()
                    n_str = (nick or "").strip()
                    display = r_str or n_str or username
                    if username not in self.contacts or table == "contact":
                        self.contacts[username] = display
                        self.contact_aliases[username] = (r_str, n_str)
                    self._table_to_chat[f"Msg_{hashlib.md5(username.encode('utf-8')).hexdigest()}"] = username

            # 未命名群聊兜底：从 chat_room.ext_buffer 提取成员顺序并拼出桌面端自动群名（如 "A、B、C"）
            try:
                cr_rows = conn.execute("SELECT username, ext_buffer FROM chat_room").fetchall()
                for cr_user, ext_buf in cr_rows:
                    if not cr_user or not ext_buf:
                        continue
                    raw_bytes = bytes(ext_buf) if isinstance(ext_buf, (bytes, bytearray, memoryview)) else b""
                    if not raw_bytes:
                        continue
                    seen_m = set()
                    member_names_no_self: List[str] = []
                    member_names_all: List[str] = []
                    for m_bytes in re.findall(rb"wxid_[A-Za-z0-9_-]{6,}", raw_bytes):
                        m_wxid = m_bytes.decode("ascii", errors="ignore")
                        if not m_wxid or m_wxid in seen_m:
                            continue
                        seen_m.add(m_wxid)
                        m_disp = self.contacts.get(m_wxid)
                        if not m_disp or m_disp == m_wxid:
                            continue
                        member_names_all.append(m_disp)
                        if m_wxid != self.self_wxid:
                            member_names_no_self.append(m_disp)
                    cands: List[str] = []
                    if member_names_no_self:
                        cands.append("、".join(member_names_no_self))
                    if member_names_all:
                        joined_all = "、".join(member_names_all)
                        if joined_all not in cands:
                            cands.append(joined_all)
                    if cands:
                        self.chatroom_auto_titles[cr_user] = cands
                        if self.contacts.get(cr_user, cr_user) == cr_user:
                            self.contacts[cr_user] = cands[0]
            except Exception as e:
                logger.debug("chat_room auto-title resolution skipped: %s", e)

            self._contact_sig = sig
            if not force:
                for u, new_disp in self.contacts.items():
                    old_disp = prev_contacts.get(u)
                    if old_disp and old_disp != u and new_disp and new_disp != u and old_disp != new_disp:
                        prev_list = self.chat_prev_names.setdefault(u, [])
                        if old_disp not in prev_list:
                            prev_list.append(old_disp)
                        if self.on_chat_renamed:
                            try:
                                self.on_chat_renamed(old_disp, new_disp)
                            except Exception as cb_e:
                                logger.debug("on_chat_renamed callback error (%s -> %s): %s", old_disp, new_disp, cb_e)
            logger.debug("Refreshed %d contacts from contact.db", len(self.contacts))
        except Exception as e:
            logger.warning("Failed to refresh contacts: %s", e)
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    def _list_message_dbs(self) -> List[str]:
        msg_dir = self.db_storage / "message"
        if not msg_dir.exists():
            return []
        result = []
        for p in sorted(msg_dir.glob("message_*.db")):
            if re.match(r"^message_\d+\.db$", p.name):
                result.append(f"message\\{p.name}")
        return result

    def _establish_baseline(self):
        """冷启动基线：记录各 Msg_* 表当前最大 local_id，避免重发历史消息"""
        total_tables = 0
        for rel_db in self._list_message_dbs():
            src = self.db_storage / rel_db
            conn = None
            try:
                self._file_sigs[rel_db] = self._get_file_sig(src)
                conn = self._open_snapshot(rel_db)
                if not conn:
                    continue
                self._update_name2id_mapping(conn)
                tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'").fetchall()
                ]
                for mt in tables:
                    row = conn.execute(f"SELECT MAX(local_id) FROM {mt}").fetchone()
                    self._cursors[(rel_db, mt)] = int(row[0] or 0)
                    total_tables += 1
            except Exception as e:
                logger.warning("Baseline scan error on %s: %s", rel_db, e)
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

        self._initialized = True
        logger.info(
            "DB cold-start baseline established (%d Msg_* tables across %d shards, %d contacts)",
            total_tables, len(self._file_sigs), len(self.contacts)
        )

    def _update_name2id_mapping(self, conn: sqlcipher3.Connection) -> Dict[int, str]:
        n2i: Dict[int, str] = {}
        try:
            for rowid, uname in conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall():
                if uname:
                    n2i[int(rowid)] = uname
                    tbl = f"Msg_{hashlib.md5(uname.encode('utf-8')).hexdigest()}"
                    self._table_to_chat[tbl] = uname
        except Exception:
            pass
        return n2i

    # ---------------------------------------------------------
    # 增量轮询新消息
    # ---------------------------------------------------------
    def poll_new_messages(self) -> List[InboundMessage]:
        """仅在文件 mtime/size 变化时读取快照并返回增量新消息"""
        self._refresh_contacts(force=False)
        messages: List[InboundMessage] = []

        for rel_db in self._list_message_dbs():
            src = self.db_storage / rel_db
            try:
                sig = self._get_file_sig(src)
            except Exception:
                continue

            if self._file_sigs.get(rel_db) == sig:
                continue

            conn = None
            try:
                conn = self._open_snapshot(rel_db)
                if not conn:
                    continue
                n2i = self._update_name2id_mapping(conn)
                tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'").fetchall()
                ]

                for mt in tables:
                    cursor_key = (rel_db, mt)
                    last_id = self._cursors.get(cursor_key)
                    is_brand_new_table = last_id is None
                    if is_brand_new_table:
                        last_id = 0

                    rows = conn.execute(
                        f"SELECT local_id, local_type, create_time, real_sender_id, message_content, source "
                        f"FROM {mt} WHERE local_id > ? ORDER BY local_id ASC",
                        (last_id,),
                    ).fetchall()
                    if not rows:
                        if cursor_key not in self._cursors:
                            self._cursors[cursor_key] = 0
                        continue

                    chat_username = self._table_to_chat.get(mt, "")
                    if not chat_username:
                        self._cursors[cursor_key] = int(rows[-1][0])
                        continue

                    # 跳过公众号/新闻/系统服务号，专注私聊与群聊
                    if chat_username.startswith("gh_") or chat_username in ("newsapp", "brandservicesessionholder", "weixin", "filehelper"):
                        self._cursors[cursor_key] = int(rows[-1][0])
                        continue

                    is_group = chat_username.endswith("@chatroom")
                    chat_name = self.contacts.get(chat_username, chat_username)

                    for local_id, local_type, create_time, real_sender_id, raw_content, raw_source in rows:
                        self._cursors[cursor_key] = int(local_id)
                        if is_brand_new_table and int(create_time or 0) < int(time.time()) - 180:
                            continue
                        parsed = self._parse_row(
                            chat_username=chat_username,
                            chat_name=chat_name,
                            is_group=is_group,
                            local_id=int(local_id),
                            local_type=int(local_type),
                            create_time=int(create_time or 0),
                            real_sender_id=int(real_sender_id or 0),
                            raw_content=raw_content,
                            raw_source=raw_source,
                            n2i=n2i,
                        )
                        if parsed is not None:
                            messages.append(parsed)

                self._file_sigs[rel_db] = sig
            except Exception as e:
                # 若恰好撞上微信 WAL checkpoint 写入瞬间，本轮跳过，下一轮 0.6s 自动重读
                logger.warning("Transient DB snapshot read error on %s: %s", rel_db, e)
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

        messages.sort(key=lambda m: (m.create_time, m.local_id))
        return messages

    def _parse_row(
        self,
        chat_username: str,
        chat_name: str,
        is_group: bool,
        local_id: int,
        local_type: int,
        create_time: int,
        real_sender_id: int,
        raw_content,
        raw_source,
        n2i: Dict[int, str],
    ) -> Optional[InboundMessage]:
        low32 = local_type & 0xFFFFFFFF
        high32 = (local_type >> 32) & 0xFFFFFFFF

        # 过滤系统通知(10000)、语音(34)、通话(50)等，保留文本(1)、图片(3)、视频(43)、表情包(47)、卡片/引用(49)
        if low32 not in (1, 3, 43, 47, 49):
            return None

        content_str = _decompress_value(raw_content)
        source_str = _decompress_value(raw_source)

        embedded_sender, body = _strip_group_sender_prefix(content_str, is_group)
        sender_wxid = n2i.get(real_sender_id) or embedded_sender or ("" if is_group else chat_username)
        is_self = bool(self.self_wxid and sender_wxid == self.self_wxid)
        sender_name = self.contacts.get(sender_wxid, sender_wxid) if sender_wxid else ""

        at_users = _extract_at_user_list(source_str)
        at_self = bool(self.self_wxid and (self.self_wxid in at_users))

        is_image = False
        text = ""
        raw_content_xml = ""

        if low32 == 1:
            text = body.strip()
        elif low32 in (3, 43, 47):
            is_image = True
            raw_content_xml = body
        elif low32 == 49:
            text, is_image, quoted_self = _parse_appmsg_xml(body, high32, self_wxid=self.self_wxid)
            if quoted_self:
                at_self = True
            if text.startswith("[文件附件] "):
                fname = text[len("[文件附件] "):].strip()
                doc_txt = self._resolve_file_attachment_text(fname, msg_ts=create_time)
                if doc_txt:
                    text = f"{text}\n【文件内容（前6000字）】：\n{doc_txt}"
                else:
                    logger.info("[%s] File attachment '%s' not yet readable from disk", chat_name, fname)

        if not text and not is_image:
            return None

        return InboundMessage(
            chat_username=chat_username,
            chat_name=chat_name,
            is_group=is_group,
            local_id=local_id,
            create_time=create_time,
            local_type=local_type,
            sender_wxid=sender_wxid,
            sender_name=sender_name,
            is_self=is_self,
            text=text,
            is_image=is_image,
            at_self=at_self,
            raw_source=source_str,
            raw_content_xml=raw_content_xml,
        )

    # ---------------------------------------------------------
    # 图片 (.dat 解密) 与表情包 (cdnurl 拉取) 解析
    # ---------------------------------------------------------
    def cleanup_image_cache(self, max_age_seconds: float = 600.0):
        now = time.time()
        for p in self._img_cache_dir.glob("*.*"):
            try:
                if now - p.stat().st_mtime > max_age_seconds:
                    p.unlink(missing_ok=True)
            except Exception:
                pass

    @staticmethod
    def _save_image_bytes_as_jpeg(raw_bytes: bytes, out_path: Path) -> Optional[Path]:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if getattr(im, "is_animated", False):
                im.seek(0)
            rgb = im.convert("RGB")
            rgb.save(out_path, format="JPEG", quality=92)
        return out_path if out_path.exists() else None

    def _dat_base_key(self, chat_md5: str, p: Path) -> str:
        stem = p.stem[:-2] if p.stem.endswith("_t") else p.stem
        return f"{chat_md5}:{stem}"

    def _find_dat_for_message(self, msg: InboundMessage) -> Optional[Path]:
        if not self.account_dir:
            return None
        chat_md5 = hashlib.md5(msg.chat_username.encode("utf-8")).hexdigest()
        ym = datetime.fromtimestamp(msg.create_time or time.time()).strftime("%Y-%m")
        img_dir = self.account_dir / "msg" / "attach" / chat_md5 / ym / "Img"
        if not img_dir.exists():
            return None

        now_ts = time.time()
        # 清理 10 分钟前的认领记录
        if len(self._claimed_dats) > 200:
            self._claimed_dats = {k: v for k, v in self._claimed_dats.items() if (now_ts - v[1]) <= 600.0}

        # 1. 精确文件名匹配 (<local_id>_<create_time>.dat 或 _t.dat)
        exact_prefix = f"{msg.local_id}_{msg.create_time}"
        for cand in (img_dir / f"{exact_prefix}.dat", img_dir / f"{exact_prefix}_t.dat"):
            if cand.exists() and cand.stat().st_size > 64:
                self._claimed_dats[self._dat_base_key(chat_md5, cand)] = (msg.local_id, now_ts)
                return cand

        # 2. 按 XML 中的 md5 属性匹配
        m_md5 = re.search(r'\bmd5="([0-9a-fA-F]{32})"', msg.raw_content_xml or "")
        if m_md5:
            md5_hex = m_md5.group(1).lower()
            for cand in (img_dir / f"{md5_hex}.dat", img_dir / f"{md5_hex}_t.dat"):
                if cand.exists() and cand.stat().st_size > 64:
                    self._claimed_dats[self._dat_base_key(chat_md5, cand)] = (msg.local_id, now_ts)
                    return cand

        # 3. 按时间窗口匹配该会话目录下新落盘且未被其他消息认领的 .dat (优先非 _t 原图)
        target_ts = msg.create_time or now_ts
        all_dats = []
        for p in img_dir.glob("*.dat"):
            if p.stat().st_size <= 64:
                continue
            if abs(p.stat().st_mtime - target_ts) > 45:
                continue
            owner = self._claimed_dats.get(self._dat_base_key(chat_md5, p))
            if owner and owner[0] != msg.local_id:
                continue
            all_dats.append(p)
        if not all_dats:
            return None
        all_dats.sort(key=lambda p: (p.stem.endswith("_t"), abs(p.stat().st_mtime - target_ts)))
        chosen = all_dats[0]
        self._claimed_dats[self._dat_base_key(chat_md5, chosen)] = (msg.local_id, now_ts)
        return chosen

    def resolve_message_image(self, msg: InboundMessage) -> Optional[Path]:
        """静默提取图片 (.dat 解密)、视频 (mp4 抽帧拼接 / 封面兜底) 或表情包 (cdnurl 首帧)"""
        self.cleanup_image_cache()
        low32 = msg.local_type & 0xFFFFFFFF

        if low32 == 47:
            return self._resolve_sticker(msg)
        if low32 == 43:
            return self._resolve_video_preview(msg)
        if low32 == 3:
            return self._resolve_dat_image(msg)
        return None

    def _resolve_video_preview(self, msg: InboundMessage) -> Optional[Path]:
        """优先对已下载的 .mp4 均匀抽取 4 帧拼成 2x2 宫格；未下载时自动兜底读取 _thumb.jpg 封面"""
        if not self.account_dir:
            return None
        ym = datetime.fromtimestamp(msg.create_time or time.time()).strftime("%Y-%m")
        vid_dir = self.account_dir / "msg" / "video" / ym
        if not vid_dir.exists():
            return None

        target_ts = msg.create_time or time.time()
        mp4_path = None
        thumb_path = None

        # 先按 md5 查找，再按时间戳窗口兜底
        m_md5 = re.search(r'\bmd5="([0-9a-fA-F]{32})"', msg.raw_content_xml or "")
        if m_md5:
            md5_hex = m_md5.group(1).lower()
            cand_mp4 = vid_dir / f"{md5_hex}.mp4"
            cand_thm = vid_dir / f"{md5_hex}_thumb.jpg"
            if cand_mp4.exists() and cand_mp4.stat().st_size > 1024:
                mp4_path = cand_mp4
            if cand_thm.exists() and cand_thm.stat().st_size > 256:
                thumb_path = cand_thm

        if not mp4_path:
            mp4s = [p for p in vid_dir.glob("*.mp4") if abs(p.stat().st_mtime - target_ts) <= 45 and p.stat().st_size > 1024]
            if mp4s:
                mp4s.sort(key=lambda p: abs(p.stat().st_mtime - target_ts))
                mp4_path = mp4s[0]

        if not thumb_path:
            thumbs = [p for p in vid_dir.glob("*_thumb.jpg") if abs(p.stat().st_mtime - target_ts) <= 45 and p.stat().st_size > 256]
            if thumbs:
                thumbs.sort(key=lambda p: abs(p.stat().st_mtime - target_ts))
                thumb_path = thumbs[0]

        chat_tag = hashlib.md5(msg.chat_username.encode("utf-8")).hexdigest()[:6]
        self._img_cache_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._img_cache_dir / f"vid_{chat_tag}_{msg.local_id}_{int(target_ts)}.jpg"

        if mp4_path:
            try:
                import subprocess
                md = self._ensure_media_downloader()
                exe = md._ffmpeg_exe()
                if exe:
                    with tempfile.TemporaryDirectory(prefix="wxvid_") as td:
                        # 用 fps 抽取最多 4 帧后用 Pillow 拼成 2x2 宫格图，单边缩放控制带宽
                        subprocess.run(
                            [exe, "-y", "-v", "error", "-i", str(mp4_path), "-vf", "fps=1,scale=640:-2", "-frames:v", "4", str(Path(td) / "v_%02d.jpg")],
                            capture_output=True, timeout=20,
                        )
                        frames = sorted(Path(td).glob("v_*.jpg"))
                        if frames:
                            imgs = [Image.open(fp).convert("RGB") for fp in frames[:4]]
                            w, h = imgs[0].size
                            cols = 2 if len(imgs) > 1 else 1
                            rows = (len(imgs) + 1) // 2
                            grid = Image.new("RGB", (w * cols, h * rows), (0, 0, 0))
                            for i, im in enumerate(imgs):
                                grid.paste(im.resize((w, h)), ((i % cols) * w, (i // cols) * h))
                                im.close()
                            grid.save(out_path, format="JPEG", quality=90)
                            if out_path.exists():
                                logger.info("[%s] Video keyframes grid ready: %s (%d frames)", msg.chat_name, out_path.name, len(imgs))
                                return out_path
            except Exception as e:
                logger.warning("[%s] Video keyframe extraction failed (%s), falling back to thumb", msg.chat_name, e)

        if thumb_path:
            try:
                return self._save_image_bytes_as_jpeg(thumb_path.read_bytes(), out_path)
            except Exception as e:
                logger.warning("[%s] Video thumb read failed: %s", msg.chat_name, e)
        return None

    def _resolve_sticker(self, msg: InboundMessage) -> Optional[Path]:
        xml = msg.raw_content_xml or ""
        m_url = re.search(r'\b(?:cdnurl|thumburl|externurl)="([^"]+)"', xml)
        if not m_url:
            return None
        url = html.unescape(m_url.group(1)).strip()
        if not url.startswith("http"):
            return None

        m_md5 = re.search(r'\bmd5="([0-9a-fA-F]{32})"', xml)
        cache_key = m_md5.group(1).lower() if m_md5 else hashlib.md5(url.encode("utf-8")).hexdigest()
        self._img_cache_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._img_cache_dir / f"stk_{cache_key}.jpg"
        if out_path.exists() and out_path.stat().st_size > 512:
            out_path.touch()
            return out_path

        try:
            with requests.Session() as s:
                s.trust_env = False
                resp = s.get(url, timeout=8)
            if resp.status_code == 200 and len(resp.content) > 256:
                return self._save_image_bytes_as_jpeg(resp.content, out_path)
        except Exception as e:
            logger.warning("[%s] Sticker download failed: %s", msg.chat_name, e)
        return None

    def _resolve_file_attachment_text(self, filename: str, msg_ts: int = 0, max_chars: int = 6000) -> str:
        """在 msg/file 下定位最新落盘的同名附件（兼容重名 (1)/(2) 后缀）并提取文本。"""
        if not filename or not self.account_dir:
            return ""
        ext = Path(filename).suffix.lower()
        if ext not in _SUPPORTED_DOC_EXTS:
            return ""
        file_root = self.account_dir / "msg" / "file"
        if not file_root.exists():
            return ""

        matched: Optional[Path] = None
        max_attempts = 12 if msg_ts else 4
        fresh_cutoff = (msg_ts - 10) if msg_ts else 0
        for attempt in range(max_attempts):
            cands = [
                p for p in file_root.rglob("*")
                if p.is_file() and match_same_doc_name(p.name, filename) and p.stat().st_size > 0
            ]
            if cands:
                newest = max(cands, key=lambda p: p.stat().st_mtime)
                if not msg_ts or newest.stat().st_mtime >= fresh_cutoff:
                    matched = newest
                    break
            if attempt < max_attempts - 1:
                time.sleep(0.4)
        if not matched:
            if msg_ts:
                logger.warning("Timed out waiting for fresh attachment '%s' (msg_ts=%d); refusing stale fallback", filename, msg_ts)
            return ""
        try:
            text = _extract_document_text(matched, max_chars=max_chars)
            if text:
                logger.info("Extracted %d chars from document attachment '%s'", len(text), matched.name)
            return text
        except Exception as e:
            logger.warning("Failed to extract text from '%s': %s", matched.name, e)
            return ""

    @staticmethod
    def _decode_wxgf_bytes(md, raw_wxgf: bytes) -> Optional[bytes]:
        """解码 WXGF（支持双帧 HEVC：自动跳过纯白/纯色 Alpha 掩码帧，选取信息量最大的 RGB 帧）"""
        import subprocess

        exe = md._ffmpeg_exe()
        hevc = md._extract_hevc(raw_wxgf)
        if not exe or not hevc:
            return None

        with tempfile.TemporaryDirectory(prefix="wxgf_") as td:
            src = Path(td) / "in.hevc"
            src.write_bytes(hevc)
            subprocess.run(
                [exe, "-y", "-v", "error", "-i", str(src), str(Path(td) / "f_%02d.jpg")],
                capture_output=True,
                timeout=30,
            )
            frames = sorted(Path(td).glob("f_*.jpg"))
            if not frames:
                return None
            if len(frames) == 1:
                return frames[0].read_bytes()

            best_bytes = None
            best_score = -1.0
            for fp in frames:
                try:
                    data = fp.read_bytes()
                    with Image.open(io.BytesIO(data)) as im:
                        score = max(ImageStat.Stat(im.convert("RGB")).stddev)
                    if score > best_score:
                        best_score = score
                        best_bytes = data
                except Exception:
                    pass
            return best_bytes

    def _resolve_dat_image(self, msg: InboundMessage) -> Optional[Path]:
        dat_path = None
        for _ in range(6):
            cand = self._find_dat_for_message(msg)
            if cand:
                dat_path = cand
                if not cand.stem.endswith("_t"):
                    break
                # 若先命中 _t.dat 缩略图，短暂等待原图 .dat 落盘（最多 ~1.5s）
                full_cand = cand.with_name(f"{cand.stem[:-2]}.dat")
                if full_cand.exists() and full_cand.stat().st_size > 64:
                    dat_path = full_cand
                    break
            time.sleep(0.35)
        if not dat_path:
            logger.warning("[%s] No .dat image file found for msg local_id=%d", msg.chat_name, msg.local_id)
            return None

        chat_tag = hashlib.md5(msg.chat_username.encode("utf-8")).hexdigest()[:6]
        self._img_cache_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._img_cache_dir / f"img_{chat_tag}_{msg.local_id}_{dat_path.stem}.jpg"
        try:
            md = self._ensure_media_downloader()
            raw = md.decrypt_image(str(dat_path), aes_key=self.image_aes_key, xor_key=self.image_xor_key)
            if raw[:4] == b"wxgf":
                raw = self._decode_wxgf_bytes(md, raw)
            if not raw:
                return None
            saved = self._save_image_bytes_as_jpeg(raw, out_path)
            if saved:
                with Image.open(saved) as im:
                    if max(ImageStat.Stat(im).stddev) < 1.0 and not dat_path.stem.endswith("_t"):
                        thumb = dat_path.with_name(f"{dat_path.stem}_t.dat")
                        if thumb.exists():
                            t_raw = md.decrypt_image(str(thumb), aes_key=self.image_aes_key, xor_key=self.image_xor_key)
                            if t_raw and t_raw[:4] != b"wxgf":
                                return self._save_image_bytes_as_jpeg(t_raw, out_path)
            return saved
        except Exception as e:
            logger.warning("[%s] Failed to decrypt %s: %s", msg.chat_name, dat_path.name, e)
            return None

    def get_chat_match_names(self, chat_username: str) -> List[str]:
        """返回该会话可能出现在独立微信窗口标题中的名称候选（备注、昵称、未命名群成员拼接名、历史旧名）"""
        names = []
        r, n = self.contact_aliases.get(chat_username, ("", ""))
        for candidate in (
            r, n, self.contacts.get(chat_username, ""),
            *self.chatroom_auto_titles.get(chat_username, []),
            *self.chat_prev_names.get(chat_username, []),
        ):
            if candidate and candidate not in names:
                names.append(candidate)
        return names
