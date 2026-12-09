# -*- coding: utf-8 -*-
"""
免 API Key 轻量联网工具 (Bing 中国区直连检索 + 网页正文提取)
"""
import html
import logging
import re
import requests

logger = logging.getLogger("wxbot.web")

_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def web_search(query: str, max_results: int = 5) -> str:
    """联网搜索实时信息（基于 cn.bing.com，国内直连零代理）"""
    q = (query or "").strip()
    if not q:
        return "搜索关键词为空。"

    try:
        resp = requests.get(
            "https://cn.bing.com/search",
            params={"q": q},
            headers=_MOBILE_HEADERS,
            timeout=8,
        )
        if resp.status_code != 200:
            return f"搜索请求失败（HTTP {resp.status_code}）。"

        blocks = re.findall(r'<li class="b_algo"[^>]*>([\s\S]*?)</li>', resp.text)
        if not blocks:
            return f"未搜索到关于「{q}」的网页结果。"

        results = []
        for idx, b in enumerate(blocks[:max_results], 1):
            m_a = re.search(r'<a[^>]*href="(https?://[^"]+)"[^>]*>([\s\S]*?)</a>', b)
            href = html.unescape(m_a.group(1)) if m_a else ""
            raw_text = re.sub(r"<[^>]+>", " ", html.unescape(b))
            clean_text = re.sub(r"\s+", " ", raw_text).strip()
            results.append(f"{idx}. {clean_text[:240]}\n   来源: {href}")

        logger.info("web_search('%s') returned %d results", q, len(results))
        return "\n".join(results)
    except Exception as e:
        logger.warning("web_search('%s') error: %s", q, e)
        return f"联网搜索出错: {e}"


def fetch_url(url: str, max_chars: int = 2500) -> str:
    """抓取指定网页的正文纯文本"""
    target = (url or "").strip()
    if not target.startswith(("http://", "https://")):
        return "无效的 URL。"

    try:
        resp = requests.get(target, headers=_MOBILE_HEADERS, timeout=8)
        resp.encoding = resp.apparent_encoding or "utf-8"
        raw = resp.text
        raw = re.sub(r"<(script|style|noscript|svg)[^>]*>[\s\S]*?</\1>", " ", raw, flags=re.IGNORECASE)
        title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw, flags=re.IGNORECASE)
        title = re.sub(r"\s+", " ", html.unescape(title_m.group(1))).strip() if title_m else ""
        text = re.sub(r"<[^>]+>", " ", html.unescape(raw))
        text = re.sub(r"\s+", " ", text).strip()
        logger.info("fetch_url('%s') ok (%d chars)", target[:60], len(text))
        header = f"标题: {title}\n" if title else ""
        return f"{header}{text[:max_chars]}"
    except Exception as e:
        logger.warning("fetch_url('%s') error: %s", target[:60], e)
        return f"网页抓取失败: {e}"
