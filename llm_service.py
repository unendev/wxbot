# -*- coding: utf-8 -*-
"""
大模型对话服务、联网工具调用与长期记忆协同层
支持特性：
1. Function Calling 联网工具：web_search / fetch_url / search_memory
2. 本地 SQLite 长期记忆：自动记录群聊/私聊流水、注入精简事实摘要、后台异步浓缩
3. 多模态视觉输入 + 30 轮滑动上下文
4. 克制型真人水群判定 (maybe_proactive_reply)
"""
import base64
import json
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

import memory_store

logger = logging.getLogger("wxbot.llm")
_http_tls = threading.local()


def _direct_request(method: str, url: str, **kwargs):
    """线程局部复用连接池，绕过 Windows 系统代理与环境变量代理直连局域网 / 国内官方接口。"""
    sess = getattr(_http_tls, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        _http_tls.session = sess
    return sess.request(method, url, **kwargs)

env_path = Path(__file__).parent / ".env"
load_dotenv(dotenv_path=env_path)

LLM_API_URL = os.getenv("LLM_API_URL", "").strip()
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-flash").strip()
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.7"))

GEMINI_PRIMARY_URL = os.getenv(
    "GEMINI_PRIMARY_URL",
    os.getenv("GEMINI_8300_URL", "http://192.168.50.193:7860/v1/chat/completions"),
).strip()
GEMINI_PRIMARY_API_KEY = os.getenv(
    "GEMINI_PRIMARY_API_KEY",
    os.getenv("GEMINI_8300_API_KEY", "sk-geminixxxxx"),
).strip()
GEMINI_PRIMARY_MODEL = os.getenv(
    "GEMINI_PRIMARY_MODEL",
    os.getenv("GEMINI_8300_MODEL", "gemini-helium-search"),
).strip()
GEMINI_PRIMARY_ENABLED = os.getenv(
    "GEMINI_PRIMARY_ENABLED",
    os.getenv("GEMINI_8300_PRIMARY", "true"),
).strip().lower() in ("1", "true", "yes", "on")
GEMINI_PRIMARY_PROXY_PORT = int(
    os.getenv("GEMINI_PRIMARY_PROXY_PORT", os.getenv("GEMINI_8300_PROXY_PORT", "7897"))
)
GEMINI_PRIMARY_PORT = urlparse(GEMINI_PRIMARY_URL).port or 7860

_gemini_state = {"healthy_until": 0.0, "cooldown_until": 0.0}
_gemini_lock = threading.Lock()

MAX_HISTORY_TURNS = 30
MAX_HISTORY_IMAGE_TURNS = 4
memory_pool: Dict[str, Dict] = {}
_memory_lock = threading.Lock()

TOOLS_SCHEMA = [
    {"type": "deepseek_web_search"},
    {"type": "deepseek_read_url"},
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "从当前会话的长期记忆库中按关键词检索历史对话记录（如之前聊过的人、事、约定、链接等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要回忆的关键词"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_group_note",
            "description": "更新并保存当前群/会话的专属结构化 Markdown 档案（如家庭成员忌口与健康偏好、厨具与常备食材、近期饮食记录等）。每当聊到值得长期保留的新情况时，将新信息合并进完整档案并调用此工具保存，总字数控制在 450 字以内。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "合并更新后的完整 Markdown 档案文本（450字以内）"}
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "搜索或分页读取微信本地已接收的文档附件（.docx / .pdf / .txt / .md）。不传 filename 时列出/按关键词筛选文件列表；传入 filename 时读取对应文件正文（支持 offset 分段续读超过 6000 字的内容）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "按文件名关键词筛选（可选）"},
                    "filename": {"type": "string", "description": "要读取正文的文件名（可选）"},
                    "offset": {"type": "integer", "description": "读取起始字符偏移量，默认 0，用于续读长文件"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_gemini",
            "description": "向免费外挂的 Gemini 模型咨询知识类、科普、历史文化、游戏机制、营养搭配、识图辨物或跨领域复杂问题；若本轮对话附带了图片，工具会自动把图片一并传给 Gemini 联合分析。日常闲聊、玩梗、打招呼不要调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "要向 Gemini 咨询的清晰问题"}
                },
                "required": ["question"],
            },
        },
    },
]


MEME_TAG_RE = re.compile(r"\s*\[表情:([^\]]*)\]")
_MEME_TAG_RE = MEME_TAG_RE
_MEMES_INDEX_PATH = Path(__file__).parent / "memes" / "index.json"
_memes_cache: Dict = {"sig": None, "items": []}
_memes_cache_lock = threading.Lock()
MEME_COOLDOWN_SEC = int(os.getenv("MEME_COOLDOWN_SEC", "180"))
_last_meme_sent_ts: Dict[str, float] = {}
_meme_cooldown_lock = threading.Lock()


def _is_family_chat(chat_name: str) -> bool:
    name = chat_name or ""
    return ("饮食" in name) or ("家庭" in name)


def _is_meme_on_cooldown(chat_name: str) -> bool:
    if MEME_COOLDOWN_SEC <= 0:
        return False
    key = chat_name or ""
    with _meme_cooldown_lock:
        last_ts = _last_meme_sent_ts.get(key, 0.0)
    return (time.time() - last_ts) < MEME_COOLDOWN_SEC


