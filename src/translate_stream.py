#!/usr/bin/env python3
"""实时翻译消费者（增量翻译 + 命中式术语注入）。

架构：
  主线程读 events.jsonl → classify_update() 判定增量模式 → 翻译 → 输出
  partial 模式：后台翻译线程异步处理，不阻塞主线程

增量模式：
  append_only     — 新文本只是旧文本的尾巴，只翻增量
  small_rewrite_tail — 前面一致，尾部小改写，翻增量
  reset_full      — 差异太大，整段重翻

用法：
  python3 src/translate_stream.py \
    --events runs/smoke5min/events.jsonl \
    --out-dir runs/smoke5min \
    --mode partial
"""

import argparse
import json
import os
import sys
import threading
import time
import datetime
from queue import Queue, Empty

from translator_hy_mt2 import (
    HyMT2Translator, classify_update, detect_language, detect_glossary_hits,
    set_scene_context, _strip_prompt_leak,
)
from languages import normalize_target_language, TargetLanguage
from config import ABBREV_BEFORE_DOT


# ── 共享文件 I/O ─────────────────────────────────────────────────────────────
# lang_config.json 是 macui 设置界面和 Python 后端**共享**的文件。
# 写盘要保证原子性（写临时文件 → fsync → 原子替换），避免 macui 端读到
# 半写状态。也避免后端崩溃留下 .tmp 临时文件（崩溃前如果只完成了第一步
# 就死了，原文件还在，临时文件残留但下次启动会被清掉）。

def _atomic_write_json(path: str, obj) -> None:
    """原子地把 obj 写成 JSON 到 path。

    流程：写 path + ".tmp" → flush + fsync → rename 替换原文件。
    如果原文件存在，rename 在同 inode 上原地完成（保持 macui 端
    文件监视器有效）；如果不存在则创建新文件。
    """
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ── 输出过滤 ────────────────────────────────────────────────────────────────────

_EXPLANATION_PATTERNS = [
    "here is the translation",
    "the translation is",
    "translated text",
    "翻译如下",
    "译文如下",
    "以下是翻译",
]

_CONTEXT_ECHO_PATTERNS = [
    "最近上下文",
    "最近的相关",
    "最近的情况",
    "最近的背景",
    "最近的热门",
    "仅供参考，不要重复",
    "仅供参考，请勿重复",
    "英文前文",
    "中文前文",
    "前文衔接",
]


def _is_explanation(text: str) -> bool:
    lower = text.strip().lower()
    if any(lower.startswith(p) for p in _EXPLANATION_PATTERNS):
        return True
    if any(p in text[:200] for p in _CONTEXT_ECHO_PATTERNS):
        return True
    return False


# ── 格式化 ──────────────────────────────────────────────────────────────────────

def _format_time(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"


def _bilingual_line(event: dict, zh_text: str) -> str:
    t_start = _format_time(event.get("audio_start_sec", 0))
    t_end = _format_time(event.get("audio_end_sec", 0))
    en = event.get("text", "").strip()
    return f"[{t_start} → {t_end}]  {en}\n  → {zh_text}\n"


def _source_key(event: dict) -> str:
    if isinstance(event.get("source_key"), str) and event["source_key"].startswith("asr-"):
        return event["source_key"]
    return f"{event['seg_start']}-{event['seg_end']}-{event.get('audio_end_sec', 0)}"


def resolve_target_lang(source_text: str, target_lang: str | None) -> str:
    """根据源文本和目标语言配置，解析出实际的 target_lang prompt_name。

    target_lang=None 或 "auto" 时自动检测：中文→English，其他→Simplified Chinese。
    否则使用用户指定的语言。
    """
    if target_lang is None or target_lang == "auto":
        src_lang = detect_language(source_text)
        return "English" if src_lang == "zh" else "Simplified Chinese"
    return target_lang


def _log_glossary_hits(translator, source_text: str, target_lang: str):
    """检测并打印词库命中，同时更新命中计数。"""
    glossary = getattr(translator, "glossary", {})
    if not glossary:
        return
    hits = detect_glossary_hits(source_text, glossary, target_lang)
    if hits:
        terms = ", ".join(f"{k}→{v}" for k, v in list(hits.items())[:6])
        print(f"[glossary] 命中 {len(hits)} 个术语: {terms}", flush=True)
        # 更新命中元数据（内存中，定期刷盘）
        _track_hits(translator.glossary_path, glossary, hits)


_glossary_hits_buffer: dict[str, int] = {}
_glossary_flush_counter = 0
GLOSSARY_FLUSH_INTERVAL = 50  # 每 50 次命中刷盘一次


def _track_hits(glossary_path: str | None, glossary: dict, hits: dict):
    """在内存中累计命中次数，定期写回 glossary.json。"""
    global _glossary_flush_counter
    for term in hits:
        zh = glossary.get("en2zh", {}).get(term, term)
        _glossary_hits_buffer[zh] = _glossary_hits_buffer.get(zh, 0) + 1
    _glossary_flush_counter += len(hits)
    if _glossary_flush_counter >= GLOSSARY_FLUSH_INTERVAL:
        _flush_glossary_meta(glossary_path)


def _flush_glossary_meta(glossary_path: str | None):
    """只累加磁盘上仍存在的永久词条，不能把临时词库覆盖回用户文件。"""
    global _glossary_flush_counter
    if not _glossary_hits_buffer:
        return
    try:
        if not glossary_path or not os.path.isfile(glossary_path):
            return
        with open(glossary_path, encoding="utf-8") as f:
            saved = json.load(f)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        changed = False
        for zh, count in _glossary_hits_buffer.items():
            if zh not in saved.get("zh2en", {}):
                continue
            item = saved.setdefault("_meta", {}).setdefault(zh, {"source": "unknown", "added": now})
            item["last_used"] = now
            item["hits"] = item.get("hits", 0) + count
            changed = True
        if changed:
            _atomic_write_json(glossary_path, saved)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"[glossary] 命中统计写入失败: {exc}", flush=True)
    finally:
        _glossary_hits_buffer.clear()
        _glossary_flush_counter = 0


# ── 增量翻译状态 ────────────────────────────────────────────────────────────────

