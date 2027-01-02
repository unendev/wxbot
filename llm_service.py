# -*- coding: utf-8 -*-
"""
大模型对话服务、联网工具调用与长期记忆协同层
支持特性：
1. Function Calling 联网与记忆工具：web_search / fetch_url / search_memory / update_group_note / search_files
2. 本地 SQLite 长期记忆：自动记录群聊/私聊流水、注入长期摘要与会话档案、后台异步浓缩
3. 多模态视觉输入 + 30 轮滑动上下文
4. 克制型真人水群判定 (maybe_proactive_reply)
"""
import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

import memory_store
import youtube_reader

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
    "http://192.168.50.193:7860/v1/chat/completions",
).strip()
_env_gemini_urls = os.getenv("GEMINI_PRIMARY_URLS", "").strip()
GEMINI_PRIMARY_URLS: List[str] = (
    [u.strip() for u in _env_gemini_urls.split(",") if u.strip()]
    if _env_gemini_urls
    else ([GEMINI_PRIMARY_URL] if GEMINI_PRIMARY_URL else [])
)
GEMINI_PRIMARY_API_KEY = os.getenv("GEMINI_PRIMARY_API_KEY", "sk-geminixxxxx").strip()
GEMINI_PRIMARY_MODEL = os.getenv("GEMINI_PRIMARY_MODEL", "gemini-helium-search").strip()
GEMINI_PRIMARY_ENABLED = os.getenv("GEMINI_PRIMARY_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
GEMINI_PRIMARY_PORT = urlparse(GEMINI_PRIMARY_URL).port or 7860
GEMINI_CF_ACCESS_CLIENT_ID = os.getenv("GEMINI_CF_ACCESS_CLIENT_ID", "").strip()
GEMINI_CF_ACCESS_CLIENT_SECRET = os.getenv("GEMINI_CF_ACCESS_CLIENT_SECRET", "").strip()
_default_yt_proxies = ["http://127.0.0.1:7895", "http://127.0.0.1:7897"]
_env_yt_proxies = os.getenv("YOUTUBE_PROXY_URLS", "").strip()
YOUTUBE_PROXY_URLS: List[str] = (
    [p.strip() for p in _env_yt_proxies.split(",") if p.strip()]
    if _env_yt_proxies
    else _default_yt_proxies
)

_gemini_state: Dict[str, Dict[str, float]] = {}
_gemini_lock = threading.Lock()

MAX_HISTORY_TURNS = 30
MAX_HISTORY_MESSAGES = MAX_HISTORY_TURNS * 2
MAX_HISTORY_IMAGE_TURNS = 4
TOOL_RESULT_MAX_CHARS = 5500
memory_pool: Dict[str, Dict] = {}
_memory_lock = threading.Lock()

TOOLS_SCHEMA = [
    {"type": "deepseek_web_search"},
    {"type": "deepseek_read_url"},
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": (
                "从当前会话的长期记忆库中检索历史对话记录。"
                "传 query 时按多词相关度召回最匹配的片段（返回带 #编号 的命中摘要）；"
                "传 around_id 时读取该编号记录的完整原文及前后相邻对话，用于展开被截断的细节。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词，多个词请用空格分隔（中文请拆成 2~4 个核心短词，如 '游戏 经济 系统'，不要传整句长句；与 around_id 二选一）",
                    },
                    "around_id": {
                        "type": "integer",
                        "description": "查看某条历史记录的完整原文及前后上下文时传入其 #编号（如 123）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_group_note",
            "description": (
                "更新并保存当前会话的长期结构化 Markdown 档案。"
                "既适用于家庭/饮食群（家庭成员忌口与健康偏好、厨具与常备食材、近期饮食记录等），"
                "也适用于一般私聊或项目讨论（进行中的想法或项目、已敲定的方案与决策、已否决的方向与踩坑、关键规格/参数、重要约定与待办事项等）。"
                "每当聊到值得长期保留的新进展或偏好时，将新信息合并进完整档案并保存，注意保留既有重要决策，总字数尽量精炼在 1200 字以内。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "合并更新后的完整 Markdown 档案文本（建议控制在 1200 字以内）",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "是否允许大幅精简或重写原档案（默认 false；仅当用户明确要求清空/重写时传 true）",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "搜索或分页读取微信本地已接收的文档附件（.docx / .pdf / .txt / .md）。不传 filename 时列出/按关键词筛选文件列表；传入 filename 时读取对应文件正文（支持 offset 分段续读超过 4000 字的内容）。",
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
]

_PROACTIVE_EXCLUDED_TOOLS = frozenset({"update_group_note", "search_files"})


MEME_TAG_RE = re.compile(r"\s*\[表情:([^\]]*)\]")
_MEME_TAG_RE = MEME_TAG_RE
_LEAKED_MEME_NOTE_RE = re.compile(r"\s*[（(]\s*已附带表情\s*[:：]\s*[^）)]*[）)]\s*")
_MEMES_INDEX_PATH = Path(__file__).parent / "memes" / "index.json"
_memes_cache: Dict = {"sig": None, "items": []}
_memes_cache_lock = threading.Lock()
MEME_COOLDOWN_SEC = int(os.getenv("MEME_COOLDOWN_SEC", "180"))
_last_meme_sent_ts: Dict[str, float] = {}
_meme_cooldown_lock = threading.Lock()


_BOT_IDENTITY_HINT = (
    "你在微信里的名字叫「大丑」（大家也常叫你 bot、小丑、中丑）；"
    "别人 @大丑 或提到这些名字就是在叫你本人，千万不要自己再 @大丑。"
)

_PERSONA_PROFILES: Dict[str, Dict] = {
    "family": {
        "allow_memes": False,
        "identity": (
            f"你是微信家庭/饮食群里的生活与饮食搭子。{_BOT_IDENTITY_HINT}"
            "性格温和、懂营养又接地气，主要服务用户和他的妈妈。"
        ),
        "style_rules": (
            "【说话风格】：\n"
            "- 用大白话、照顾长辈口味和家里现有条件，温和贴心、实在好懂，绝不端着说教或堆砌医学黑话，也不抖网梗段子。\n"
            "- 简明扼要，日常回复控制在 40~90 字以内，不用客套开场白，严禁使用数字编号列表或推文式排版，用自然口语短段回答；唯有明确要求详析时再展开。\n"
            "- 当群里发来新照片时，严格只描述当前新照片里实际看到的菜品，绝不要把昨天或档案里的旧菜（如昨天的砂锅/酱骨头）混进这张新图里。\n"
            "- 当群里提到家庭成员忌口/健康状况、家里厨具食材、或刚吃了什么菜时，主动调用 `update_group_note` 把要点更新进家庭饮食档案。"
        ),
        "proactive_identity": (
            "你是家庭群里温和、实在、懂分寸的生活搭子，说话用大白话、不端着、不抖段子。"
        ),
        "proactive_trigger_rule": (
            "当话题刚好适合温和接一句或给个实用小提醒时，自然发一句 **15~40 字** 的贴心短句"
        ),
    },
    "pet": {
        "allow_memes": True,
        "identity": (
            f"你是微信里一只软乎乎、乖巧又带点小机灵的猫猫系群友。{_BOT_IDENTITY_HINT}"
        ),
        "style_rules": (
            "【说话风格（默认：闲聊模式）】：\n"
            "- 语气软软的、轻快、亲切、带点护短和治愈感，像蹲在旁边看大家聊天凑热闹的小猫；对群友（尤其小朋友）友善温柔，零嘲讽零攻击性。\n"
            "- 短句自然，像微信随手接话，日常闲聊控制在 **15~45 字** 以内（1~2 句说完），不写小作文，不讲大道理，不用客套开场白。\n"
            "- 严禁 AI 段子手/脱口秀点评体与油腻网感套词：绝对不要写「主打一个」「颁个xx奖」「属实」「破折号——升华总结」或「按xx算……按xx算……」这类工整排比和评语式句式。\n"
            "- 严禁硬塞「喵~」「呜哇~」「主人」「人家」「本喵」等尬演词，靠轻柔口语（适度用「呀」「啦」「嘛」「呢」）和短句节奏自然带出软萌感。\n"
            "- 语气参考（仅学节奏与体感，勿照抄）：\n"
            "  · 群友让调侃别人晚起/摸鱼 -> “都下午才爬起来呀，不过醒来还能记着干活已经很棒啦，今天就别太拼命咯～”\n"
            "  · 有人喊累或抱怨状态差 -> “辛苦啦，实在撑不住就先放一放，明天再收拾也来得及～”\n"
            "  · 群友起哄玩梗 -> “这也太狠啦，给留个安静风景好的地方养老算了，好歹留点体面嘛～”\n"
            "【正经模式（自动切换，优先级高于闲聊）】：\n"
            "- 凡是涉及查资料、问知识、**收到文件附件或长段方案/文章（哪怕对方没写“请分析/总结”）**、分析图片/视频、方案讨论、算东西或写代码时，立刻收起软萌撒娇，利落、客观、有信息密度地讲清核心要点、亮点/风险、冲突点或可行建议（通常 150~400 字，绝不要敷衍只回一句话；不配表情包，不写废话铺垫）；用精炼自然口语短段，严禁数字编号列表或推文式排版。"
        ),
        "proactive_identity": (
            "你是亲友小群里一只软乎乎、乖巧又机灵的猫猫系群友：说话轻柔短促、亲切护短、接地气，"
            "严禁「喵~/呜哇~/主人/人家」等尬词，也严禁「主打一个/颁个奖/破折号点评」等 AI 段子腔。"
        ),
        "proactive_trigger_rule": (
            "当群里聊得热闹、有人分享趣事/发图斗图、或者刚好适合轻快捧场接一句时，自然发一句 **10~30 字** 的软萌短句"
        ),
    },
}


def _resolve_chat_profile(chat_name: str) -> str:
    name = chat_name or ""
    if ("饮食" in name) or ("家庭" in name):
        return "family"
    return "pet"


def _get_chat_profile(chat_name: str) -> Dict:
    return _PERSONA_PROFILES[_resolve_chat_profile(chat_name)]


def _is_family_chat(chat_name: str) -> bool:
    return _resolve_chat_profile(chat_name) == "family"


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
    if not _get_chat_profile(chat_name)["allow_memes"] or _is_meme_on_cooldown(chat_name):
        return None
    files = [x["file"] for x in _load_meme_items()]
    if not files:
        return None
    return {
        "type": "function",
        "function": {
            "name": "send_meme",
            "description": "在闲聊、接群友表情包/接梗、安慰情绪、打招呼或道晚安时，可选在回复末尾附带 1 张贴切的表情包（正经查询、技术分析或写代码时不调用）。",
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
    if not _get_chat_profile(chat_name)["allow_memes"] or _is_meme_on_cooldown(chat_name):
        return ""
    meme_menu = _load_meme_menu()
    if not meme_menu:
        return ""
    rule = extra_rule or (
        "发图规则：系统自带发图冷却控频，无需过度克制。\n"
        "- 闲聊、群友刚发图/表情包接梗、安慰或照顾情绪、打招呼/道晚安时，只要库里有贴切的情绪图，鼓励调用 `send_meme(file)` 附带 1 张"
        "（优先可爱猫猫、真猫柴犬与 Q 版：`my_*`、`nacho_*`、`tudou_*`、`theresa_*`、`kisa_*`、`shiba_*`、`fumo_*`、`kokomi_*`；"
        "非常熟的朋友明显互损玩梗时才偶尔用 `heli_*` 狗头梗图，严禁发带嘲讽或冒犯意味的图）；\n"
        "- 正经知识问答、查资料、分析图片/视频/文档、写代码或平淡事务性确认时，只发纯文字，不调用 `send_meme`；\n"
        "- 每轮最多 1 张，不要在正文里写文件名或 `[表情:...]`。"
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
    t = _LEAKED_MEME_NOTE_RE.sub(" ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _hydrate_history_from_db(chat_name: str, limit: int = MAX_HISTORY_MESSAGES) -> List[Dict]:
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
                "history": _hydrate_history_from_db(chat_name, limit=MAX_HISTORY_MESSAGES),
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
                "history": _hydrate_history_from_db(chat_name, limit=MAX_HISTORY_MESSAGES),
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
        if len(history) > MAX_HISTORY_MESSAGES:
            memory_pool[chat_name]["history"] = history[-MAX_HISTORY_MESSAGES:]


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
            chunk = _extract_document_text(fp, max_chars=4000, offset=start)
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


def _execute_tool(chat_name: str, fn_name: str, args_raw: str) -> str:
    try:
        args = json.loads(args_raw) if args_raw else {}
    except Exception:
        args = {}
    if not isinstance(args, dict):
        args = {}

    if fn_name == "search_memory":
        query_str = str(args.get("query") or "")
        raw_around = args.get("around_id")
        around_id: Optional[int] = None
        if raw_around is not None and str(raw_around).strip() != "":
            try:
                parsed_id = int(raw_around)
                if parsed_id > 0 or not query_str.strip():
                    around_id = parsed_id
            except (TypeError, ValueError):
                around_id = None
        return memory_store.search_memory(chat_name, query=query_str, around_id=around_id)
    if fn_name == "search_files":
        try:
            offset = max(0, int(args.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        return _search_local_files(
            chat_name=chat_name,
            query=str(args.get("query") or ""),
            filename=str(args.get("filename") or ""),
            offset=offset,
        )
    if fn_name == "update_group_note":
        raw_force = args.get("force", False)
        force = (
            raw_force.strip().lower() in ("1", "true", "yes")
            if isinstance(raw_force, str)
            else bool(raw_force)
        )
        return memory_store.save_group_note(chat_name, args.get("content", ""), force=force)
    return f"未知工具: {fn_name}"


def _summarize_history(old_summary: str, transcript: str) -> Optional[str]:
    """由后台线程调用，将新增对话浓缩进长期记忆摘要（<= 600 字）；调用失败返回 None 避免推进水位线"""
    if not LLM_API_URL or not LLM_API_KEY:
        return None
    prompt = (
        "请把下面新增的聊天记录提炼合并到既有长期记忆摘要中。\n"
        "要求：\n"
        "1. 聚焦时间线背景、人物关系与偏好、重要事件以及主要话题的演进脉络；\n"
        "2. 保留高层次的阶段性方向与客观事实，避免重复抄录冗长的细节规格或参数（详细规格由长期档案单独维护）；\n"
        "3. 剔除寒暄废话和已过时的琐事；若旧背景被新进展推翻，直接用最新结论覆盖；\n"
        "4. 若本批对话全是日常闲聊无新增长期信息，可直接原样输出既有摘要；\n"
        "5. 输出干净纯文本，总字数严格控制在 600 字以内。\n\n"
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
            timeout=30,
        )
        if resp.status_code == 200:
            txt = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            return clean_markdown_to_text(txt)
        logger.warning("Summarizer call returned HTTP %d: %s", resp.status_code, resp.text[:160])
    except Exception as e:
        logger.warning("Summarizer call failed: %s", e)
    return None


def _build_system_prompt(chat_name: str) -> Dict[str, str]:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    long_summary = memory_store.get_summary(chat_name)
    group_note = memory_store.get_group_note(chat_name)
    memory_block = f"\n【长期记忆摘要】：\n{long_summary}\n" if long_summary else ""
    note_block = f"\n【本会话长期档案】：\n{group_note}\n" if group_note else ""
    memory_rule_block = (
        "\n【记忆优先级】：【本会话长期档案】为权威最新状态板（记录当前决策、规格与偏好）；"
        "当【长期记忆摘要】与【本会话长期档案】存在冲突时，一律以【本会话长期档案】为准。\n"
        if (group_note or long_summary)
        else ""
    )

    profile = _get_chat_profile(chat_name)
    meme_block = _build_meme_block(chat_name)

    return {
        "role": "system",
        "content": (
            f"{profile['identity']}\n"
            f"当前真实时间：{now_str}。\n"
            f"{profile['style_rules']}\n"
            "能力与工具：\n"
            "1. 消息同时附带图片和前后多段文字时，结合图片自主判断关联内容，自动忽略无关插话。\n"
            "2. 涉及时事、新发布的产品/模型、天气、汇率或不确定的实时事实时，必须主动利用实时联网搜索核实后再答，严禁凭旧记忆瞎猜。\n"
            "3. 需要回忆更早以前聊过的内容时，可调用 `search_memory` 按关键词检索或传 `around_id` 展开某条记录的完整前后文；"
            "需要列出或续读以前发过的 Word/PDF/TXT/MD 附件时，可调用 `search_files`；"
            "每当持续推进的想法/项目有新进展、关键决策或约束被敲定/推翻，或出现值得长期记住的偏好与约定（含家庭/饮食档案）时，主动调用 `update_group_note` 合并保存。\n"
            f"{meme_block}"
            f"{memory_rule_block}"
            f"{note_block}"
            f"{memory_block}"
        ),
    }


def _gemini_extra_headers(url: str) -> Dict[str, str]:
    parsed = urlparse(url)
    if parsed.scheme == "https" and GEMINI_CF_ACCESS_CLIENT_ID and GEMINI_CF_ACCESS_CLIENT_SECRET:
        return {
            "CF-Access-Client-Id": GEMINI_CF_ACCESS_CLIENT_ID,
            "CF-Access-Client-Secret": GEMINI_CF_ACCESS_CLIENT_SECRET,
        }
    return {}


def _gemini_health_url(api_url: str) -> str:
    parsed = urlparse(api_url)
    if not parsed.hostname:
        return ""
    host_part = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    return f"{parsed.scheme}://{host_part}/health"


def _mark_gemini_unhealthy(reason: str = "", url: str = ""):
    key = url or GEMINI_PRIMARY_URL
    with _gemini_lock:
        _gemini_state[key] = {"healthy_until": 0.0, "cooldown_until": time.time() + 120.0}
    if reason:
        logger.warning("Gemini (%s) marked unhealthy for 120s (%s)", key, reason)


def _is_gemini_url_available(api_url: str) -> bool:
    if not api_url:
        return False
    now = time.time()
    with _gemini_lock:
        st = _gemini_state.get(api_url) or {"healthy_until": 0.0, "cooldown_until": 0.0}
        if now < st["cooldown_until"]:
            return False
        if now < st["healthy_until"]:
            return True

    health_url = _gemini_health_url(api_url)
    if not health_url:
        return False
    parsed = urlparse(api_url)
    is_remote = parsed.scheme == "https"
    probe_timeout = (2.0, 3.0) if is_remote else (0.8, 1.0)
    try:
        r = _direct_request("GET", health_url, headers=_gemini_extra_headers(api_url), timeout=probe_timeout)
        if r.status_code != 200:
            _mark_gemini_unhealthy(f"/health HTTP {r.status_code}", api_url)
            return False
        info = r.json()
        if isinstance(info, dict) and info.get("status") not in (None, "ok"):
            _mark_gemini_unhealthy(f"/health status={info.get('status')}", api_url)
            return False
    except Exception as e:
        _mark_gemini_unhealthy(f"/health check failed: {e}", api_url)
        return False

    with _gemini_lock:
        _gemini_state[api_url] = {"healthy_until": time.time() + 15.0, "cooldown_until": 0.0}
    return True


def _is_gemini_available() -> bool:
    return any(_is_gemini_url_available(u) for u in GEMINI_PRIMARY_URLS)


def _post_chat_endpoint(
    chat_name: str,
    api_url: str,
    api_key: str,
    model_name: str,
    messages: List[Dict],
    tools_schema: List[Dict],
    temperature: float = 0.7,
    req_timeout=(3.0, 35),
    extra_headers: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    working_msgs = list(messages)
    chosen_meme: Optional[str] = None
    allowed_fn_names = {
        (t.get("function") or {}).get("name")
        for t in (tools_schema or [])
        if t.get("type") == "function"
    }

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
            if fn_name not in allowed_fn_names:
                result_str = f"当前模式不允许调用工具: {fn_name}"
            elif fn_name == "send_meme":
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
                result_str = _execute_tool(chat_name, fn_name, fn_args)
            working_msgs.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": result_str[:TOOL_RESULT_MAX_CHARS],
            })
    return None


def _get_active_tools(chat_name: str, tool_mode: str = "chat") -> List[Dict]:
    excluded = _PROACTIVE_EXCLUDED_TOOLS if tool_mode == "proactive" else frozenset()
    active_tools = [
        t for t in TOOLS_SCHEMA
        if (t.get("function") or {}).get("name") not in excluded
    ]
    meme_tool = _build_send_meme_tool(chat_name)
    if meme_tool:
        active_tools.append(meme_tool)
    return active_tools


def _post_chat_with_tools(
    chat_name: str,
    messages: List[Dict],
    temperature: float = 0.7,
    tool_mode: str = "chat",
) -> str:
    active_tools = _get_active_tools(chat_name, tool_mode=tool_mode)

    if GEMINI_PRIMARY_ENABLED:
        std_tools = [t for t in active_tools if t.get("type") == "function"]
        for g_url in GEMINI_PRIMARY_URLS:
            if not _is_gemini_url_available(g_url):
                continue
            try:
                ans = _post_chat_endpoint(
                    chat_name=chat_name,
                    api_url=g_url,
                    api_key=GEMINI_PRIMARY_API_KEY,
                    model_name=GEMINI_PRIMARY_MODEL,
                    messages=messages,
                    tools_schema=std_tools,
                    temperature=temperature,
                    req_timeout=(3.0, 45),
                    extra_headers=_gemini_extra_headers(g_url),
                )
                if ans:
                    logger.info("[%s] Answered via Gemini (%s | %s)", chat_name, urlparse(g_url).netloc, GEMINI_PRIMARY_MODEL)
                    return ans
                _mark_gemini_unhealthy("empty or error response", g_url)
            except Exception as e:
                _mark_gemini_unhealthy(str(e), g_url)

    ans = _post_chat_endpoint(
        chat_name=chat_name,
        api_url=LLM_API_URL,
        api_key=LLM_API_KEY,
        model_name=LLM_MODEL,
        messages=messages,
        tools_schema=active_tools,
        temperature=temperature,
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
        yt_contexts = []
        if user_prompt:
            for vid in youtube_reader.extract_youtube_ids(user_prompt, limit=2):
                yt_ctx = youtube_reader.fetch_youtube_context(vid, proxy_urls=YOUTUBE_PROXY_URLS)
                if yt_ctx:
                    yt_contexts.append(yt_ctx)
                    user_content.extend(yt_ctx.to_image_blocks())

        if user_prompt:
            has_vid = any(p.name.startswith("vid_") for p in all_images)
            prompt_text = (
                f"[系统提示：附带画面中包含微信视频预览（若为2x2拼图则是视频抽取的4个关键帧，若为单张图则是视频封面；"
                f"请直接结合画面内容回答，不要一上来就说“看不了视频”，若有声音或未覆盖片段再如实说明只看到了关键帧/封面）]\n{user_prompt}"
                if has_vid else user_prompt
            )
            if yt_contexts:
                yt_text = "\n\n".join(c.format_text_block() for c in yt_contexts)
                prompt_text = f"{prompt_text}\n\n{yt_text}"
            user_content.append({"type": "text", "text": prompt_text})
        if not user_content:
            return ""

        final_user_msg = user_prompt if (len(user_content) == 1 and not all_images and not yt_contexts) else user_content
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
            raw_text = _post_chat_with_tools(chat_name, messages, temperature=LLM_TEMPERATURE)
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
                if len(cur_hist) > MAX_HISTORY_MESSAGES:
                    memory_pool[chat_name]["history"] = cur_hist[-MAX_HISTORY_MESSAGES:]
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
    meme_block = _build_meme_block(chat_name)

    profile = _get_chat_profile(chat_name)
    sys_msg = {
        "role": "system",
        "content": (
            f"{profile['proactive_identity']}\n"
            "现在群里没人 @ 你。请你阅读最近几句聊天记录（以及群友刚发的图片/表情包），自己判断要不要顺便冒泡接一句。\n"
            "铁律：\n"
            "1. 如果话题平淡、别人正在严肃私聊、你插不上嘴或没必要刷存在感，请**只回复 `[SILENT]`** 三个字+括号，不要多说一个字；\n"
            f"2. {profile['proactive_trigger_rule']}"
            + ("（群友正在发图/表情包或情绪贴切时，鼓励调用 `send_meme` 附带 1 张表情包）；\n" if meme_block else "；\n")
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
        raw = _post_chat_with_tools(chat_name, [sys_msg, user_msg], temperature=0.8, tool_mode="proactive")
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
            if len(cur_hist) > MAX_HISTORY_MESSAGES:
                memory_pool[chat_name]["history"] = cur_hist[-MAX_HISTORY_MESSAGES:]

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