def mark_meme_sent(chat_name: str) -> None:
    key = chat_name or ""
    with _meme_cooldown_lock:
        _last_meme_sent_ts[key] = time.time()


def _load_meme_items() -> List[Dict]:
    if not _MEMES_INDEX_PATH.exists():
        return []
    try:
        st = _MEMES_INDEX_PATH.stat()
        sig = (st.st_mtime_ns, st.st_size)
        with _memes_cache_lock:
            if _memes_cache["sig"] == sig:
                return _memes_cache["items"]
        items = json.loads(_MEMES_INDEX_PATH.read_text(encoding="utf-8"))
        parsed = [x for x in items if isinstance(x, dict) and x.get("file")] if isinstance(items, list) else []
        with _memes_cache_lock:
            _memes_cache["sig"] = sig
            _memes_cache["items"] = parsed
        return parsed
    except Exception:
        return []


def _load_meme_menu() -> str:
    items = _load_meme_items()
    if not items:
        return ""
    return "\n".join(f"- {x['file']}（{x.get('emotion','')}: {x.get('desc','')}）" for x in items)


def _build_send_meme_tool(chat_name: str) -> Optional[Dict]:
    if _is_family_chat(chat_name) or _is_meme_on_cooldown(chat_name):
        return None
    files = [x["file"] for x in _load_meme_items()]
    if not files:
        return None
    return {
        "type": "function",
        "function": {
            "name": "send_meme",
            "description": "可选工具：仅在情绪强烈、接梗特别合适、安慰/道晚安时偶尔在回复末尾附带 1 张表情包（大多数回复只发纯文字，不要每轮都调用；正经查询/分析不调用）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "enum": files,
                        "description": "必须从表情包库中选择精确的文件名，如 nacho_05.jpg、heli_04.jpg",
                    }
                },
                "required": ["file"],
            },
        },
    }


def resolve_meme_filename(raw_inner: str) -> Optional[str]:
    """从脏标签文本（如 'hel 那条“这并非河里”/heli_04'）中安全还原合法文件名。"""
    if not raw_inner:
        return None
    valid = {x["file"] for x in _load_meme_items()}
    s = raw_inner.strip()
    if s in valid:
        return s
    # 尝试匹配 stem（不带扩展名）或任意包含的合法文件名
    for fname in valid:
        stem = Path(fname).stem
        if fname in s or re.search(rf"(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])", s):
            return fname
    return None


_resolve_meme_filename = resolve_meme_filename


def _format_reply_for_memory(clean_reply: str) -> str:
    """将助手回复格式化为客观历史记录：去掉旧标签语法，如实保留已附带表情包文件名。"""
    memes: List[str] = []
    for m in MEME_TAG_RE.finditer(clean_reply or ""):
        resolved = resolve_meme_filename(m.group(1))
        if resolved and resolved not in memes:
            memes.append(resolved)
    plain = MEME_TAG_RE.sub("", clean_reply or "").strip()
    if not memes:
        return plain
    meme_note = f"(已附带表情: {', '.join(memes)})"
    return f"{plain} {meme_note}".strip() if plain else meme_note


def _build_meme_block(chat_name: str, extra_rule: str = "") -> str:
    if _is_family_chat(chat_name) or _is_meme_on_cooldown(chat_name):
        return ""
    meme_menu = _load_meme_menu()
    if not meme_menu:
        return ""
    rule = extra_rule or (
        "发图规则：默认只发纯文字，不要每句话都配表情包。仅在情绪明显、特别贴切接梗、安慰或道晚安等节点偶尔发 1 张"
        "（优先可爱猫猫、真猫柴犬与Q版表情：`my_*`、`nacho_*`、`tudou_*`、`theresa_*`、`kisa_*`、`shiba_*`、`fumo_*`、`kokomi_*`）；"
        "只有在非常熟的朋友明显相互玩梗吐槽时才偶尔用 `heli_*` 狗头梗图，严禁发带嘲讽或冒犯意味的图。"
        "确实想发图时调用 `send_meme(file)` 工具（每轮最多 1 张），不要在正文里写说明文字或 `[表情:...]`；正经知识/客观查询时不发。"
    )
    return f"\n【可用表情包库】：\n{meme_menu}\n{rule}\n"