class TranslationState:
    """维护增量翻译的源/目标缓冲区。"""

    def __init__(self, target_lang: str | None = None):
        self.last_source_text: str = ""
        self.last_translated_text: str = ""
        self.last_source_key: str = ""
        self.target_lang = target_lang  # None = auto

    def classify(self, new_source: str) -> dict:
        """判定 new_source 相对于 last_source_text 的更新模式。"""
        return classify_update(self.last_source_text, new_source)

    def translate_final(self, translator, new_source: str, update_info: dict,
                        event: dict, counts: dict) -> dict | None:
        """增量翻译一条 final 事件。返回输出事件 dict，或 None 表示跳过。"""
        mode = update_info["mode"]
        delta = update_info["delta_source_text"]
        t0 = time.monotonic()

        if mode == "reset_full":
            return self._do_full(translator, new_source, event, counts, t0, mode)

        if not delta:
            # 文本没变化，跳过
            return None

        return self._do_delta(translator, delta, event, counts, t0, mode, update_info)

    def _do_delta(self, translator, delta, event, counts, t0, mode, update_info):
        prev_src_tail = self.last_source_text[-40:] if self.last_source_text else ""
        prev_tgt_tail = self.last_translated_text[-20:] if self.last_translated_text else ""
        target_lang = resolve_target_lang(delta, self.target_lang)
        try:
            delta_zh, translate_ms, meta = translator.translate_delta(
                delta, prev_source_tail=prev_src_tail, prev_target_tail=prev_tgt_tail,
                target_lang=target_lang,
            )
        except Exception as exc:
            counts["errors"] += 1
            return self._error_event(event, delta, str(exc))

        if _is_explanation(delta_zh):
            # 增量输出异常 → fallback 全量重翻
            counts["fallbacks"] += 1
            return self._do_full(translator, event.get("text", ""), event, counts, t0, "reset_full",
                                 fallback_reason=f"bad_delta_output: {delta_zh[:40]}")

        if mode == "append_only":
            merged_zh = self.last_translated_text + delta_zh
        elif mode == "small_rewrite_tail":
            # 跨语言字符比例不稳定，用整段拼接（重翻 delta 部分，拼上前缀）
            merged_zh = self.last_translated_text + delta_zh
        else:
            merged_zh = delta_zh

        # 最终 prompt leak 兜底：translator.translate_delta 内部已
        # _strip_prompt_leak，但只剥 delta_zh 开头。我们再检查 merged_zh
        # 整体——如果包含 `_PROMPT_LABEL_LEAKS` 列表里的关键字（"只输出翻译结果"、
        # "请只输出翻译"等），整条 final drop，避免把翻译器自己的 prompt
        # 文本当字幕显示。
        cleaned_zh, leak_hit = _strip_prompt_leak(merged_zh)
        if leak_hit:
            with self.out_lock:
                key = _source_key(event)
                print(
                    f"\r\033[K[warn] drop leak final (delta) @ {key} "
                    f"src={event.get('text', '')[:50]!r}",
                    flush=True,
                )
            self.counts["leak_drops"] = self.counts.get("leak_drops", 0) + 1
            return None
        merged_zh = cleaned_zh

        self.last_source_text = event.get("text", "")
        self.last_translated_text = merged_zh
        self.last_source_key = _source_key(event)
        counts["translated"] += 1
        counts["deltas"] += 1

        return {
            "event_type": "translation_final",
            "source_key": _source_key(event),
            "source_update_mode": mode,
            "source_text": event.get("text", ""),
            "delta_source_text": delta,
            "translated_delta_text": delta_zh,
            "translated_full_text": merged_zh,
            "translate_ms": round(translate_ms, 1),
            "shared_prefix_len": update_info["shared_prefix_len"],
            "glossary_hits": meta.get("glossary_hits", []),
            "retried": meta.get("retried", False),
            "fallback_reason": "",
        }

    def _do_full(self, translator, new_source, event, counts, t0, mode,
                 fallback_reason=""):
        target_lang = resolve_target_lang(new_source, self.target_lang)
        _log_glossary_hits(translator, new_source, target_lang)
        try:
            zh, translate_ms = translator.translate(new_source, target_lang=target_lang)
        except Exception as exc:
            counts["errors"] += 1
            return self._error_event(event, new_source, str(exc))

        if _is_explanation(zh):
            counts["errors"] += 1
            return self._error_event(event, new_source, f"bad_full_output: {zh[:40]}")

        # 兜底 prompt leak 检测（_do_delta 也加了同样逻辑）。translator
        # 内部已剥 delta_zh 开头，但 merged_zh 整段里仍可能含 prompt
        # 关键字——drop final 避免把翻译器 prompt 当字幕显示。
        cleaned_zh, leak_hit = _strip_prompt_leak(zh)
        if leak_hit:
            with self.out_lock:
                key = _source_key(event)
                print(
                    f"\r\033[K[warn] drop leak final (full) @ {key} "
                    f"src={new_source[:50]!r}",
                    flush=True,
                )
            self.counts["leak_drops"] = self.counts.get("leak_drops", 0) + 1
            return None
        zh = cleaned_zh

        self.last_source_text = new_source
        self.last_translated_text = zh
        self.last_source_key = _source_key(event)

        if fallback_reason:
            counts["fallbacks"] += 1
            event_type = "translation_reset"
        else:
            event_type = "translation_final"

        counts["translated"] += 1
        return {
            "event_type": event_type,
            "source_key": _source_key(event),
            "source_update_mode": mode,
            "source_text": new_source,
            "delta_source_text": new_source,
            "translated_delta_text": zh,
            "translated_full_text": zh,
            "translate_ms": round(translate_ms, 1),
            "shared_prefix_len": 0,
            "glossary_hits": [],
            "retried": False,
            "fallback_reason": fallback_reason,
        }

    def _error_event(self, event, source_text, error_msg):
        return {
            "event_type": "translation_error",
            "source_key": _source_key(event),
            "source_seg_start": event.get("seg_start"),
            "source_seg_end": event.get("seg_end"),
            "source_text": source_text,
            "error": error_msg,
            "retriable": True,
        }


# ── 稳定前缀: 子句级增量翻译 (纯逻辑, 可离线测试) ────────────────────────────
#
# 问题: partial 模式下每条 ASR partial 都把整句从头重翻一遍, 草稿译文先清空
# 再逐 token 重新长出来, 措辞每次不同 (生产用 temperature=0.7 采样, 同一句
# 两次重译只有 2/6 逐字一致) → 肉眼可见的闪动。
#
# 做法是同声传译领域的"重译 + 稳定前缀": 质量靠整段翻译保证, 闪动在显示层
# 解决 —— 已经给用户看过的字不再改写。
#
#   - 源文按子句边界切分 (逗号/分号/句号之后)。边界之前的源文不会再变
#     (ASR partial 只追加), 所以每个闭合子句**只翻一次**, 译文冻结。
#   - 只有最后一个未闭合的子句 (开子句) 是临时的: 隔一段时间带着已提交子句
#     作上下文重翻, 结果按 merge_shown 的稳定前缀规则决定要不要显示。
#   - final 时把剩下的子句提交, 译文 = 已提交子句拼接 → 和屏幕上已经显示
#     的内容逐字一致, 提交瞬间不跳字。
#
# 为什么不直接"只翻新增词再拼上去": 实测病句 ("我一直在工作在谷歌长达五年")。
# 为什么不让模型"接着已有译文续写": 1.8B 模型不遵守, 输出重复前缀; 真正的
# 前缀约束要解码器支持, OpenAI 兼容接口没有。按子句翻的质量和整句翻等价
# (实测 10 句只差选词), 所以选"子句"作为提交单位。
#
# 英文句首几个词的中文语序注定要变 ("I have been working" → "我一直在工作",
# 补上 "at Google for five years" 后整句变成 "我在谷歌工作了五年")。这是
# 真实的语序差异, 贪心解码也躲不开 (实测前缀保持率 0.47), 所以开子句加
# wait-k: 不足 MIN_OPEN_CHARS 先不出译文。

MIN_OPEN_CHARS = 12             # 开子句至少这么多字符才出临时译文 (wait-k, ≈2-3 个英文词)
MIN_FIRST_BLOCK_CHARS = 12      # 句首的短子句 ("So," "Well,") 不单独提交, 等后面一起翻
PROVISIONAL_MIN_INTERVAL = 0.6  # 同一开子句两次临时翻译的最小间隔 (秒)
PROVISIONAL_MIN_GROWTH = 8      # 间隔不够时, 至少新增这么多字符才值得再翻
REVISE_MAX_TAIL = 6             # 分歧点之后已显示 ≤ 这么多字符 → 算尾部修订, 可以换
# 改写点在中间/头部时, 只有新带来的内容足够多才值得换 (否则为了改几个字把
# 一整行重写, 读写体验更差)。两个条件都要满足: 新增内容绝对量够, 且是
# 被改写部分的倍数以上 — 后一条挡住"新旧长度相近、只是说法不同"的来回跳。
REWRITE_MIN_GAIN = 8
REWRITE_RATIO = 2

_CLOSE_PUNCT = ",;:，；：、"
_SENT_PUNCT = ".。!！?？"


def _dot_closes_sentence(text: str, i: int) -> bool:
    """text[i] == '.' 是不是句末: 后面得是空白或结尾, 前面的词不能是缩写。"""
    nxt = text[i + 1] if i + 1 < len(text) else ""
    if nxt and not nxt.isspace():
        return False                       # "3.5" / "e.g.x" / URL
    j = i
    while j > 0 and (text[j - 1].isalpha() or text[j - 1] == "."):
        j -= 1
    word = text[j:i].lower()
    if word in ABBREV_BEFORE_DOT or len(word) == 1:
        return False                       # "Dr. Smith" / "J. K. Rowling"
    return True


def split_source_clauses(text: str) -> tuple[list[str], str]:
    """按子句边界切源文, 返回 (已闭合的子句列表, 开子句)。标点归左侧子句。

    只在"标点后面是空白或结尾"处切 (中文标点后无空格也切), 避开小数、
    缩写和不带空格的 URL。开子句 = 最后一个边界之后的部分, 可能为空。
    """
    closed, start, n = [], 0, len(text)
    for i, ch in enumerate(text):
        nxt = text[i + 1] if i + 1 < n else ""
        if ch in _CLOSE_PUNCT:
            closes = ch not in ",;:" or nxt == "" or nxt.isspace()
        elif ch == ".":
            closes = _dot_closes_sentence(text, i)
        elif ch in _SENT_PUNCT:
            # 全角标点后中文不带空格, 总是闭合; 半角 "!?" 要求后面是空白
            closes = ch not in ".!?" or nxt == "" or nxt.isspace()
        else:
            closes = False
        if closes:
            piece = text[start:i + 1].strip()
            if piece:
                closed.append(piece)
            start = i + 1
    return closed, text[start:].strip()


def _ends_sentence(block: str) -> bool:
    return bool(block) and block[-1] in _SENT_PUNCT


