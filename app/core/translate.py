# -*- coding: utf-8 -*-
"""推文自动翻译引擎链（目标恒为简体中文）：
1. LLM（Pollinations 免费 OpenAI 兼容接口）——质量最好，保留语气
2. Google 免费端点多 client 轮换（gtx 429 时自动切 dict-chrome-ex）——快
3. MyMemory 兜底——按字符粗判源语种，杜绝 auto|zh-CN 非法报错

任何一环成功即返回；全链失败才返回空串。带 24h 内存缓存。
关键修复（2026-11-24）：
- mymemory 原先 langpair=auto|zh-CN 会被服务端拒绝（'AUTO' IS AN INVALID SOURCE LANGUAGE），
  导致兜底永远失效 → 改为 _guess_src_lang 粗判 ja/ko/en/zh。
- _google 原先只有 gtx client，被限流 429 就整环失败 → 轮换多个 client。
"""
import logging
import re
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"}

_cache: dict = {}          # text -> 译文
_CACHE_TTL = 24 * 3600
_cache_ts: dict = {}       # text -> 缓存时间
_TIMEOUT = 25

_PROMPT = (
    "你是推文翻译器。把下面的社交媒体帖子翻译成简体中文："
    "保留原文语气（吐槽/玩梗/感叹等）、颜文字和 emoji；"
    "人名/专有名词保留常用译名或原文；不要解释，不要加引号，只输出译文。\n\n"
)


def _looks_foreign(text: str) -> bool:
    """粗判是否需要翻译：含日文假名/谚文，或非 CJK 字母占比高"""
    if not text or len(text) < 2:
        return False
    if re.search(r"[\u3040-\u30ff\uac00-\ud7af]", text):
        return True
    # 统计拉丁字母占比（排除 URL、@提及、话题标签）
    stripped = re.sub(r"https?://\S+|@\w+|#\w+", "", text)
    letters = len(re.findall(r"[A-Za-z]", stripped))
    return letters >= max(8, int(len(stripped) * 0.5)) and not re.search(r"[\u4e00-\u9fff]", stripped)


def _guess_src_lang(text: str) -> str:
    """按字符粗判源语种，返回 MyMemory 可用的 2 字母代码（杜绝 auto 非法值）"""
    if re.search(r"[\u3040-\u30ff]", text):        # 日文假名
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):        # 韩文谚文
        return "ko"
    if re.search(r"[\u0400-\u04ff]", text):        # 西里尔
        return "ru"
    if re.search(r"[\u4e00-\u9fff]", text):        # 已含汉字
        return "zh-CN"
    return "en"                                    # 其余（拉丁等）按英文处理


def _llm(text: str) -> str:
    """Pollinations 免费 LLM（OpenAI 兼容），翻译质量最好"""
    last_err = None
    for attempt in range(2):
        try:
            r = requests.post(
                "https://text.pollinations.ai/openai",
                json={"model": "openai", "referrer": "twitter2qq",
                      "messages": [{"role": "user", "content": _PROMPT + text}]},
                headers=UA, timeout=60,
            )
            if r.status_code == 200:
                break
            last_err = f"HTTP {r.status_code}"
            time.sleep(2)
        except Exception as e:
            last_err = str(e)[:120]
            time.sleep(2)
    else:
        raise RuntimeError(last_err or "LLM 不可用")
    data = r.json()
    out = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    out = re.sub(r"<think>.*?</think>", "", out or "", flags=re.S).strip()
    # 截掉模型偶尔包裹的引号/说明
    if out and len(out) < len(text) * 4:
        return out
    raise RuntimeError("LLM 响应异常")


def _google(text: str) -> str:
    """Google 免费端点，多 client 轮换：gtx 被 429 时切 dict-chrome-ex/chrome"""
    last_err = None
    for client in ("gtx", "dict-chrome-ex", "chrome"):
        try:
            r = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": client, "sl": "auto", "tl": "zh-CN", "dt": "t", "q": text},
                headers=UA, timeout=_TIMEOUT,
            )
            if r.status_code != 200:
                last_err = f"{client} HTTP {r.status_code}"
                continue
            segs = r.json()[0] or []
            out = "".join(s[0] for s in segs if s and s[0])
            if out.strip():
                return out
            last_err = f"{client} 空结果"
        except Exception as e:
            last_err = f"{client} {str(e)[:80]}"
    raise RuntimeError(last_err or "Google 全 client 失败")


def _mymemory(text: str, src: str = "") -> str:
    """MyMemory 兜底（500 字符/次，分段）；src 必须是合法 2 字母或 zh-CN，不能是 auto"""
    src = (src or _guess_src_lang(text)).strip()
    if src.lower() == "auto":
        src = _guess_src_lang(text)
    pair = f"{src}|zh-CN"
    out = []
    for chunk in re.findall(r".{1,480}(?:\s|$)", text, re.S):
        chunk = chunk.strip()
        if not chunk:
            continue
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": chunk, "langpair": pair}, headers=UA, timeout=_TIMEOUT,
        )
        r.raise_for_status()
        out.append((r.json().get("responseData") or {}).get("translatedText", ""))
    return "\n".join(x for x in out if x)


_ENGINES = {"llm": _llm, "google": _google}


def translate(text: str, target: str = "zh-CN", engine: str = "llm") -> str:
    """翻译推文文本为简体中文；全链失败返回空串（调用方自行决定是否附加）"""
    text = (text or "").strip()
    if not text:
        return ""
    hit = _cache.get(text)
    if hit and time.time() - _cache_ts.get(text, 0) < _CACHE_TTL:
        return hit
    result = ""
    # 引擎链：首选引擎 → 其余引擎 → MyMemory（源语种已修正）
    chain = []
    primary = _ENGINES.get(engine, _llm)
    chain.append(primary)
    chain += [e for e in (_llm, _google) if e is not primary]
    for fn in chain:
        try:
            result = fn(text)
            if result and result.strip() and result.strip() != text:
                break
            result = ""
        except Exception as e:
            logging.warning("%s 翻译失败: %s", fn.__name__, str(e)[:120])
    if not result:
        try:
            result = _mymemory(text, _guess_src_lang(text))
        except Exception as e2:
            logging.warning("MyMemory 翻译也失败: %s", str(e2)[:120])
    result = (result or "").strip()
    if result and result != text:
        _cache[text], _cache_ts[text] = result, time.time()
        return result
    return ""


def translate_for_push(text: str, engine: str = "llm") -> str:
    """推送用：需要翻译则返回「原文\\n\\n🌐 翻译：译文」格式，否则返回原文"""
    if not _looks_foreign(text):
        return text
    zh = translate(text, engine=engine)
    if not zh:
        return text
    return f"{text}\n\n🌐 翻译：{zh}"