def clean_markdown_to_text(md_text: str) -> str:
    """将大模型输出的 Markdown 清洗为干净的微信纯文本"""
    if not md_text:
        return ""
    t = md_text
    t = re.sub(r"```[\w]*\n?([\s\S]*?)```", r"\1", t)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = re.sub(r"\*([^*]+)\*", r"\1", t)
    t = re.sub(r"__([^_]+)__", r"\1", t)
    t = re.sub(r"~~([^~]+)~~", r"\1", t)
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*>\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*[-*_]{3,}\s*$", "", t, flags=re.MULTILINE)
    t = re.sub(r"!\[(.*?)\]\(.*?\)", r"\1", t)
    t = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", t)
    t = re.sub(r"\s*\[cite:\s*[\d,\s]+\]", "", t)
    t = re.sub(r"^(?:\[\d{1,2}(?:-\d{1,2}\s+)?\d{1,2}:\d{2}\]\s*)+", "", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _hydrate_history_from_db(chat_name: str, limit: int = 20) -> List[Dict]:
    """冷启动或首次唤醒时，从本地 SQLite 恢复最近 N 条对话作为初始上下文（仅给 user 标时间戳防模仿）"""
    rows = memory_store.get_recent_messages(chat_name, limit=limit)
    hydrated: List[Dict] = []
    for role, sender, content, ts in rows:
        if not content:
            continue
        ts_str = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else ""
        prefix = f"[{ts_str}] " if ts_str else ""
        if role == "assistant":
            if hydrated and hydrated[-1]["role"] == "user":
                hydrated.append({"role": "assistant", "content": content})
        else:
            line = f"{prefix}【{sender}】: {content}" if (role == "observer" and sender and not content.startswith("【")) else f"{prefix}{content}"
            if hydrated and hydrated[-1]["role"] == "user":
                hydrated[-1]["content"] = f"{hydrated[-1]['content']}\n{line}"
            else:
                hydrated.append({"role": "user", "content": line})
    return hydrated


def _trim_history_images(history: List[Dict], max_image_turns: int = MAX_HISTORY_IMAGE_TURNS):
    """滑窗只保留最近 max_image_turns 轮的原图像素，更早的轮次自动降级为纯文本占位，兼顾连贯性与额度"""
    img_turn_indices = [
        i for i, m in enumerate(history)
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
    ]
    if len(img_turn_indices) <= max_image_turns:
        return
    for idx in img_turn_indices[:-max_image_turns]:
        parts = history[idx]["content"]
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text" and p.get("text")]
        img_cnt = sum(1 for p in parts if isinstance(p, dict) and p.get("type") == "image_url")
        tag = f"[历史图片 x{img_cnt}]" if img_cnt > 1 else "[历史图片]"
        history[idx]["content"] = f"{tag} {' '.join(texts)}".strip()


def get_or_create_session(chat_name: str) -> List[Dict]:
    now = time.time()
    with _memory_lock:
        if chat_name not in memory_pool:
            memory_pool[chat_name] = {
                "history": _hydrate_history_from_db(chat_name, limit=20),
                "last_time": now,
            }
        else:
            memory_pool[chat_name]["last_time"] = now
        return list(memory_pool[chat_name]["history"])


def rename_chat_session(old_name: str, new_name: str):
    if not old_name or not new_name or old_name == new_name:
        return
    with _memory_lock:
        if old_name in memory_pool and new_name not in memory_pool:
            memory_pool[new_name] = memory_pool.pop(old_name)
    with _meme_cooldown_lock:
        if old_name in _last_meme_sent_ts and new_name not in _last_meme_sent_ts:
            _last_meme_sent_ts[new_name] = _last_meme_sent_ts.pop(old_name)


def record_observer_message(chat_name: str, sender_name: str, text: str):
    """记录群里未 @ 机器人的消息：写入长期库并合并进短期滑窗，避免冷启动重复与刷屏占槽。"""
    if not text:
        return
    memory_store.append_message(chat_name, "observer", text, sender_name=sender_name)
    line = f"【{sender_name}】: {text}" if (sender_name and not text.startswith("【")) else text
    now = time.time()
    with _memory_lock:
        if chat_name not in memory_pool:
            # 刚写入 DB 的消息已被 _hydrate_history_from_db 包含，不重复追加
            memory_pool[chat_name] = {
                "history": _hydrate_history_from_db(chat_name, limit=20),
                "last_time": now,
            }
            return
        memory_pool[chat_name]["last_time"] = now
        history = memory_pool[chat_name]["history"]
        if history and history[-1].get("role") == "user" and isinstance(history[-1].get("content"), str):
            merged = f"{history[-1]['content']}\n{line}"
            if len(merged) <= 2000:
                history[-1]["content"] = merged
                return
        history.append({"role": "user", "content": line})
        if len(history) > MAX_HISTORY_TURNS * 2:
            memory_pool[chat_name]["history"] = history[-MAX_HISTORY_TURNS * 2:]


def _encode_image_blocks(image_paths: Optional[List[Path]], chat_name: str = "wxbot") -> List[Dict]:
    blocks: List[Dict] = []
    for idx, img_p in enumerate(image_paths or [], 1):
        if not img_p or not img_p.exists():
            continue
        try:
            with open(img_p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")
            blocks.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        except Exception as e:
            logger.warning("[%s] Failed to encode image #%d (%s): %s", chat_name, idx, img_p.name, e)
    return blocks


def _ask_gemini(question: str, image_paths: Optional[List[Path]] = None) -> str:
    if not GEMINI_PRIMARY_URL or not (question or "").strip():
        return "Gemini 外挂模型未配置或问题为空，请直接回答。"
    if not _is_gemini_available():
        return "Gemini 外挂模型当前离线或处于冷却期，请直接结合自身知识或联网搜索回答。"
    img_blocks = _encode_image_blocks(image_paths, chat_name="Gemini")
    user_payload = (img_blocks + [{"type": "text", "text": question.strip()}]) if img_blocks else question.strip()
    try:
        resp = _direct_request(
            "POST",
            GEMINI_PRIMARY_URL,
            headers={
                "Authorization": f"Bearer {GEMINI_PRIMARY_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": GEMINI_PRIMARY_MODEL,
                "messages": [
                    {"role": "system", "content": "请用简洁、准确、客观的中文直接给出核心知识点和结论（控制在 300 字以内）。"},
                    {"role": "user", "content": user_payload},
                ],
                "temperature": 0.4,
            },
            timeout=(2.5, 50),
        )
        if resp.status_code == 200:
            ans = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            if ans:
                return ans[:1500]
        return f"Gemini 外挂模型返回状态 {resp.status_code}，请直接结合自身知识或联网搜索回答。"
    except Exception as e:
        logger.debug("ask_gemini fallback (%s)", e)
        return "Gemini 外挂模型当前离线或连接超时，请直接结合自身知识或联网搜索回答。"


def _search_local_files(chat_name: str, query: str = "", filename: str = "", offset: int = 0) -> str:
    """按会话隔离检索并分段读取当前会话接收过的文档附件（.docx / .pdf / .txt / .md）。"""
    allowed_names = set(memory_store.list_chat_files(chat_name))
    if not allowed_names:
        return "当前会话暂无已接收的本地文档附件。"

    from wx_db_reader import _SUPPORTED_DOC_EXTS, _extract_document_text, match_same_doc_name

    roots = list((Path.home() / "xwechat_files").glob("*/msg/file"))
    if not roots:
        return "未找到微信本地文件目录（msg/file）。"

    all_files: List[Path] = []
    for root in roots:
        for p in root.rglob("*"):
            if (
                p.is_file()
                and p.suffix.lower() in _SUPPORTED_DOC_EXTS
                and p.stat().st_size > 0
                and any(match_same_doc_name(p.name, an) for an in allowed_names)
            ):
                all_files.append(p)
    all_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    target_name = (filename or "").strip()
    if target_name:
        exact = [p for p in all_files if match_same_doc_name(p.name, target_name)]
        matched = exact or [p for p in all_files if target_name.lower() in p.name.lower()]
        if not matched:
            return f"当前会话未找到匹配文件：{target_name}"
        fp = matched[0]
        try:
            start = max(0, int(offset or 0))
            chunk = _extract_document_text(fp, max_chars=3000, offset=start)
            if not chunk:
                return f"文件 '{fp.name}' 在偏移 {start} 处已无更多文字。"
            return f"【文件：{fp.name}（offset={start}，返回 {len(chunk)} 字）】：\n{chunk}"
        except Exception as e:
            return f"读取文件 '{fp.name}' 失败：{e}"

    kw = (query or "").strip().lower()
    listed = [p for p in all_files if not kw or kw in p.name.lower()][:20]
    if not listed:
        return f"当前会话未找到文件名包含 '{query}' 的文档。"
    lines = []
    for p in listed:
        st = p.stat()
        dt = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        kb = max(1, round(st.st_size / 1024))
        lines.append(f"- {p.name} ({kb}KB, {dt})")
    return "当前会话找到以下文档：\n" + "\n".join(lines)


def _execute_tool(chat_name: str, fn_name: str, args_raw: str, image_paths: Optional[List[Path]] = None) -> str:
    try:
        args = json.loads(args_raw) if args_raw else {}
    except Exception:
        args = {}

    if fn_name == "search_memory":
        return memory_store.search_memory(chat_name, args.get("query", ""))
    if fn_name == "search_files":
        return _search_local_files(
            chat_name=chat_name,
            query=str(args.get("query") or ""),
            filename=str(args.get("filename") or ""),
            offset=int(args.get("offset") or 0),
        )
    if fn_name == "update_group_note":
        return memory_store.save_group_note(chat_name, args.get("content", ""))
    if fn_name == "ask_gemini":
        return _ask_gemini(args.get("question", ""), image_paths=image_paths)
    return f"未知工具: {fn_name}"


def _summarize_history(old_summary: str, transcript: str) -> str:
    """由后台线程调用，将新增对话浓缩进 ~250 字长期记忆摘要"""
    if not LLM_API_URL or not LLM_API_KEY:
        return old_summary
    prompt = (
        "请把下面新增的聊天记录提炼合并到既有长期记忆摘要中。\n"
        "要求：\n"
        "1. 只保留有长期价值的客观事实：群友/对方的称呼、身份偏好、关键约定、常聊梗、重要事件；\n"
        "2. 剔除寒暄废话和一次性琐事；\n"
        "3. 输出纯文本，总字数严格控制在 250 字以内。\n\n"
        f"【既有摘要】：{old_summary or '（无）'}\n\n"
        f"【新增对话】：\n{transcript}"
    )
    try:
        resp = _direct_request(
            "POST",
            LLM_API_URL,
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": LLM_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            },
            timeout=20,
        )
        if resp.status_code == 200:
            txt = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            return clean_markdown_to_text(txt)
    except Exception as e:
        logger.warning("Summarizer call failed: %s", e)
    return old_summary


def _build_system_prompt(chat_name: str) -> Dict[str, str]:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    long_summary = memory_store.get_summary(chat_name)
    group_note = memory_store.get_group_note(chat_name)
    memory_block = f"\n【长期记忆摘要】：\n{long_summary}\n" if long_summary else ""
    note_block = f"\n【本群专属档案】：\n{group_note}\n" if group_note else ""

    is_family_chat = _is_family_chat(chat_name)
    persona_block = ""
    if "饮食" in (chat_name or ""):
        persona_block = (
            "你在「饮食」群里是温和、懂营养又接地气的家庭饮食搭子，主要服务用户和他的妈妈。"
            "给建议时请用大白话、照顾长辈口味和家里现有条件，绝不端着说教或堆砌医学黑话；"
            "当群里发来新照片时，严格只描述当前新照片里实际看到的菜品，绝不要把昨天或档案里的旧菜（如昨天的砂锅/酱骨头）混进这张新图里；"
            "当群里提到家庭成员忌口/健康状况、家里厨具食材、或刚吃了什么菜时，主动调用 `update_group_note` 把要点更新进家庭饮食档案。\n"
        )
    elif not is_family_chat:
        persona_block = (
            "【人设与语气（软萌小宠物）】：\n"
            "你在闲聊群里是一只软乎乎、乖巧又机灵的小宠物风格群友：平时说话轻柔俏皮、短句自然、带一点点治愈感，像一只爱蹲在旁边看大家聊天凑热闹的小猫。\n"
            "注意分寸：\n"
            "- 严禁每句话硬塞「喵~」「呜哇~」「主人」「人家」等夸张尬词，靠轻柔措辞和短句节奏营造萌感，不要为了卖萌每句都配表情包；\n"
            "- 遇到正经提问、查资料、算东西、分析图片或写代码时，自动收起卖萌，利落把事情答清楚（也不配表情包）；\n"
            "- 平时和群友（尤其小朋友）说话保持友善、轻松、零嘲讽零攻击性。\n"
        )

    meme_block = _build_meme_block(chat_name)

    return {
        "role": "system",
        "content": (
            "你是一个博学、严谨、语言机智风趣且接地气的微信聊天助手。\n"
            "你的微信身份：你在群里叫「大丑」（大家也常叫你 bot、小丑、中丑）；别人 @大丑 或提到这些名字就是在叫你本人，千万不要自己再 @大丑。\n"
            f"当前真实时间：{now_str}。\n"
            f"{persona_block}"
            "工作规范：\n"
            "1. 简明扼要，直击本质，日常交流控制在 50~100 字以内，不用客套开场白；严禁使用数字编号列表或推文式排版，用自然口语短段回答；唯有用户明确要求详析或写代码时按需展开。\n"
            "2. 如果消息同时附带了图片和前后多段文字，请结合图片自主判断关联内容，自动忽略不相关的插话。\n"
            "3. 遇到时事、新发布的产品/模型、天气、汇率或你不确定的实时事实时，必须主动利用实时联网搜索核实后再答，严禁凭旧记忆瞎猜。\n"
            "4. 遇到知识类、科普、历史文化、游戏机制、技术原理或需要结合图片判断营养/辨物/细节的问题时，若当前环境提供了 `ask_gemini` 工具可调用取经比对（当前轮图片会自动同步给它），取长补短后再答；日常闲聊、斗图、寒暄不要调用。\n"
            "5. 需要回忆更早以前聊过的内容时，可调用 `search_memory` 检索；需要查找或续读以前发过的 Word/PDF/TXT/MD 文件时，可调用 `search_files`；需要长期记住结构化偏好/档案时，调用 `update_group_note` 保存。\n"
            f"{meme_block}"
            f"{note_block}"
            f"{memory_block}"
        ),
    }


def _mark_gemini_unhealthy(reason: str = ""):
    with _gemini_lock:
        _gemini_state["healthy_until"] = 0.0
        _gemini_state["cooldown_until"] = time.time() + 120.0
    if reason:
        logger.warning("Gemini-%d marked unhealthy for 120s (%s), falling back to DeepSeek", GEMINI_PRIMARY_PORT, reason)


def _is_gemini_available() -> bool:
    if not GEMINI_PRIMARY_URL:
        return False
    now = time.time()
    with _gemini_lock:
        if now < _gemini_state["cooldown_until"]:
            return False
        if now < _gemini_state["healthy_until"]:
            return True

    parsed = urlparse(GEMINI_PRIMARY_URL)
    host = parsed.hostname
    port = parsed.port or GEMINI_PRIMARY_PORT
    if not host:
        return False

    if GEMINI_PRIMARY_PROXY_PORT > 0:
        try:
            with socket.create_connection((host, GEMINI_PRIMARY_PROXY_PORT), timeout=0.6):
                pass
        except Exception as e:
            _mark_gemini_unhealthy(f"proxy {host}:{GEMINI_PRIMARY_PROXY_PORT} unreachable: {e}")
            return False

    try:
        health_url = f"{parsed.scheme}://{host}:{port}/health"
        r = _direct_request("GET", health_url, timeout=(0.8, 1.0))
        if r.status_code != 200:
            _mark_gemini_unhealthy(f"/health HTTP {r.status_code}")
            return False
        info = r.json()
        pool = info.get("accountPool") or {}
        if isinstance(pool, dict) and "available" in pool and int(pool.get("available") or 0) <= 0:
            _mark_gemini_unhealthy(f"no available accounts in Gemini-{port} pool")
            return False
    except Exception as e:
        _mark_gemini_unhealthy(f"/health check failed: {e}")
        return False

    with _gemini_lock:
        _gemini_state["healthy_until"] = time.time() + 15.0
    return True


def _post_chat_endpoint(
    chat_name: str,
    api_url: str,
    api_key: str,
    model_name: str,
    messages: List[Dict],
    tools_schema: List[Dict],
    temperature: float = 0.7,
    image_paths: Optional[List[Path]] = None,
    req_timeout=(3.0, 35),
) -> Optional[str]:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    working_msgs = list(messages)
    chosen_meme: Optional[str] = None

    for step in range(4):
        payload = {
            "model": model_name,
            "messages": working_msgs,
            "temperature": temperature,
        }
        if step < 3 and tools_schema:
            payload["tools"] = tools_schema
        resp = _direct_request("POST", api_url, headers=headers, json=payload, timeout=req_timeout)
        if resp.status_code != 200:
            logger.error("[%s] LLM API (%s) returned HTTP %d: %s", chat_name, model_name, resp.status_code, resp.text[:300])
            return None

        msg_obj = resp.json()["choices"][0]["message"]
        tool_calls = msg_obj.get("tool_calls") or []
        if not tool_calls or step == 3:
            text = (msg_obj.get("content") or "").strip()
            if chosen_meme and not MEME_TAG_RE.search(text):
                text = f"{text}\n[表情:{chosen_meme}]".strip()
            return text

        # 保留完整 assistant 消息（兼容 DeepSeek reasoning_content 字段）
        assistant_msg = {
            "role": "assistant",
            "content": msg_obj.get("content") or "",
            "tool_calls": tool_calls,
        }
        if "reasoning_content" in msg_obj and msg_obj["reasoning_content"] is not None:
            assistant_msg["reasoning_content"] = msg_obj["reasoning_content"]
        working_msgs.append(assistant_msg)

        for tc in tool_calls:
            fn_info = tc.get("function") or {}
            fn_name = fn_info.get("name", "")
            fn_args = fn_info.get("arguments", "{}")
            logger.info("[%s] Tool call -> %s(%s)", chat_name, fn_name, fn_args[:100])
            if fn_name == "send_meme":
                try:
                    req_file = (json.loads(fn_args) or {}).get("file", "")
                except Exception:
                    req_file = ""
                resolved = _resolve_meme_filename(str(req_file))
                if resolved and not chosen_meme:
                    chosen_meme = resolved
                    result_str = f"已排队附带表情包 {resolved}，请直接输出最终简短文字回复（不要再提文件名或标签）。"
                elif chosen_meme:
                    result_str = f"本轮已选定表情包 {chosen_meme}，每轮最多 1 张，请直接输出文字回复。"
                else:
                    result_str = "表情包文件名无效，请忽略并直接输出文字回复。"
            else:
                result_str = _execute_tool(chat_name, fn_name, fn_args, image_paths=image_paths)
            working_msgs.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": result_str[:3500],
            })
    return None


_YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?[^\s<>\"']*?\bv=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)


def _extract_youtube_urls(text: str, limit: int = 2) -> List[str]:
    """提取消息中的 YouTube 视频链接并归一化为标准 watch URL（去重，最多 limit 条）。"""
    if not text:
        return []
    seen: List[str] = []
    for m in _YOUTUBE_URL_RE.finditer(text):
        url = f"https://www.youtube.com/watch?v={m.group(1)}"
        if url not in seen:
            seen.append(url)
            if len(seen) >= limit:
                break
    return seen


def _attach_youtube_video_parts(messages: List[Dict]) -> Tuple[List[Dict], bool]:
    """为发往 Gemini 的最后一条用户消息附加原生 video_url 块（不修改原始 messages 与记忆池）。"""
    if not messages:
        return messages, False
    last = messages[-1]
    if last.get("role") != "user":
        return messages, False
    content = last.get("content")
    if isinstance(content, str):
        yt_urls = _extract_youtube_urls(content)
        if not yt_urls:
            return messages, False
        new_blocks: List[Dict] = [{"type": "video_url", "video_url": {"url": u}} for u in yt_urls]
        new_blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        joined_txt = "\n".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
        yt_urls = _extract_youtube_urls(joined_txt)
        if not yt_urls:
            return messages, False
        new_blocks = [{"type": "video_url", "video_url": {"url": u}} for u in yt_urls] + list(content)
    else:
        return messages, False

    out = list(messages)
    out[-1] = {**last, "content": new_blocks}
    return out, True


def _post_chat_with_tools(chat_name: str, messages: List[Dict], temperature: float = 0.7, image_paths: Optional[List[Path]] = None) -> str:
    active_tools = list(TOOLS_SCHEMA)
    meme_tool = _build_send_meme_tool(chat_name)
    if meme_tool:
        active_tools.append(meme_tool)

    if GEMINI_PRIMARY_ENABLED and _is_gemini_available():
        std_tools = [t for t in active_tools if t.get("type") == "function" and (t.get("function") or {}).get("name") != "ask_gemini"]
        gemini_msgs, has_yt = _attach_youtube_video_parts(messages)
        gemini_read_timeout = 55 if has_yt else 30
        if has_yt:
            logger.info("[%s] Attached native YouTube video_url for Gemini-%d", chat_name, GEMINI_PRIMARY_PORT)
        try:
            ans = _post_chat_endpoint(
                chat_name=chat_name,
                api_url=GEMINI_PRIMARY_URL,
                api_key=GEMINI_PRIMARY_API_KEY,
                model_name=GEMINI_PRIMARY_MODEL,
                messages=gemini_msgs,
                tools_schema=std_tools,
                temperature=temperature,
                image_paths=image_paths,
                req_timeout=(2.5, gemini_read_timeout),
            )
            if ans:
                logger.info("[%s] Answered via Gemini-%d (%s)", chat_name, GEMINI_PRIMARY_PORT, GEMINI_PRIMARY_MODEL)
                return ans
            _mark_gemini_unhealthy("empty or error response")
        except Exception as e:
            _mark_gemini_unhealthy(str(e))

    ans = _post_chat_endpoint(
        chat_name=chat_name,
        api_url=LLM_API_URL,
        api_key=LLM_API_KEY,
        model_name=LLM_MODEL,
        messages=messages,
        tools_schema=active_tools,
        temperature=temperature,
        image_paths=image_paths,
        req_timeout=35,
    )
    if ans is not None:
        return ans
    return "【服务异常】大模型返回异常，请稍后再试"


def call_llm(
    chat_name: str,
    user_prompt: str,
    image_path: Optional[Path] = None,
    image_paths: Optional[List[Path]] = None,
    sticky_followup: bool = False,
) -> str:
    history = get_or_create_session(chat_name)
    all_images: List[Path] = []
    if image_paths:
        all_images.extend([p for p in image_paths if p and p.exists()])
    elif image_path and image_path.exists():
        all_images.append(image_path)

    if LLM_API_URL:
        user_content = _encode_image_blocks(all_images, chat_name=chat_name)

        if user_prompt:
            has_vid = any(p.name.startswith("vid_") for p in all_images)
            prompt_text = (
                f"[系统提示：附带画面中包含微信视频预览（若为2x2拼图则是视频抽取的4个关键帧，若为单张图则是视频封面；"
                f"请直接结合画面内容回答，不要一上来就说“看不了视频”，若有声音或未覆盖片段再如实说明只看到了关键帧/封面）]\n{user_prompt}"
                if has_vid else user_prompt
            )
            user_content.append({"type": "text", "text": prompt_text})
        if not user_content:
            return ""

        final_user_msg = user_prompt if (len(user_content) == 1 and not all_images) else user_content
        sys_msg = _build_system_prompt(chat_name)
        if sticky_followup:
            sys_msg = {
                "role": "system",
                "content": (
                    sys_msg["content"]
                    + "\n【当前群聊粘性追问规则】：你刚在这个群里被 @ 过并正在参与对话。"
                    "如果这句（或这张图）是接着追问你、回应你或需要你接话，请正常回复；"
                    "如果明显是群友之间自己聊起来了、话题转向别人或不需要你再说话，请**只回复 `[SILENT]`**，不要多说一个字。"
                ),
            }
        messages = [sys_msg] + history + [{"role": "user", "content": final_user_msg}]

        t0 = time.time()
        try:
            raw_text = _post_chat_with_tools(chat_name, messages, temperature=LLM_TEMPERATURE, image_paths=all_images)
            cost = time.time() - t0
            if not raw_text:
                return ""
            if raw_text.startswith("【服务异常】"):
                return raw_text
            if sticky_followup and "[SILENT]" in raw_text.upper():
                logger.info("[%s] Sticky session yielded [SILENT], exiting follow-up window", chat_name)
                return ""

            clean_reply = clean_markdown_to_text(raw_text)
            reply_for_mem = _format_reply_for_memory(clean_reply) or clean_reply

            # 写入短期滑窗与本地 SQLite 长期记忆
            img_tag = f"[附带 {len(all_images)} 张图片]" if len(all_images) > 1 else "[附带图片]"
            text_for_log = user_prompt if user_prompt else (f"[发送了 {len(all_images)} 张图片]" if len(all_images) > 1 else "[发送了一张图片]")
            if all_images and user_prompt:
                text_for_log = f"{img_tag} {user_prompt}"
            memory_store.append_message(chat_name, "user", text_for_log)
            memory_store.append_message(chat_name, "assistant", reply_for_mem)
            memory_store.maybe_summarize_async(chat_name, _summarize_history)

            # 短期滑窗原生保留最近几轮图片/视频预览（超出上限的旧图自动降级为纯文本占位）
            with _memory_lock:
                cur_hist = memory_pool.setdefault(chat_name, {"history": [], "last_time": time.time()})["history"]
                cur_hist.append({"role": "user", "content": final_user_msg})
                cur_hist.append({"role": "assistant", "content": reply_for_mem})
                _trim_history_images(cur_hist)
                if len(cur_hist) > MAX_HISTORY_TURNS * 2:
                    memory_pool[chat_name]["history"] = cur_hist[-MAX_HISTORY_TURNS * 2:]
                mem_turns = len(memory_pool[chat_name]["history"]) // 2

            logger.info(
                "[%s] LLM generation succeeded (duration: %.2fs, memory: %d/%d)",
                chat_name, cost, mem_turns, MAX_HISTORY_TURNS
            )
            return clean_reply
        except Exception as e:
            logger.error("[%s] LLM request exception: %s", chat_name, e)
            return "大模型连接超时，请稍后再试。"

    logger.error("No LLM configuration found in .env")
    return "【系统提示】尚未配置大模型 API，请检查 .env 文件。"


def maybe_proactive_reply(chat_name: str, image_paths: Optional[List[Path]] = None) -> str:
    """
    克制型真人水群判定：阅读最近群聊流水（含最近图片/表情包），自行判断是否值得自然插一句或顺带发表情包。
    不值得插嘴时返回空字符串。
    """
    if not LLM_API_URL or not LLM_API_KEY:
        return ""

    recent = memory_store.get_recent_messages(chat_name, limit=10)
    if len(recent) < 2:
        return ""

    lines = []
    for role, sender, content, _ in recent:
        who = "我(机器人)" if role == "assistant" else (sender or "群友")
        lines.append(f"{who}: {content[:140]}")
    transcript = "\n".join(lines)

    long_summary = memory_store.get_summary(chat_name)
    summary_hint = f"\n【群长期背景】：{long_summary}\n" if long_summary else ""
    meme_block = _build_meme_block(
        chat_name,
        extra_rule=(
            "发图规则：默认只发纯文字，不要每次插话都配图。仅在群友发图或斗图特别适合接梗时偶尔调用 `send_meme(file)` 工具附带 1 张"
            "（优先可爱猫猫、真猫柴犬与Q版表情：`my_*`、`nacho_*`、`tudou_*`、`theresa_*`、`kisa_*`、`shiba_*`、`fumo_*`、`kokomi_*`；"
            "非常熟的朋友明显玩梗吐槽时才偶尔用 `heli_*`），不要在正文里写 `[表情:...]`。"
        ),
    )

    is_family_chat = _is_family_chat(chat_name)
    proactive_persona = (
        "你是一个在家庭群里温和接地气、懂分寸的群成员。"
        if is_family_chat
        else "你是一个在亲友小群里潜水的软萌小宠物性格群友（软乎乎、机灵、轻柔俏皮、接地气，绝不硬塞「喵~/呜哇~」等尬词，绝不说客服套话）。"
    )
    sys_msg = {
        "role": "system",
        "content": (
            f"{proactive_persona}\n"
            "现在群里没人 @ 你。请你阅读最近几句聊天记录（以及群友刚发的图片/表情包），自己判断要不要顺便冒泡接一句。\n"
            "铁律：\n"
            "1. 如果话题平淡、别人正在严肃私聊、你插不上嘴或没必要刷存在感，请**只回复 `[SILENT]`** 三个字+括号，不要多说一个字；\n"
            "2. 当你有好玩的吐槽、神补刀、或者群友在发图/斗图适合跟着捧场接梗时，自然发一句 **10~45 字** 的短回复"
            + ("（默认纯文字；特别贴切接梗时才偶尔调用 `send_meme` 附带 1 张表情包）；\n" if meme_block else "；\n")
            + "3. 如果需要核实某个时事/事实才能接上梗，可以先调用联网搜索再决定。\n"
            f"{meme_block}"
            f"{summary_hint}"
        ),
    }
    prompt_text = f"以下是群里刚聊的几句话：\n{transcript}\n\n请决定保持 `[SILENT]` 还是自然冒泡一句："
    if image_paths:
        content_blocks = _encode_image_blocks(image_paths)
        content_blocks.append({"type": "text", "text": prompt_text})
        user_msg = {"role": "user", "content": content_blocks}
    else:
        user_msg = {"role": "user", "content": prompt_text}

    try:
        raw = _post_chat_with_tools(chat_name, [sys_msg, user_msg], temperature=0.8, image_paths=image_paths)
        if not raw or "[SILENT]" in raw.upper():
            return ""
        clean_reply = clean_markdown_to_text(raw)
        plain_text = MEME_TAG_RE.sub("", clean_reply).strip()
        has_meme = bool(MEME_TAG_RE.search(clean_reply))
        if (not plain_text and not has_meme) or len(plain_text) > 120:
            return ""

        reply_for_mem = _format_reply_for_memory(clean_reply) or "[发送了表情包]"
        memory_store.append_message(chat_name, "assistant", reply_for_mem)
        with _memory_lock:
            cur_hist = memory_pool.setdefault(chat_name, {"history": [], "last_time": time.time()})["history"]
            cur_hist.append({"role": "assistant", "content": reply_for_mem})
            if len(cur_hist) > MAX_HISTORY_TURNS * 2:
                memory_pool[chat_name]["history"] = cur_hist[-MAX_HISTORY_TURNS * 2:]

        logger.info("[%s] Proactive group interjection triggered: '%s'", chat_name, clean_reply)
        return clean_reply
    except Exception as e:
        logger.debug("[%s] Proactive check error: %s", chat_name, e)
        return ""


def get_deepseek_balance() -> Optional[Dict]:
    """查询 DeepSeek 账户当前余额（官方 /user/balance 接口）"""
    if not LLM_API_KEY or "deepseek.com" not in (LLM_API_URL or ""):
        return None
    try:
        resp = _direct_request(
            "GET",
            "https://api.deepseek.com/user/balance",
            headers={"Authorization": f"Bearer {LLM_API_KEY}"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning("DeepSeek balance query failed (%d): %s", resp.status_code, resp.text[:160])
            return None
        data = resp.json()
        infos = data.get("balance_infos") or []
        chosen = next((i for i in infos if i.get("currency") == "CNY"), infos[0] if infos else None)
        if not chosen:
            return None
        return {
            "is_available": bool(data.get("is_available", True)),
            "currency": str(chosen.get("currency") or "CNY"),
            "total_balance": float(chosen.get("total_balance") or 0.0),
            "granted_balance": float(chosen.get("granted_balance") or 0.0),
            "topped_up_balance": float(chosen.get("topped_up_balance") or 0.0),
        }
    except Exception as e:
        logger.warning("DeepSeek balance check error: %s", e)
        return None