def source_blocks(text: str) -> tuple[list[str], str]:
    """和 split_source_clauses 一样, 但句首的短子句并到下一块。

    "So," 单独翻是 "所以，", 连着下文翻才是 "那么，" — discourse marker
    要看后文。非句末且短于 MIN_FIRST_BLOCK_CHARS 的首块不单独提交。

    块的结构必须随源文变长只增不减 (状态机靠它判断 ASR 有没有改写已提交的
    内容)。所以后面还没有下文时 (源文恰好只是 "Ah yes,"), 短首块也先当开
    子句留着 — 提交了的话, 下文一来它又被并进下一块, 整句只能重置。
    """
    closed, open_ = split_source_clauses(text)
    blocks = closed + ([open_] if open_ else [])
    closed_blocks, open_block = (blocks[:-1], blocks[-1]) if open_ else (blocks, "")
    if closed_blocks and len(closed_blocks[0]) < MIN_FIRST_BLOCK_CHARS \
            and not _ends_sentence(closed_blocks[0]):
        if len(closed_blocks) > 1:
            closed_blocks = [join_text(closed_blocks[0], closed_blocks[1])] + closed_blocks[2:]
        else:
            closed_blocks, open_block = [], join_text(closed_blocks[0], open_block)
    return closed_blocks, open_block


def lcp_len(a: str, b: str) -> int:
    """最长公共前缀长度。"""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def join_text(prev: str, add: str) -> str:
    """拼两段文本: CJK 之间直接连, 拉丁字母之间补一个空格。"""
    if not prev:
        return add
    if not add:
        return prev
    if ord(prev[-1]) > 0x2E7F or ord(add[0]) > 0x2E7F:
        return prev + add
    return prev + " " + add


def merge_shown(shown: str, cand: str) -> tuple[bool, str]:
    """稳定前缀显示规则。shown = 屏幕上的临时译文, cand = 新译文。

    返回 (是否更新, 新的显示文本)。
      - cand 以 shown 开头   → 追加
      - shown 以 cand 开头   → 不回缩 (新一次流式刚起步, 只是前缀, 保持不动)
      - 分歧点之后已显示的 ≤ REVISE_MAX_TAIL → 尾部修订: cand 不比 shown 短就换
      - 分歧在中间/头部 → 只有新带来的内容 ≥ 8 字且 ≥ 被改写字数的 2 倍才换
        ("你"→"你们" 这种小改动不该挡住后面 30 个字的新内容); 否则不动,
        等子句闭合提交时再换成权威译文。
        (只看"新内容 ≥ 8 字"不够: 模型对同一句话的说法会在 "所以我们可以…" /
        "这样我们就能…" 之间来回跳, 每次都长了几倍字数, 结果整句反复改写。
        加上倍数条件后, 新旧长度相近的纯改写就被挡住了。)
    """
    if cand.startswith(shown):
        return True, cand
    if shown.startswith(cand):
        return False, shown
    common = lcp_len(shown, cand)
    revised = len(shown) - common       # 这一行里会被改掉的字数
    if revised <= REVISE_MAX_TAIL and len(cand) >= len(shown):
        return True, cand
    gained = len(cand) - len(shown)     # 相对屏幕上的文本, 新带来的字数
    if gained >= REWRITE_MIN_GAIN and gained >= REWRITE_RATIO * revised:
        return True, cand
    return False, shown


class UtteranceState:
    """一句话 (两个 ASR final 之间) 的翻译状态。只做决策, 不发请求。"""

    def __init__(self) -> None:
        self.closed: list[str] = []   # 已提交的子句块 (源文)
        self.blocks_tgt: list[str] = []  # 和 closed 一一对应的译文
        self.tgt = ""                 # 已提交块的译文 (冻结, 不再改) = blocks_tgt 拼接
        # 开子句的两个"源文"要分开记:
        #   open_req — 上一次**发请求**翻的源文 (节流用)
        #   open_src — 屏幕上的临时译文实际对应的源文 (提交时能否复用看它)
        # 新译文被 merge_shown 按住没显示时, 两者不同 — 此时闭合的块不能复用
        # open_tgt (它是更早一帧的译文, 和这一块对不上)。
        self.open_req = ""
        self.open_src = ""
        self.open_tgt = ""            # 开子句: 屏幕上的临时译文
        self.seen = ""                # 本句已处理到的源文
        self.last_req_at = 0.0        # 上次请求的时刻 (monotonic), 节流用
        self.degraded = False         # 子句翻译失败 → 本句不再出临时译文, final 走全量

    def commit(self, block: str, text: str) -> None:
        """提交一个块。之后它的译文不再变。"""
        self.closed.append(block)
        self.blocks_tgt.append(text)
        self.tgt = join_text(self.tgt, text)
        self.open_req = self.open_src = self.open_tgt = ""

    @property
    def shown(self) -> str:
        """屏幕上此刻应该显示的整句译文。"""
        return join_text(self.tgt, self.open_tgt)

    def context(self) -> tuple[str, str]:
        """翻下一个块时给的上下文: 本句已提交部分的源文 + 译文 (取尾部)。"""
        src = ""
        for block in self.closed:
            src = join_text(src, block)
        return src[-300:], self.tgt[-200:]

    def same_utterance(self, source: str) -> bool:
        """source 和本句是不是同一句: 互为前缀就算。

        final 可能比上一条 partial **短** — ASR 在靠前的逗号处切句时,
        partial 已经带上了后面的词。那也是同一句。
        """
        return bool(self.seen) and (source.startswith(self.seen)
                                    or self.seen.startswith(source))

    def reset(self) -> None:
        self.__init__()

    def plan_partial(self, source: str, now: float) -> dict:
        """给一条 partial 定计划。

        返回 {"commit": [要提交的块], "open": 要出临时译文的开子句或 None,
              "rewritten": ASR 是否改写了已提交的源文}
        """
        if not self.same_utterance(source):
            self.reset()
        if self.degraded:
            return {"commit": [], "open": None, "rewritten": False}
        ready, open_ = source_blocks(source)
        if ready[:len(self.closed)] != self.closed:
            self.reset()                 # ASR 改写了已提交的源文 (极少) → 整句重来
            ready, open_ = source_blocks(source)
        commit = ready[len(self.closed):]
        provisional = None
        if open_ and open_ != self.open_req:
            grown = len(open_) - len(self.open_req)
            if len(open_) >= MIN_OPEN_CHARS and (
                    commit or now - self.last_req_at >= PROVISIONAL_MIN_INTERVAL
                    or grown >= PROVISIONAL_MIN_GROWTH):
                provisional = open_
        return {"commit": commit, "open": provisional, "rewritten": False}

    def plan_final(self, source: str) -> dict:
        """给 final 定计划: 把源文里剩下的块都提交。

        返回 {"commit": [还要提交的块], "rewritten": 需要调用方整句重译}。
        final 正好结束在已提交块的边界上时 (见 same_utterance) commit 为空,
        调用方取 blocks_tgt 的前若干个当译文 — 不用再发请求。
        """
        if not self.same_utterance(source):
            self.reset()
        # final 正好结束在某个已提交块的边界上 → 那些块的译文直接就是 final
        acc = ""
        for block in self.closed:
            acc = join_text(acc, block)
            if acc == source:
                return {"commit": [], "rewritten": False}
        # final 比已提交部分短、但不在块边界上 (切在某个已提交块**中间** —
        # partial 带句号被整块提交后, ASR 又在块里的连词前切了句): 那块的
        # 译文含着下一句的内容, 不能当 final 用, 否则下一句会再翻一遍。
        # 交给调用方整句重译。
        ready, open_ = source_blocks(source)
        if ready[:len(self.closed)] != self.closed:
            return {"commit": [], "rewritten": True}
        return {"commit": ready[len(self.closed):] + ([open_] if open_ else []),
                "rewritten": False}

    def final_text(self, source: str) -> str:
        """final 的译文: 已提交块里, 落在 source 范围内的那些。

        source 的最后一块可能不带标点 (ASR 在连词/空格处切的), 同样算。
        """
        ready, open_ = source_blocks(source)
        out = ""
        for text in self.blocks_tgt[:len(ready) + (1 if open_ else 0)]:
            out = join_text(out, text)
        return out
# ── 异步翻译工作线程 ──────────────────────────────────────────────────────────

def _source_only(event, reason):
    return {
        "event_type": "translation_final",
        "source_key": _source_key(event),
        "source_update_mode": "no_translator_passthrough",
        "source_text": event["text"].strip(),
        "delta_source_text": event["text"].strip(),
        "translated_delta_text": "", "translated_full_text": "",
        "translate_ms": 0, "shared_prefix_len": 0, "glossary_hits": [],
        "retried": False, "fallback_reason": reason,
    }


def _compact_batch(batch):
    """两条 final 之间只有一条累积草稿流。保留最新快照，绝不跨句去重。"""
    kept = []
    for item in batch:
        if kept and kept[-1][0] == "partial":
            if item[0] == "partial" or item[2].startswith(kept[-1][2]):
                kept.pop()
        kept.append(item)
    return kept


class TranslateWorker:
    """后台翻译线程：partial 模式下异步处理翻译任务。

    partial 走"子句提交 + 开子句临时译文" (见上方 UtteranceState 的说明):
    写到 JSONL 的整句译文序列只追加 / 只改尾部, final 时和已提交的子句
    逐字一致 — macui 那边只是被动显示这个序列, 所以闪动在这里解决。
    """

    def __init__(self, translator, trans_state,
                 f_trans, f_zh, f_bi, out_lock, counts, is_partial_mode):
        self.translator = translator
        self.trans_state = trans_state
        self._target = trans_state.target_lang
        self.f_trans = f_trans
        self.f_zh = f_zh
        self.f_bi = f_bi
        self.out_lock = out_lock
        self.counts = counts
        self.is_partial_mode = is_partial_mode
        self._queue: Queue = Queue()
        # 进度不能越过排队中或正在请求的定稿。按入队顺序保存其行首。
        self._pending: dict[int, int] = {}
        self._progress_lock = threading.Lock()
        # 当前这句话的翻译状态 (两个 ASR final 之间只有一句在进行)
        self.utt = UtteranceState()
        self._active_key = None
        # 上一句是否已被 final 提交 — 决定新一句开始时要不要清掉草稿里的残影
        self._prev_finalized = False
        # 上一句 final 比它的 partial 短时 (ASR 在靠前的位置切了句), 草稿里
        # 已经有下一句开头的译文。带着它进下一句: (下一句开头的源文, 屏幕上
        # 对应的译文)。下一句从它接着长, 而不是先消失再重新出现。
        self._carry: tuple[str, str] | None = None
        # 最近一条写到 JSONL 的整句译文 (内容没变就不重复写)
        self._last_emitted = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._queue.put(None)
        self._thread.join(timeout=120)
        if self._thread.is_alive():
            print("[warn] worker thread did not exit within 120s, closing files anyway", flush=True)

    def dispatch_partial(self, event, source_text, key):
        """异步处理 partial 事件（仅翻译 + 显示，不写文件）。"""
        self._queue.put(("partial", event, source_text, key))

    def safe_offset(self, cursor):
        with self._progress_lock:
            return next(iter(self._pending.values()), cursor)

    def reset_offsets(self):
        with self._progress_lock:
            self._pending.clear()

    def dispatch_final(self, event, source_text, key, offset):
        with self._progress_lock:
            self._pending[id(event)] = offset
        self._queue.put(("final", event, source_text, key))

    def _run(self):
        processed = 0
        stopping = False
        while not stopping:
            item = self._queue.get()
            if item is None:
                break
            # 网络请求慢时，合并积压的草稿，保留全部定稿。
            batch = [item]
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except Empty:
                    break
                if nxt is None:
                    stopping = True  # 处理完本批再退,final 不丢
                    break
                batch.append(nxt)
            kept = _compact_batch(batch)
            dropped = len(batch) - len(kept)
            if dropped > 0:
                print(f"[translate] 队列积压,丢弃 {dropped} 条过期 partial",
                      flush=True)
            for mode, event, source_text, key in kept:
                try:
                    target = self.trans_state.target_lang
                    if self._target != target:
                        self._target = target
                        self.utt.reset()
                        self._carry = None
                        self._prev_finalized = True
                        self._last_emitted = None
                    # 识别端撤回了草稿时没有 final，下一句也必须从干净的状态开始。
                    if key.startswith("asr-") and self._active_key != key:
                        self._active_key = key
                        self.utt.reset()
                        self._last_emitted = None
                    if mode == "partial":
                        self._do_partial(event, source_text, key)
                    else:
                        try:
                            out_event = self._do_final(event, source_text, key)
                        except Exception as exc:
                            self.counts["errors"] += 1
                            print(f"[warn] 定稿失败，保留原文: {exc}", flush=True)
                            out_event = None
                        self._write_final_output(out_event, event)
                        with self._progress_lock:
                            self._pending.pop(id(event), None)
                    processed += 1
                except Exception as exc:
                    print(f"\n[warn] worker error ({processed} done): {exc}",
                          flush=True)
                    import traceback; traceback.print_exc()
        print(f"[translate] worker exiting after {processed} items", flush=True)

    # ── 发请求 / 写事件 ──────────────────────────────────────────────────────

    def _translate_block(self, block: str, on_token, target_lang: str) -> tuple[str, float]:
        """翻一个子句块。本句已有提交过的块 → 带着它们作上下文 (增量 prompt);
        否则 (句首第一块) 用普通全量 prompt。"""
        ctx_src, ctx_tgt = self.utt.context()
        if ctx_src:
            text, ms, _meta = self.translator.translate_delta_streaming(
                block, prev_source_tail=ctx_src, prev_target_tail=ctx_tgt,
                on_token=on_token, target_lang=target_lang)
        else:
            text, ms = self.translator.translate_streaming(
                block, on_token=on_token, target_lang=target_lang)
        return text, ms

    def _emit_partial(self, key: str, source_text: str, cumulative: str) -> None:
        """写一条 translation_partial。cumulative = 屏幕上应该显示的整句译文。

        相同的 source_key 会更新同一行，闭合的子句和可变的尾部单独标记。
        """
        cleaned, leak_hit = _strip_prompt_leak(cumulative)
        if leak_hit:
            return
        # 只有已经闭合的子句能加亮。直接传文字，避免 Python 与 Swift
        # 对 emoji 和组合字符的长度计算不同。文字没变但子句已确认也要通知 UI。
        stable = self.utt.tgt if cleaned.startswith(self.utt.tgt) else ""
        snapshot = (key, cleaned, stable)
        if snapshot == self._last_emitted:
            return
        ev = {
            "event_type": "translation_partial",
            "source_key": key,
            "source_text": source_text,
            "translated_full_text": cleaned,
            "stable_translated_prefix": stable,
            "is_streaming_token": True,
            "streaming_piece": "",
        }
        try:
            with self.out_lock:
                self.f_trans.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self.f_trans.flush()
        except Exception as exc:
            print(f"[partial] 写 partial 事件失败: {exc}", flush=True)
            return
        self._last_emitted = snapshot

    def _write_clear_partial(self, key: str, source_text: str) -> None:
        """给 macui 发一条空译文的 partial, 清掉草稿里的旧译文。

        新的一句开始、且上一句已经提交过的时候用: 此时草稿槽里是上一句的
        残影, 留着会和新一句的原文对不上。
        """
        ev = {
            "event_type": "translation_partial",
            "source_key": key,
            "source_text": source_text,
            "translated_full_text": "",  # 空串 → macui 清掉 draft 译文
            "is_streaming_token": False,
        }
        try:
            with self.out_lock:
                self.f_trans.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self.f_trans.flush()
        except Exception as exc:
            print(f"[partial] 写清空事件失败: {exc}", flush=True)
        self._last_emitted = None

    def _degrade(self, exc: BaseException) -> None:
        """子句翻译失败: 本句不再出临时译文, final 时整句重译 (权威译文)。"""
        if not self.utt.degraded:
            self.counts["fallbacks"] += 1
            print(f"\n[warn] 子句翻译失败, 本句改为 final 时整句重译: {exc}",
                  flush=True)
        self.utt.degraded = True

    # ── 子句提交 / 开子句临时译文 ────────────────────────────────────────────

    def _commit_block(self, block: str, source_text: str, key: str,
                      target_lang: str, emit: bool = True) -> tuple[str, float]:
        """提交一个闭合的块: 翻一次 (流式), 之后译文冻结。

        开子句的临时译文正好覆盖这一块 → 直接复用, 不发请求。
        否则流式输出按 merge_shown 和临时译文对齐: 能接上就顺着长, 接不上
        (整个说法都变了) 就保持不动, 请求结束后一次性换成权威译文。
        """
        if block == self.utt.open_src == self.utt.open_req and self.utt.open_tgt:
            text, ms = self.utt.open_tgt, 0.0
        else:
            base = self.utt.tgt
            shown = [self.utt.open_tgt]  # 闭包里可变

            def on_token(_piece: str, full: str) -> None:
                ok, shown[0] = merge_shown(shown[0], full.strip())
                if ok and emit:
                    self._emit_partial(key, source_text, join_text(base, shown[0]))

            _log_glossary_hits(self.translator, block, target_lang)
            self.utt.last_req_at = time.monotonic()
            text, ms = self._translate_block(block, on_token, target_lang)
            text = text.strip()
            if not text or _is_explanation(text):
                raise RuntimeError(f"bad clause output: {text[:40]!r}")
        self.utt.commit(block, text)
        self.counts["deltas"] += 1         # 每提交一个子句块算一次增量
        if emit:
            self._emit_partial(key, source_text, self.utt.shown)
        return text, ms

    def _provisional_block(self, block: str, source_text: str, key: str,
                           target_lang: str) -> None:
        """开子句的临时译文: 带上下文重翻, 显示与否由 merge_shown 决定。"""
        base = self.utt.tgt
        shown = [self.utt.open_tgt]

        def on_token(_piece: str, full: str) -> None:
            ok, shown[0] = merge_shown(shown[0], full.strip())
            if ok:
                self.utt.open_src, self.utt.open_tgt = block, shown[0]
                self._emit_partial(key, source_text, join_text(base, shown[0]))

        _log_glossary_hits(self.translator, block, target_lang)
        self.utt.last_req_at = time.monotonic()
        self.utt.open_req = block
        try:
            text, _ms = self._translate_block(block, on_token, target_lang)
        except Exception:
            # 流中断：画面可以暂留，不能把半截结果当作完整译文复用。
            self.utt.open_src = ""
            raise
        if text.strip() != self.utt.open_tgt or _is_explanation(text):
            self.utt.open_src = ""

    # ── partial / final ──────────────────────────────────────────────────────

    def _do_partial(self, event, source_text, key):
        """Partial: 提交新闭合的子句块 + 按需刷新开子句的临时译文。"""
        if not self.utt.same_utterance(source_text):
            # 新的一句开始
            carried = False
            if self._carry and source_text.startswith(self._carry[0]):
                # 屏幕上的草稿译文本来就是这个开头的译文 (从上一句带过来的):
                # 原地保留, 当作这一句已经显示的开子句。open_req 留空, 所以
                # 马上会带着新长出来的源文重翻一次, 按稳定前缀规则接着往下长。
                self.utt.reset()
                self.utt.seen = self.utt.open_src = self._carry[0]
                self.utt.open_tgt = self._carry[1]
                self._emit_partial(key, source_text, self.utt.open_tgt)
                carried = True
            self._carry = None
            if not carried:
                # 上一句已经提交过 → 草稿里是它的残影, 清掉;
                # 上一句还没提交 (ASR 改写/回缩) → 留着, 等新译文出来再覆盖
                if self._prev_finalized:
                    self._write_clear_partial(key, source_text)
                self.utt.reset()
            self._prev_finalized = False
        if self.utt.degraded:
            return

        target_lang = resolve_target_lang(source_text, self._target)
        plan = self.utt.plan_partial(source_text, time.monotonic())
        try:
            for block in plan["commit"]:
                self._commit_block(block, source_text, key, target_lang)
        except Exception as exc:
            self._degrade(exc)
            self.utt.seen = source_text
            return
        if plan["open"]:
            try:
                self._provisional_block(plan["open"], source_text, key, target_lang)
            except Exception as exc:
                # 临时译文失败不算致命 — 下一帧源文再长一点会重试
                print(f"\n[partial] 开子句翻译失败: {exc}", flush=True)
        self.utt.seen = source_text

        # stdout 显示最新状态
        t = _format_time(event.get("audio_start_sec", 0))
        with self.out_lock:
            sys.stdout.write(f"\r\033[K[partial][{t}] {self.utt.shown}")
            sys.stdout.flush()

    def _do_final(self, event, source_text, key):
        """Final: 把这句话剩下的子句块提交。

        屏幕上已经显示的是"已提交子句 + 开子句临时译文"。final 只翻还没
        提交的块, 译文 = 已提交块拼接 → 和草稿逐字一致, 提交瞬间不跳字
        (临时译文正好覆盖最后一块时直接复用, 连请求都不用发)。

        走不了增量时 (没有 partial 铺垫 / 子句翻译失败 / ASR 改写了已提交
        部分) 退回**整句全量重译** — 那是权威译文, 正确性优先于稳定。
        """
        target_lang = resolve_target_lang(source_text, self._target)
        same = self.utt.same_utterance(source_text)
        # final 比上一条 partial 短: 草稿已经翻到了下一句的开头 (见 self._carry)
        shown_before = self.utt.shown
        seen_before = self.utt.seen
        shorter = same and len(source_text) < len(seen_before)
        plan = self.utt.plan_final(source_text)
        zh, translate_ms, mode, fallback_reason = "", 0.0, "", ""

        incremental = same and not plan["rewritten"] and not self.utt.degraded
        if incremental:
            try:
                for block in plan["commit"]:
                    # shorter 时提交后的整句译文比屏幕上的短 — 不发这条 partial,
                    # 结束时把草稿"从前面收"而不是"从后面砍"(见下方 carry)
                    _text, block_ms = self._commit_block(
                        block, source_text, key, target_lang, emit=not shorter)
                    translate_ms += block_ms
                zh, mode = self.utt.final_text(source_text), "clause_commit"
                if not zh:
                    incremental = False
            except Exception as exc:
                print(f"\n[warn] 子句提交失败, 退回整句重译: {exc}", flush=True)
                incremental = False
                self.counts["fallbacks"] += 1

        if not incremental:
            mode = "full_translate"
            try:
                zh, translate_ms = self.translator.translate(
                    source_text, target_lang=target_lang
                )
            except Exception as exc:
                # 全量翻译失败 → 兜底用屏幕上已有的译文 (它错了也比没字幕强)
                self.counts["errors"] += 1
                if (self.utt.seen == source_text and self.utt.shown
                        and self.utt.open_src and self.utt.open_src == self.utt.open_req):
                    zh = self.utt.shown
                    mode = "full_translate_failed_use_partial"
                    fallback_reason = f"full_translate_failed_use_partial: {exc}"
                    self.counts["fallbacks"] += 1
                    print(
                        f"\r\033[K[warn] full translate failed @ {key}, "
                        f"using partial fallback: {exc}",
                        flush=True,
                    )
                else:
                    return {
                        "event_type": "translation_error",
                        "source_key": key,
                        "source_seg_start": event.get("seg_start"),
                        "source_seg_end": event.get("seg_end"),
                        "source_text": source_text,
                        "error": str(exc),
                        "retriable": True,
                    }

        # prompt leak 兜底: 命中就 drop, 不把翻译器的 prompt 当字幕显示
        cleaned_zh, leak_hit = _strip_prompt_leak(zh)
        if leak_hit:
            with self.out_lock:
                print(
                    f"\r\033[K[warn] drop leak final @ {key} "
                    f"src={source_text[:50]!r}",
                    flush=True,
                )
            self.counts["leak_drops"] = self.counts.get("leak_drops", 0) + 1
            return None
        zh = cleaned_zh

        # final 比 partial 短: 草稿译文 = "这句的译文 + 下一句开头的译文"。
        # 前半进了已提交行, 后半原地留给下一句当起点。要求屏幕上的译文确实
        # 以本句译文开头 (语序没乱; 句尾标点可能有出入, 去掉再比) — 对不上
        # 就不带, 下一句从零开始。
        # 放在泄漏检查之后: final 真被 drop 的话不能动草稿。
        self._carry = None
        if shorter and zh and shown_before:
            core = zh.rstrip("。.!！？?，,、；;：: ")
            remainder = seen_before[len(source_text):].strip()
            if core and shown_before.startswith(core) and remainder:
                carried_tgt = shown_before[len(core):].lstrip("。.!！？?，,、；;：: ")
                if carried_tgt:
                    self._carry = (remainder, carried_tgt)

        # 更新 trans_state 缓冲 (同步模式 / 调试用), 清掉本句状态
        self.trans_state.last_source_text = source_text
        self.trans_state.last_translated_text = zh
        self.trans_state.last_source_key = key
        self.utt.reset()
        self._prev_finalized = True
        if not self._carry:
            self._last_emitted = None
        self.counts["translated"] += 1

        return {
            "event_type": "translation_final",
            "source_key": key,
            "source_update_mode": mode,
            "source_text": source_text,
            # delta_* 字段保留以兼容旧 UI, 语义是整句
            "delta_source_text": source_text,
            "translated_delta_text": zh,
            "translated_full_text": zh,
            "translate_ms": round(translate_ms, 1),
            "shared_prefix_len": 0,
            "glossary_hits": [],
            "retried": False,
            "fallback_reason": fallback_reason,
        }

    def _write_final_output(self, out_event, event):
        """把 _do_final 返回的 out_event 写到所有 JSONL 文件 + stdout。
        抽出公共写盘逻辑,让 _do_final 内部不再关心 IO。
        """
        if not out_event or out_event.get("event_type") == "translation_error":
            self.utt.reset()
            self._carry = None
            self._prev_finalized = True
            self._last_emitted = None
            with self.out_lock:
                if out_event:
                    print(f"\n[warn] {out_event.get('error', '')[:60]}", flush=True)
                    self.f_trans.write(json.dumps(out_event, ensure_ascii=False) + "\n")
                self.f_trans.write(json.dumps(_source_only(event, "translation_failed"),
                                              ensure_ascii=False) + "\n")
                self.f_trans.flush()
            return

        zh_full = out_event["translated_full_text"]
        t_start = _format_time(event.get("audio_start_sec", 0))
        t_end = _format_time(event.get("audio_end_sec", 0))
        ms = out_event.get("translate_ms", 0)
        mode = out_event.get("source_update_mode", "")

        with self.out_lock:
            if self.is_partial_mode:
                sys.stdout.write("\n")
            label = f"[{mode}]" if mode else ""
            print(f"[final]{label} [{t_start}-{t_end}] {zh_full}  ({ms:.0f}ms)", flush=True)

            self.f_trans.write(json.dumps(out_event, ensure_ascii=False) + "\n")
            self.f_trans.flush()
            self.f_zh.write(zh_full + "\n")
            self.f_zh.flush()
            self.f_bi.write(_bilingual_line(event, zh_full))
            self.f_bi.flush()


# ── 状态管理 ────────────────────────────────────────────────────────────────────

def _load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        if (isinstance(state, dict) and type(state.get("byte_offset")) is int
                and isinstance(state.get("pending_partial_line", ""), str)):
            return state
    except (OSError, ValueError):
        pass
    return {"byte_offset": 0}


def _save_state(path: str, state: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)


def _config_text(config, key):
    value = config.get(key) if isinstance(config, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _read_terms(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} 需要 JSON 对象")
    return data


def _translation_context(paths, user_scene, now):
    """同时读取永久词库、临时词库和场景，过期后只保留用户自己的配置。"""
    base_path, terms_path, scene_path = paths
    base = _read_terms(base_path)
    scene = _read_terms(scene_path)
    expiry = scene.get("expires_at")
    deadline = datetime.datetime.fromisoformat(expiry).timestamp() if expiry else None
    active = scene.get("status") == "applied" and (deadline is None or now < deadline)
    temp = _read_terms(terms_path) if active or not scene else {}
    if scene.get("event_name") and temp.get("event_name", scene["event_name"]) != scene["event_name"]:
        temp = {}
    glossary = {}
    for direction in ("en2zh", "zh2en"):
        terms = dict(base.get(direction, {}))
        for key, item in temp.get(direction, {}).items():
            value = item.get("translation") if isinstance(item, dict) else item
            if isinstance(value, str) and value:
                terms[key] = value
        glossary[direction] = terms
    return glossary, scene.get("temp_scene_text", "") if active else user_scene, deadline if active else None


# ── 主循环 ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="实时翻译消费者（增量翻译）")
    parser.add_argument("--events", required=True, help="whicc.py 的 events.jsonl 路径")
    parser.add_argument("--out-dir", required=True, help="翻译输出目录")
    # --model-id 默认值是 ""
    # 没在 UI 配 translation_model 时,不该给 vLLM 塞个默认模型 ID
    # (不同 vLLM 部署挂的模型不一样,塞错会导致 404/加载错模型)。
    # 下面 main() 里有"lang_config > CLI > model_id"优先级;这里空串
    # 表示"完全没默认值",CLI 显式 --model-id 才用。
    parser.add_argument("--model-id", default="",
                        help="默认翻译模型 ID (空=无默认值,推荐用"
                             " lang_config.json:translation_model 或"
                             " --translation-model)。")
    parser.add_argument("--translation-model", default="",
                        help="远端翻译节点(vLLM/LM Studio)的模型名称，发到 /v1/chat/completions "
                             "请求体的 model 字段。空 = 用 --model-id。也可由 lang_config.json 的"
                             " translation_model 键覆盖。")
    parser.add_argument("--vllm-url", default="",
                        help="远端翻译节点 URL。空 = 不在 CLI 设默认值,只走"
                             " lang_config.json 配的 translation_url /"
                             " translation_fallback_url。")
    parser.add_argument("--vllm-fallback-url", default="",
                        help="远端翻译回退 URL (本机 LM Studio 等)。"
                             "空 = 同上,只走 lang_config.json。")
    parser.add_argument("--glossary", default=os.path.join(os.path.dirname(__file__), "glossary.json"))
    # 默认贪心解码 (temperature=0): 同一源文每次结果逐字一致。稳定前缀方案
    # 依赖这一点 — 采样 (原默认 0.7) 下同一句话两次重译只有 2/6 一致, final
    # 重译一遍措辞就变 ("最喜欢" / "最享受"), 是闪动的放大器。实测贪心在
    # 长句 / 中→英上没有重复退化, 质量不低于采样。
    parser.add_argument("--temperature", type=float, default=0.0,
                        help="采样温度 (默认 0 = 贪心, 保证同一源文译文稳定)")
    parser.add_argument("--top-p", type=float, default=1.0)
    parser.add_argument("--top-k", type=int, default=1)
    parser.add_argument("--repetition-penalty", type=float, default=1.02)
    parser.add_argument("--poll-interval", type=float, default=0.05,
                        help="轮询间隔（秒，默认 0.05）")
    parser.add_argument("--max-new-tokens", type=int, default=80,
                        help="最大生成 token 数（默认 80）")
    parser.add_argument("--once", action="store_true", help="只处理已有事件，不持续 tail")
    parser.add_argument("--context-size", type=int, default=0,
                        help="传给翻译器的上下文条数（0=不传）")
    parser.add_argument("--mode", default="final", choices=["final", "partial"],
                        help="final=只翻 final 事件；partial=翻 partial 事件（同声传译模式）")
    parser.add_argument("--target-lang", default="auto",
                        help="目标语言（auto=自动检测，或语言名如 'Japanese', 'German', 'zh-cn'）")
    parser.add_argument("--force-enable", action="store_true",
                        help="命令行显式启用翻译，忽略配置开关")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)

    trans_events_path = os.path.join(args.out_dir, "translation_events.jsonl")
    zh_txt_path = os.path.join(args.out_dir, "translation_zh.txt")
    bilingual_path = os.path.join(args.out_dir, "translation_bilingual.txt")
    state_path = os.path.join(args.out_dir, "translation_state.json")

    # 从 lang_config.json 读取 translation_url（UI 配置优先）
    # 注意：lang_config.json 是 macui 设置界面和 Python 后端**共享**的文件。
    # macui 可能在其中存 scene_text、hermes_host 等其他键，Python 端不能
    # 整体覆盖（dict 全量 json.dump）—— 那会把其他键全删掉。
    # 标准做法：只读自己关心的键，写回时用 read-modify-write。
    lang_cfg = {}
    config_writable = False
    try:
        with open(os.path.join(args.out_dir, "lang_config.json"), "r") as f:
            data = json.load(f)
            if isinstance(data, dict):
                lang_cfg = data
                config_writable = True
    except FileNotFoundError:
        config_writable = True
    except (OSError, ValueError):
        pass
    configured_url = _config_text(lang_cfg, "translation_url")
    configured_fb = _config_text(lang_cfg, "translation_fallback_url")
    # 优先级: lang_config.json (用户 UI 配) > CLI 参数
    # 现在 CLI 默认值是 "" 空串,
    # 没配置节点时，常驻模式继续提交原文。
    vllm_url = configured_url if configured_url else (args.vllm_url or "").strip()
    # 不要把 CLI 默认值写回 lang_config.json — 那是用户私有的局域网地址,
    # 写回去会让 Ethan 之类朋友看到你家的 vllm URL 当成默认。
    if config_writable and not configured_url and vllm_url:
        # 用户通过 CLI 显式传了 --vllm-url, 把这个写回 lang_config.json
        # 默认值(我们在 BackendLauncher 不传了,这里要确保)。
        lang_cfg["translation_url"] = vllm_url
        try:
            _atomic_write_json(os.path.join(args.out_dir, "lang_config.json"), lang_cfg)
        except OSError:
            pass
    if configured_url:
        if not vllm_url.startswith("http"):
            vllm_url = f"http://{vllm_url}"
        print(f"[translate] 使用配置的翻译节点: {vllm_url}", flush=True)
    if configured_fb:
        if not configured_fb.startswith("http"):
            configured_fb = f"http://{configured_fb}"
        print(f"[translate] 使用配置的翻译回退: {configured_fb}", flush=True)

    # 常驻模式即使关闭翻译也持续提交原文。离线评估仍要求真实的翻译服务。
    translation_enabled = args.force_enable or lang_cfg.get("translation_enabled") is True

    # 远端模型名称：lang_config.json 里的 translation_model 优先，
    # 否则用 --translation-model CLI，否则回退到 --model-id 默认值。
    # 这样 UI 配置能覆盖 CLI 默认，CLI 又能覆盖硬编码值。
    configured_model = _config_text(lang_cfg, "translation_model")
    cli_model = (args.translation_model or "").strip()
    if configured_model:
        model_id = configured_model
        print(f"[translate] 使用配置的远端模型: {model_id}", flush=True)
    elif cli_model:
        model_id = cli_model
        print(f"[translate] 使用 CLI 指定的远端模型: {model_id}", flush=True)
    else:
        model_id = args.model_id
        if model_id:
            print(f"[translate] 使用 --model-id 默认模型: {model_id}", flush=True)
        else:
            # 完全没配置模型名 — 不给 vLLM 塞个写死的 Hy-MT2 (用户 vLLM 上可能
            # 挂着完全不同的模型,塞错会导致 404/load 错模型)。发请求时 model
            # 字段留空,让 vLLM 服务端用自己加载的默认模型。
            print(f"[translate] 未配置 translation_model / --translation-model / "
                  f"--model-id,将让 vLLM 服务端自行选择默认模型", flush=True)

    # Fallback 用的模型名: lang_config.json:translation_fallback_model
    # 未配置 → 跟主 URL 共用 model_id (向后兼容,旧用户零迁移)
    # 如果主 model_id 也是空 (用户没在 UI/CLI 配),fb 也保持空,
    # 由 vLLM 服务端自己选默认模型。
    configured_fb_model = _config_text(lang_cfg, "translation_fallback_model")
    fb_model_id = configured_fb_model if configured_fb_model else model_id
    if configured_fb_model:
        print(f"[translate] 使用配置的 fallback 模型: {fb_model_id}", flush=True)
    elif model_id:
        print(f"[translate] fallback 模型未配置,沿用主模型: {fb_model_id}", flush=True)
    else:
        print(f"[translate] fallback 模型未配置,主模型也未配置,fb 留空", flush=True)

    # 翻译节点 fallback 链（按优先级，VLLMBackend 内部按序探活挑首个健康）:
    # 1. lang_config.json:translation_url          (UI 主 URL)
    # 2. lang_config.json:translation_fallback_url (UI fallback URL)
    # 3. --vllm-url CLI 参数 (外部脚本可能传,BackendLauncher 不传)
    # 4. --vllm-fallback-url CLI 参数 (同上)
    # CLI 的 --vllm-url / --vllm-fallback-url 默认值都是 ""
    # 只加入非空地址。
    candidates: list[str] = []
    if vllm_url:
        candidates.append(vllm_url)
    if configured_fb and configured_fb not in candidates:
        candidates.append(configured_fb)
    cli_fb = (args.vllm_fallback_url or "").strip()
    if cli_fb and cli_fb not in candidates:
        candidates.append(cli_fb)

    source_only = not translation_enabled or not candidates
    if source_only:
        print("[translate] 翻译关闭或未配置地址，仅显示原文", flush=True)
        if args.once:
            sys.exit(3)

    # per-URL model_map: fallback URL 用 fb_model_id (可能跟主 URL 不同)
    # 主 URL 用 model_id (fallback map 里没写)。backend 内部 _resolve_ipv4
    # 标准化 key,所以上层传原始 URL string 即可。
    model_map: dict[str, str] = {}
    if configured_fb and configured_fb_model:
        model_map[configured_fb] = fb_model_id
    if cli_fb and cli_fb != configured_fb and configured_fb_model:
        # CLI fallback (外部脚本可能传) 用配置的 fb model — 也算"本机"
        model_map[cli_fb] = fb_model_id

    # per-URL API key: 主/备节点各自的鉴权 key(macui 设置页配,可空)。
    # 非空时该 URL 的所有请求(探活 + 翻译)带 Authorization: Bearer 头。
    api_key_map: dict[str, str] = {}
    main_api_key = _config_text(lang_cfg, "translation_api_key")
    fb_api_key = _config_text(lang_cfg, "translation_fallback_api_key")
    if vllm_url and main_api_key:
        api_key_map[vllm_url] = main_api_key
    if configured_fb and fb_api_key:
        api_key_map[configured_fb] = fb_api_key
    if cli_fb and cli_fb != configured_fb and fb_api_key:
        api_key_map[cli_fb] = fb_api_key
    if api_key_map:
        print(f"[translate] 已配置 API key ({len(api_key_map)} 个节点)", flush=True)

    # 请求端点: auto(默认,404 自适应) / chat(/v1/chat/completions) /
    # responses(/v1/responses — GPT 系列流式端点,一些站点只提供它)
    endpoint = (_config_text(lang_cfg, "translation_endpoint") or "auto").lower()
    if endpoint not in ("auto", "chat", "responses"):
        print(f"[translate] 未知 translation_endpoint '{endpoint}',回退 auto", flush=True)
        endpoint = "auto"
    print(f"[translate] 翻译请求端点: {endpoint}", flush=True)

    # __init__ 内部就做健康探活,失败抛异常(早期版本先建一个丢弃的实例
    # 探活再建正式的,启动时白跑两次 GET /v1/models,已合并)。
    #
    # 节点全不可达**不再退出** — 之前 sys.exit(1) 意味着用户后开
    # LM Studio 也没用,必须手动"保存并重启"。改为等待模式:每 15s
    # 重试,期间字幕照常显示原文(事件跳过不积压),连上自动恢复。
    # --once(离线评估)保留立即退出:评估跑批不该空等。
    def _try_build_translator():
        try:
            t = HyMT2Translator(
                model_id=model_id,
                vllm_url=candidates,
                model_map=model_map,
                glossary_path=args.glossary,
                temperature=args.temperature,
                top_p=args.top_p,
                top_k=args.top_k,
                repetition_penalty=args.repetition_penalty,
                max_new_tokens=args.max_new_tokens,
                api_key_map=api_key_map,
                endpoint=endpoint,
            )
            print(f"[translate] 已连接翻译服务,候选: {candidates}", flush=True)
            return t
        except Exception as e:
            print(f"[translate] 翻译节点暂不可达: {e}", flush=True)
            return None

    TRANSLATOR_RETRY_SEC = 15.0
    translator = None if source_only else _try_build_translator()
    last_translator_retry = time.monotonic()
    if translator is None and not source_only:
        if args.once:
            print("[translate] --once 模式且节点不可达,退出", flush=True)
            sys.exit(1)
        print(f"[translate] 进入等待模式:每 {TRANSLATOR_RETRY_SEC:.0f}s 重试,"
              f"字幕先显示原文,翻译服务可达后自动恢复", flush=True)

    state = _load_state(state_path)
    byte_offset = state.get("byte_offset", 0)
    # 半行留在源文件，持久化只记录完整行边界。兼容旧版已读入的半行。
    byte_offset = max(0, byte_offset - len(state.get("pending_partial_line", "").encode()))
    file_id = state.get("file_id")
    observed_size = byte_offset

    f_trans = open(trans_events_path, "a", encoding="utf-8")
    f_zh = open(zh_txt_path, "a", encoding="utf-8")
    f_bi = open(bilingual_path, "a", encoding="utf-8")

    if translator is None and not source_only:
        # 一次性告知 UI 进入"仅原文"模式 — 正式字幕走上面的原文透传,
        # 但用户得知道译文为什么没了(走 translation_final 通道,跟
        # BackendLauncher.appendBackendNotice 同款形态)。
        _notice = {
            "event_type": "translation_final",
            "source_key": f"notice-{int(time.time() * 1000)}",
            "source_update_mode": "reset_full",
            "source_text": "Translation service unreachable — captions show "
                           "source only; auto-recovers once reachable",
            "translated_full_text": "⚠️ 翻译服务不可达,字幕暂只显示原文;"
                                    "连上后自动恢复(设置 → 服务配置 可检查地址)",
            "translate_ms": 0,
            "shared_prefix_len": 0,
            "glossary_hits": [],
            "retried": False,
            "fallback_reason": "",
        }
        f_trans.write(json.dumps(_notice, ensure_ascii=False) + "\n")
        f_trans.flush()

    counts = {"translated": 0, "errors": 0, "deltas": 0, "fallbacks": 0}
    is_partial_mode = args.mode == "partial"
    out_lock = threading.Lock()

    # 解析目标语言
    initial_target_lang = None  # None = auto
    cli_target = args.target_lang.lower() != "auto"
    if not cli_target and isinstance(lang_cfg.get("target_lang"), str):
        args.target_lang = lang_cfg["target_lang"] or "auto"
    if args.target_lang.lower() != "auto":
        try:
            tl = normalize_target_language(args.target_lang)
            initial_target_lang = tl.prompt_name
            print(f"[translate] 目标语言: {tl.prompt_name} ({tl.code})", flush=True)
        except ValueError as e:
            print(f"[translate] 未知语言 '{args.target_lang}'，使用自动模式: {e}", flush=True)
    else:
        print(f"[translate] 目标语言: 自动（中文→英文，其他→中文）", flush=True)

    # lang_config.json 热重载路径
    lang_config_path = os.path.join(args.out_dir, "lang_config.json")

    trans_state = TranslationState(target_lang=initial_target_lang)

    worker = None

    def _start_worker():
        """partial 模式的异步翻译线程。translator 就绪时才建 —
        等待模式下重连成功后由主循环补建。"""
        nonlocal worker
        if is_partial_mode and worker is None and translator is not None:
            worker = TranslateWorker(
                translator, trans_state,
                f_trans, f_zh, f_bi, out_lock, counts, is_partial_mode,
            )
            worker.start()
            print("[translate] 同声传译模式（增量翻译 + 异步线程）", flush=True)

    _start_worker()

    saved_position = None

    def _flush_state():
        nonlocal saved_position
        offset = worker.safe_offset(byte_offset) if worker is not None else byte_offset
        if saved_position != (offset, file_id):
            _save_state(state_path, {"byte_offset": offset, "file_id": file_id})
            saved_position = (offset, file_id)

    def _write_output(event, out_event):
        """写翻译结果到文件和终端（final 模式同步调用）。"""
        if out_event is None or out_event.get("event_type") == "translation_error":
            return
        zh_full = out_event["translated_full_text"]
        t_start = _format_time(event.get("audio_start_sec", 0))
        t_end = _format_time(event.get("audio_end_sec", 0))
        ms = out_event.get("translate_ms", 0)
        mode = out_event.get("source_update_mode", "")
        label = f"[{mode}]" if mode else ""

        with out_lock:
            print(f"[final]{label} [{t_start}-{t_end}] {zh_full}  ({ms:.0f}ms)", flush=True)
            f_trans.write(json.dumps(out_event, ensure_ascii=False) + "\n")
            f_trans.flush()
            f_zh.write(zh_full + "\n")
            f_zh.flush()
            f_bi.write(_bilingual_line(event, zh_full))
            f_bi.flush()

    print(f"[translate] 开始消费 {args.events} (offset={byte_offset})", flush=True)

    # 目标语言和词库用墙钟限频，空闲、积压时检查间隔相同。
    _last_lang_config_mtime = 0.0
    _next_lang_check = time.monotonic() + 0.5
    context_paths = (args.glossary, os.path.join(args.out_dir, "event_glossary.json"),
                     os.path.join(args.out_dir, "event_scene.json"))
    user_scene = _config_text(lang_cfg, "scene")
    context_version = None
    expires_at = None
    next_context_check = 0.0

    def _try_reload_lang():
        nonlocal _last_lang_config_mtime, _next_lang_check, user_scene
        if time.monotonic() < _next_lang_check:
            return
        _next_lang_check = time.monotonic() + 0.5
        try:
            mtime = os.path.getmtime(lang_config_path)
        except OSError:
            return
        if mtime <= _last_lang_config_mtime:
            return
        try:
            with open(lang_config_path, "r", encoding="utf-8") as lf:
                cfg = json.load(lf)
            user_scene = _config_text(cfg, "scene")
            if cli_target:
                _last_lang_config_mtime = mtime
                return
            new_lang = _config_text(cfg, "target_lang") or "auto"
            if new_lang.lower() == "auto":
                trans_state.target_lang = None
                print(f"[translate] 目标语言切换: 自动", flush=True)
            else:
                tl = normalize_target_language(new_lang)
                trans_state.target_lang = tl.prompt_name
                print(f"[translate] 目标语言切换: {tl.prompt_name} ({tl.code})", flush=True)
            _last_lang_config_mtime = mtime
        except Exception as exc:
            print(f"[translate] 语言配置加载失败: {exc}", flush=True)

    def _try_reload_context():
        nonlocal context_version, expires_at, next_context_check
        if translator is None or time.monotonic() < next_context_check:
            return
        next_context_check = time.monotonic() + 0.5
        try:
            stamps = []
            for path in context_paths:
                try:
                    stat = os.stat(path)
                    stamps.append((stat.st_ino, stat.st_mtime_ns))
                except FileNotFoundError:
                    stamps.append(None)
            now = time.time()
            version = (stamps, user_scene)
            if version == context_version and (expires_at is None or now < expires_at):
                return
            glossary, scene, deadline = _translation_context(context_paths, user_scene, now)
            set_scene_context(scene)
            translator.glossary = glossary
            context_version, expires_at = version, deadline
        except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            print(f"[translate] 词库或场景读取失败，保留上次配置: {exc}", flush=True)

    try:
        while True:
            # 等待模式:翻译服务不可达时限频重连,连上自动恢复(重灌
            # 词库 + 补建 worker),用户不用"保存并重启"。
            if not source_only and translator is None and \
                    time.monotonic() - last_translator_retry >= TRANSLATOR_RETRY_SEC:
                last_translator_retry = time.monotonic()
                translator = _try_build_translator()
                if translator is not None:
                    context_version = None
                    _start_worker()

            _try_reload_lang()
            _try_reload_context()
            try:
                stat = os.stat(args.events)
                current_id = [stat.st_dev, stat.st_ino]
                if stat.st_size < observed_size or file_id not in (None, current_id):
                    byte_offset = observed_size = 0
                    if worker is not None:
                        worker.reset_offsets()
                file_id = current_id
                if stat.st_size == observed_size:
                    _flush_state()
                    if args.once:
                        break
                    time.sleep(args.poll_interval)
                    continue
                with open(args.events, "rb") as ef:
                    ef.seek(byte_offset)
                    # 固定本轮快照，直接按字节分行。中文字符跨批写入时不会被替换。
                    new_data = ef.read(min(stat.st_size - byte_offset, 1024 * 1024))
            except OSError:
                if args.once:
                    break
                time.sleep(args.poll_interval)
                continue

            observed_size = byte_offset + len(new_data)
            complete = new_data.rfind(b"\n") + 1
            if not complete:
                if len(new_data) >= 1024 * 1024:
                    print("[translate] 跳过过长的事件行", flush=True)
                    byte_offset = observed_size
                    _flush_state()
                continue
            new_byte_offset = byte_offset + complete
            next_offset = byte_offset
            for line in new_data[:complete].split(b"\n"):
                line_offset = next_offset
                next_offset += len(line) + 1
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                etype = event.get("event_type")
                if etype not in ("final", "partial") or not isinstance(event.get("text"), str):
                    continue
                if "seg_start" not in event or "seg_end" not in event:
                    continue
                if translator is None:
                    if etype == "final" and event.get("accepted") and event["text"].strip():
                        reason = "translation_disabled" if not translation_enabled else "translator_unavailable"
                        f_trans.write(json.dumps(_source_only(event, reason), ensure_ascii=False) + "\n")
                        f_trans.flush()
                    continue

                # ── partial 事件（partial 模式，异步翻译 + 显示）──
                if is_partial_mode and etype == "partial":
                    key = _source_key(event)
                    source_text = event.get("text", "").strip()
                    if not source_text:
                        continue
                    worker.dispatch_partial(event, source_text, key)
                    continue

                # ── final 事件 ──
                if etype != "final":
                    continue
                if not event.get("accepted", False):
                    continue

                key = _source_key(event)
                # 不用 processed_keys 去重 — ASR 可能对同一段发多个 final（修正）

                source_text = event.get("text", "").strip()
                if not source_text:
                    continue

                if is_partial_mode and worker is not None:
                    # 异步：dispatch 给 worker，worker 内部做 classify + translate
                    worker.dispatch_final(event, source_text, key, line_offset)
                else:
                    # 同步：主线程做 classify + translate + write
                    update_info = trans_state.classify(source_text)
                    out_event = trans_state.translate_final(
                        translator, source_text, update_info, event, counts,
                    )
                    if not out_event or out_event.get("event_type") == "translation_error":
                        if out_event:
                            f_trans.write(json.dumps(out_event, ensure_ascii=False) + "\n")
                        f_trans.write(json.dumps(_source_only(event, "translation_failed"),
                                                 ensure_ascii=False) + "\n")
                        f_trans.flush()
                        continue
                    _write_output(event, out_event)

            byte_offset = new_byte_offset
            _flush_state()
            if args.once and observed_size >= stat.st_size:
                break

    except KeyboardInterrupt:
        print("\n[translate] 退出。", flush=True)
    finally:
        if worker is not None:
            worker.stop()
        _flush_glossary_meta(args.glossary)
        _flush_state()
        f_trans.close()
        f_zh.close()
        f_bi.close()
        print(f"[translate] 完成：{counts['translated']} 条翻译, "
              f"{counts['errors']} 条错误, "
              f"{counts['deltas']} 条增量, "
              f"{counts['fallbacks']} 次 fallback", flush=True)


if __name__ == "__main__":
    main()
