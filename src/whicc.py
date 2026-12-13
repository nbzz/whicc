#!/usr/bin/env python3
"""whicc - 系统音频实时语音识别, Nemotron-Streaming 0.6B 逐 token 直出原文

走 HuggingFace nvidia/nemotron-3.5-asr-streaming-0.6b 原版 (PyTorch +
transformers)，从 AudioRing 读取音频并增量输出字幕。

用法:
    python3 whicc.py --audio-source system --audio-bin ./bin/audiotee
    python3 whicc.py --audio-source mic
    python3 whicc.py --audio-source segdir  # 离线评估入口
"""
import sys
import os
import re
import json
import time
import argparse
import subprocess
import shlex
import shutil
import hashlib
import threading
import signal
import queue as queue_mod
from collections import Counter, deque
from typing import NamedTuple
import numpy as np

# --------------- 配置 ---------------

# 让 python3 /path/to/src/whicc.py 这种直接调用方式能 import 同目录的
# config.py / audio.py。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# HF 镜像加速(设置页"下载加速"开关):whicc.py 的模型加载在本地缺模型
# 时会走 huggingface_hub 下载 fallback。HF_ENDPOINT 在 huggingface_hub
# **import 时**固化,必须在任何 hf import 之前设好。
try:
    with open("/tmp/whicc-out/lang_config.json", encoding="utf-8") as _f:
        if json.load(_f).get("hf_mirror_enabled"):
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
except (OSError, json.JSONDecodeError):
    pass

from config import (SEG_DIR, SAMPLE_RATE, BYTES_PER_SAMPLE, SEG_DURATION_SEC,
                    ABBREV_BEFORE_DOT)
# audiotee 路径：项目内 ./bin/audiotee（持久化,不会像 /tmp 那样被清掉）。
# 之前用的 /tmp/whicc-audio/.build/debug/whicc-audio 路径,二进制
# 容易被系统清理,导致字幕链断。现在改用 ./bin/audiotee,跟 livecaption
# (six-ddc/livecaption) 的设计一致——单文件 Python 进程,内部多线程,
# 音频采集跟 ASR 通过 queue.Queue 解耦。
AUDIO_BIN = "./bin/audiotee"
# ASR: only Nemotron-Streaming (HuggingFace nvidia 原版, PyTorch 推理)
DEFAULT_MODEL = "nvidia/nemotron-3.5-asr-streaming-0.6b"
# 兼容老的项目内 models/ 路径（仅做兜底，新代码用 --models-dir 走
# ~/Library/Application Support/whicc/models/）。保留以防用户从老
# 启动脚本启动时崩——但默认指向不存在的相对路径，强制使用 --models-dir。
MODEL_DIR = os.path.join(os.path.dirname(__file__), "..", "models")

from model_state import (  # noqa: E402  (放在常量后避免循环 import)
    has_weights, read_model_state,
    resolve_model_id, resolve_models_dir,
)

# 模型预设：Nemotron streaming 的最佳默认参数。
MODEL_PRESETS = {
    "nemotron":   {"no_speech": 0.50, "min_chunk": 2.0, "max_chunk": 15.0},
}

def _is_model_complete(local_path: str) -> bool:
    """手动拷贝的权重仍可使用，下载中的半截权重不能启动识别。"""
    return not os.path.exists(local_path + ".downloading") and has_weights(local_path)


# 自适应 chunk (对齐 livecaption 策略,2026-06-28)
#   min=2.0, soft_max=8.0, max=20.0 (兜底), punct=0.6s, silence=1.2s
#   核心改进: SILENCE_SUBMIT_SEC 0.4→1.2 — 思考停顿不再被当句尾
#   SOFT_MAX_SEC 4.6→8.0 — 长演讲累积够立刻在标点切,不强制切半
# 字幕触发参数 (平衡"快速显示" vs "完整句不切碎"):
# - PUNCT_END_MIN_CHUNK_SEC_EN=3.0 / _ZH=5.0: 累积够才检查标点,中文阈值更高
#   (中文 ASR streaming 容易幻觉句末标点,需要更多上下文才稳)。
# - SOFT_MAX_SEC = 5.0: 累积 5s 还没切 → 强制在中间标点切,防止字幕延迟
#   触发阈值的语言分层:
#   - 英文场景: ASR streaming 在 3s 累积的 sm_text 末尾标点 ≈ 真实句末 (测试: commit 6cf8d9d 100% 强句末)
#   - 中文场景: ASR 容易"幻觉"句末标点 (3s 仅 10-15 字时频繁误判),需要更长阈值
#   PUNCT_END_MIN_CHUNK_SEC_EN / _ZH 在 probe ASR 拿到 language 后动态选。
PUNCT_END_MIN_CHUNK_SEC_EN = 3.0   # 英文 (Nemotron 在英文 streaming 上 3s 标点可靠)
PUNCT_END_MIN_CHUNK_SEC_ZH = 5.0   # 中文 streaming 需要更多 context 才稳
STRONG_END_PUNCT = "。！？.!?"   # 强句末标点: 切这里一定是完整句
# 中文额外字符数校验: 标点出现位置的前一个字符往前数 >= 12 字符才算完整句。
# 短句 (< 12 字) 即使末尾有 `。` 也疑似 ASR 幻觉 (e.g. "美联。" 3 字就是截断)。
MIN_CHARS_BEFORE_PUNCT_ZH = 12
MIN_CHARS_BEFORE_PUNCT_EN = 8

MIN_CHUNK_SEC = 2.0
MAX_CHUNK_SEC = 10.0   # 兜底值,避免无限累积
SOFT_MAX_SEC = 5.0     # 软最大值:长句(无标点)兜底。新触发器优先切句末标点
SILENCE_THRESHOLD = 0.01  # RMS
PUNCT_SUBMIT_SEC = 0.6   # 句末标点结尾时更快提交
SILENCE_SUBMIT_SEC = 1.2  # 中间停顿等更久,避免思考停顿被切半
POLL_INTERVAL = 0.15       # 段文件轮询间隔
OVERLAP_SEC = 0.3          # chunk 间重叠

# 过滤
ALLOWED_LANG = {"en", "zh", "ja", "ko", "de", "fr", "es", "pt", "it"}
MIN_LOGPROB = -1.0
MAX_COMPRESSION = 2.4
MIN_SPEECH_SEC = 0.5       # 太短的 chunk 直接丢弃

# ASR 调优
NO_SPEECH_THRESHOLD = 0.45
INITIAL_PROMPT = ""

HALLUCINATION_PHRASES = [
    "субтитры", "dimatorzok", "подписал", "перевод",
    "subscribe", "like and subscribe", "thanks for watching",
]

# 短文本幻觉：长度 ≤ 阈值 且不包含有意义内容的转录
HALLUCINATION_SHORT_MAX_LEN = 5

# Prompt 模式
PROMPT_MODE_FIXED = "fixed"
PROMPT_MODE_TAIL = "tail"
PROMPT_MODE_NONE = "none"

# Reject reason 枚举
REJECT_SHORT_CHUNK = "short_chunk"
REJECT_HALLUCINATION = "hallucination"
REJECT_LANG = "lang"
REJECT_LOGPROB = "logprob"
REJECT_COMPRESSION = "compression"
REJECT_EMPTY = "empty_text"

# --------------- 过滤 ---------------

# 常见 ASR 转写错误修正 (大小写、专有名词)
CORRECTIONS = {
    "chatgpt": "ChatGPT",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "claude": "Claude",
    "dario": "Dario",
    "daniela": "Daniela",
    "amodei": "Amodei",
    "altman": "Altman",
    "stripe": "Stripe",
    "baidu": "Baidu",
    "palantir": "Palantir",
    "karnofsky": "Karnofsky",
    "hegseth": "Hegseth",
    "maduro": "Maduro",
    "oppenheimer": "Oppenheimer",
    "calypso": "Calypso",
    "mythos": "Mythos",
    "glasswing": "Glasswing",
    "precita": "Precita",
}

# 句首重复词清理 (ASR streaming 偶尔会重复短语)
SENTENCE_START_REPEATS = [
    r'^(I said,?\s+)I said,?\s+',
    r'^(and so,?\s+)and so,?\s+',
    r'^(but you know,?\s+)but you know,?\s+',
    r'^(so,?\s+)so,?\s+so,?\s+',
]

def postprocess(text: str) -> str:
    """修正常见 ASR 转写错误"""
    # 句首重复清理
    for pattern in SENTENCE_START_REPEATS:
        text = re.sub(pattern, r"\1", text, flags=re.IGNORECASE)

    words = text.split()
    fixed = []
    for w in words:
        low = w.lower().strip('.,!?;:')
        if low in CORRECTIONS:
            # 提取词首非字母前缀和词尾非字母后缀
            first = next((i for i, c in enumerate(w) if c.isalpha()), len(w))
            last = next((i for i, c in enumerate(reversed(w)) if c.isalpha()), len(w))
            prefix = w[:first]
            suffix = w[len(w)-last:] if last > 0 else ''
            fixed.append(prefix + CORRECTIONS[low] + suffix)
        else:
            fixed.append(w)
    return ' '.join(fixed)

def is_hallucination(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    if len(t) > 8:
        for i in range(1, min(6, len(t) // 3)):
            if t[:i] * 3 in t:
                return True
    low = t.lower()
    for p in HALLUCINATION_PHRASES:
        if p in low:
            return True
    # word-level 长句重复检测（抓 "This is a conversation about AI..." 类幻觉）
    words = low.split()
    if len(words) >= 12:
        for n in range(3, min(9, len(words) // 3 + 1)):
            ngrams = [" ".join(words[i:i+n]) for i in range(len(words) - n + 1)]
            if not ngrams:
                continue
            counts = Counter(ngrams)
            most_common, most_count = counts.most_common(1)[0]
            if most_count >= 3:
                return True
    return False

# --------------- Nemotron ASR ---------------
# (曾经这里有 save_wav — 每次推理先把 float32 量化成 int16 写临时 WAV
# 再让模型读回。现在音频数组直传 generate(见 do_transcribe),整条管线
# 零磁盘往返,且保留 float32 全精度,不再有 int16 量化损失。)

# 启动期模型加载错误（RepositoryNotFoundError / 网络 / disk） — 用这
# 个标记告诉 main() "模型加载失败"。
_model_load_failed = False
_model_load_error_msg = ""


def do_transcribe(audio, language: str = "en",
                  model: str = DEFAULT_MODEL) -> dict:
    """旧 sync API — 仅 segdir 离线评估入口会调, 走一次性 offline 推理。

    live 模式已经走 NemotronStreamRunner token streaming 路径, 不会再调这个。
    """
    return _segdir_transcribe(audio, language=language, model_path=model)


def _segdir_transcribe(audio, language: str = "auto", model_path: str = "") -> dict:
    """segdir 离线评估专用:对一段完整音频跑一次 model.generate。

    不走 streaming — 一次性跑完拿完整文本 + token 级 sentences。文本里
    的 language 由 CJK 占比推断 (跟旧的 _do_transcribe_nemotron 一致)。

    audio: float32 16kHz mono ndarray (segdir 模式从段文件读出的格式)。
    """
    import torch
    bundle = _nemotron_bundle
    if bundle is None:
        # 调用方应该先 _load_nemotron_hf — 这里 lazy load 兜底
        if not model_path:
            model_path = DEFAULT_MODEL
        bundle = _load_nemotron_hf(model_path)
    model, processor, device, dtype = bundle

    # audio 永远是 float32 16kHz ndarray (segdir 模式从段文件读出的格式)。
    # 历史曾支持 WAV 路径, 已删 — scipy 依赖也跟着去掉了。

    inputs = processor(
        audio, sampling_rate=processor.feature_extractor.sampling_rate,
        is_streaming=False, language=language or "auto", return_tensors="pt",
    ).to(device, dtype=dtype)
    # 传张量走离线编码。生成器专用于定长流式块，整段音频会触发首帧长度校验。
    with torch.inference_mode():
        out = model.generate(**inputs)
    sequences = getattr(out, "sequences", out)
    text = processor.tokenizer.decode(sequences[0], skip_special_tokens=True).strip()

    # language 推断 (CJK 比例)
    if language not in ("auto", ""):
        detected_lang = language.split("-")[0].lower()
    else:
        cjk_count = sum(1 for c in text if "一" <= c <= "鿿")
        detected_lang = "zh" if cjk_count > max(3, len(text) * 0.3) else "en"
    return {"text": text, "language": detected_lang, "avg_logprob": -0.3,
            "avg_compression": 0.0, "no_speech_prob": 0.0, "sentences": []}



def filter_result(result: dict) -> tuple:
    """判断转录结果是否通过过滤。返回 (reject_reason, postprocessed_text)，通过时 reject_reason=None"""
    text = result["text"]
    lang = result["language"]
    if not text:
        return REJECT_EMPTY, None
    # 单字幻觉：整句话就一个常见词（如 "The." "See." "You."），不是句子中有 the
    stripped = text.strip().rstrip(".!?")
    if len(stripped) <= 4 and stripped.lower() in {"the", "see", "you", "a", "oh", "so", "and", "but", "is"}:
        return REJECT_HALLUCINATION, None
    if lang not in ALLOWED_LANG:
        return REJECT_LANG, None
    if result["avg_logprob"] < MIN_LOGPROB:
        return REJECT_LOGPROB, None
    if result["avg_compression"] > MAX_COMPRESSION:
        return REJECT_COMPRESSION, None
    if is_hallucination(text):
        return REJECT_HALLUCINATION, None
    return None, postprocess(text)

# 全局 bundle = (model, processor, device, dtype)。懒加载。
_nemotron_bundle: tuple | None = None


def _load_nemotron_hf(model_path: str, *, live=False) -> tuple:
    """实时 MPS 优先半精度，CPU 和离线评估保留模型原始精度。"""
    global _nemotron_bundle
    if _nemotron_bundle is not None:
        return _nemotron_bundle
    from transformers import AutoModelForRNNT, AutoProcessor  # noqa: F401
    import torch
    print(f"[model-load] loading {model_path} (HF transformers)", flush=True)
    processor = AutoProcessor.from_pretrained(model_path)
    # 默认 lookahead=3 (= 320ms), 跟 stream_asr_eof_drain.py 一致
    if hasattr(processor, "set_num_lookahead_tokens"):
        try:
            processor.set_num_lookahead_tokens(3)
        except Exception:
            pass
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    fast = live and device == "mps" and os.getenv("WHICC_ASR_PRECISION", "").lower() != "fp32"
    for dtype in ((torch.float16, torch.float32) if fast else (torch.float32,)):
        # 从原始权重重载，不能把已降精度的模型再转回 float32。
        model = AutoModelForRNNT.from_pretrained(model_path, dtype=torch.float32)
        try:
            model.to(device=device, dtype=dtype).eval()
            if live and device == "mps":
                _warmup_nemotron((model, processor, device, dtype))
        except (RuntimeError, TypeError, ValueError) as exc:
            if dtype == torch.float32:
                raise
            print(f"[model-load] 半精度初始化失败，改用单精度: {exc}", flush=True)
            del model
            continue
        _nemotron_bundle = (model, processor, device, dtype)
        print(f"[model-load] device={device} dtype={dtype} sample_rate={processor.feature_extractor.sampling_rate}", flush=True)
        return _nemotron_bundle


def _warmup_nemotron(bundle) -> None:
    """用静音首块检查当前精度并预热 Metal 内核。"""
    model, processor, device, dtype = bundle
    import torch
    samples = np.zeros(int(SAMPLE_RATE * 0.5), dtype=np.float32)
    inputs = processor(
        samples, sampling_rate=processor.feature_extractor.sampling_rate,
        is_streaming=True, is_first_audio_chunk=True,
        language="auto", return_tensors="pt",
    ).to(device, dtype=dtype)
    first_chunk = inputs.input_features[:, :processor.num_mel_frames_first_audio_chunk, :]

    def first_only():
        yield first_chunk

    with torch.inference_mode():
        model.generate(input_features=first_only(), **{
            k: v for k, v in inputs.items() if k != "input_features"
        }, max_new_tokens=1)
    print("[model-load] warmup done", flush=True)


def _unload_nemotron():
    """清空 bundle (热重启 / 卸载模型用)。"""
    global _nemotron_bundle
    _nemotron_bundle = None


def _prompt_language(processor, requested):
    """界面保存小写语言代码，模型使用 zh-CN 等区分大小写的键。"""
    supported = {key.lower(): key for key in processor.prompt_dictionary}
    code = requested.lower().replace("_", "-")
    if code == "zh":
        code = "zh-cn"
    if code not in supported:
        print(f"[asr] 模型不支持 {requested}，使用自动检测", flush=True)
    return supported.get(code, "auto")


class StreamUpdate(NamedTuple):
    text: str
    sample: int
    reason: str = ""


def _caption_streamer(runner):
    """保留 HF 的分词和中日韩字符处理，直接投递给主线程。"""
    from transformers import TextStreamer

    class CaptionStreamer(TextStreamer):
        last_change = 0
        after_pause = False

        def put(self, value):
            # RNN-T 的空白帧没有文字，重复解码整个会话会越来越慢。
            if value.numel() == 1 and value.item() == runner.model.config.blank_token_id:
                return
            self.last_change = runner.processed_samples
            runner.waiting_for_word = True
            super().put(value)

        def _publish(self, text, reason=""):
            if self.after_pause:
                # 上句已按停顿提交。后到的标点不能变成下一句的开头，保留 .5 等小数。
                text = re.sub(r"^\s*(?:[。！？!?，,；;：:]+|\.(?![.0-9]))\s*", "", text)
                if text.strip():
                    self.after_pause = False
            if text or reason:
                runner._token_queue.put(StreamUpdate(text, runner.processed_samples, reason))

        def on_finalized_text(self, text, stream_end=False):
            self._publish(text)

        def flush_idle(self):
            # 英文末词默认要等下一个空格。模型持续收到静音时，只推进已显示
            # 的位置，保留分词和编码上下文，下一次 put/end 就不会重发它。
            if not self.last_change or runner.processed_samples - self.last_change < SAMPLE_RATE * PAUSE_CUT_MIN:
                return
            self.last_change = 0
            text = self.tokenizer.decode(self.token_cache, **self.decode_kwargs)
            tail = text[self.print_len:]
            runner.waiting_for_word = False
            if not tail.endswith("\ufffd"):
                self.print_len = len(text)
                self._publish(tail, "pause")
                self.after_pause = True

    return CaptionStreamer(runner.processor.tokenizer, skip_special_tokens=True)


class NemotronStreamRunner:
    """一个后台线程串行运行模型。断帧时只重开解码会话，不重启采集。"""

    def __init__(self, ring, source_done: threading.Event, language="auto"):
        if _nemotron_bundle is None:
            raise RuntimeError("NemotronStreamRunner: _nemotron_bundle not loaded")
        self.model, self.processor, self.device, self.dtype = _nemotron_bundle
        self.language = language
        self.ring = ring
        self.source_done = source_done
        self.processed_samples = 0
        self.finished_samples = 0
        self.waiting_for_word = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._token_queue: queue_mod.Queue[StreamUpdate | None] = queue_mod.Queue()
        self.error = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="nemotron-stream")
        self._thread.start()

    def stop(self) -> None:
        """仅在正常收尾超时时强制打断。"""
        self._stop.set()
        self.ring.notify_waiters()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        try:
            import torch
            with torch.inference_mode():
                while not self._stop.is_set():
                    origin = self.processed_samples
                    reason = self._session(origin)
                    if reason in ("stop", "eof"):
                        break
                    if self.processed_samples <= origin:
                        raise RuntimeError("识别会话未消费音频")
                    self.waiting_for_word = False
                    self.ring.trim(self.processed_samples)
                    self._token_queue.put(StreamUpdate("", self.processed_samples, reason))
        except Exception as exc:
            self.error = exc
            print(f"[asr] 推理失败: {exc}", file=sys.stderr, flush=True)
        finally:
            self._token_queue.put(None)

    def _session(self, origin: int) -> str:
        proc = self.processor
        sr = proc.feature_extractor.sampling_rate
        hop = proc.feature_extractor.hop_length
        stride = proc.num_mel_frames_per_audio_chunk * hop
        first_end = origin + proc.num_samples_first_audio_chunk
        limit, reason = self.ring.wait_chunk(origin, first_end, self.source_done, self._stop)
        if reason == "overflow":
            self.processed_samples = limit
            return reason
        if limit <= origin:
            return reason
        first = proc(
            self.ring.read(origin, first_end, limit=limit), sampling_rate=sr,
            is_streaming=True, is_first_audio_chunk=True,
            language=self.language, return_tensors="pt",
        ).to(self.device, dtype=self.dtype)
        streamer = _caption_streamer(self)

        def chunks():
            nonlocal limit, reason
            self.processed_samples = limit
            yield first.input_features[:, :proc.num_mel_frames_first_audio_chunk, :]
            start = origin + proc.num_mel_frames_first_audio_chunk * hop - proc.feature_extractor.n_fft // 2
            while not self._stop.is_set():
                # 真正到达 EOF 或断帧时，先提交残块，再补足一个右上下文。
                # 补零不写回 ring，也不计入下一句的时间轴。
                end = start + proc.num_samples_per_audio_chunk
                if reason and end - stride >= limit + stride:
                    return
                if not reason:
                    streamer.flush_idle()
                    self.finished_samples = self.processed_samples
                    limit, reason = self.ring.wait_chunk(origin, end, self.source_done, self._stop)
                    if reason in ("stop", "overflow"):
                        return
                wav = self.ring.read(start, end, limit=limit)
                inputs = proc(
                    wav, sampling_rate=sr, is_streaming=True, is_first_audio_chunk=False,
                    language=self.language, return_tensors="pt",
                ).to(self.device, dtype=self.dtype)
                self.processed_samples = limit
                yield inputs.input_features
                # HF 持续积累编码帧和分词缓存。长会话只在已提交且整块无声处释放。
                if (not reason and limit - origin >= 60 * sr and not streamer.last_change
                        and not np.any(wav)):
                    reason = "silence"
                    return
                start += stride
                self.ring.trim(min(start, limit))

        self.model.generate(input_features=chunks(), streamer=streamer, **{
            k: v for k, v in first.items() if k != "input_features"
        })
        if reason == "overflow":
            self.processed_samples = limit
        self.finished_samples = self.processed_samples
        if self._stop.is_set():
            return "stop"
        if not reason:
            raise RuntimeError("模型在音频结束前意外退出")
        return reason


# --------------- 流式切句决策 ---------------
#
# Nemotron streaming 主循环的切句决策在 decide_stream_cut (纯函数, 可离线
# 测试); main() 里的 _try_cut 在"收到 token"和"没等到 token"两处调它。
# 设计参考学术共识: 标点 + 停顿 + 软上限 多信号联合判断, 单信号不可靠
# (纯停顿会切碎思考停顿; 纯标点会漏切)。
#
# 语速自适应: 滑动窗口最近 5s emit 字符数 / 5 = chars/sec。
#   < 5   慢语速 (老年人 / 演讲) — 硬上限放宽到 9s, 软 6s
#   5-15  中等 (默认)              — 硬 7.5s, 软 4.6s
#   > 15  快语速 (讨论 / 朗读)    — 硬 5s, 软 3s

def _record_speed(window: "deque", now_mono: float, char_delta: int) -> None:
    """记录一次 emit 的字符数到滑动窗口;过期样本丢弃。"""
    window.append((now_mono, char_delta))
    cutoff = now_mono - 5.0
    while window and window[0][0] < cutoff:
        window.popleft()


def _current_speed(window: "deque", now_mono: float) -> float:
    """滑动窗口 5s 的字符/秒速率。空窗口返 0。

    修正: 至少用 1s 的 span 计算, 避免单 token 突刺 (span 0.05s → 速率放大 20 倍)
    把中等语速误判为快语速 — 这会让 4.6s 软上限被异常收紧到 3s。
    """
    cutoff = now_mono - 5.0
    # 顺手清理过期
    while window and window[0][0] < cutoff:
        window.popleft()
    if not window:
        return 0.0
    span = max(now_mono - window[0][0], 1.0)  # 至少 1s 跨度, 防突刺
    return sum(c for _, c in window) / span


def _speed_thresholds(speed_chars_per_sec: float,
                      default_soft: float, default_hard: float,
                      default_soft_chars: int, default_hard_chars: int) -> tuple:
    """根据语速返回 (soft_limit_sec, hard_limit_sec, soft_chars, hard_chars)。

    经验区间 (基于你的设计稿):
      慢 (< 5 char/s):  软 6.0s / 硬 9.0s,  软 60字 / 硬 120字
      中 (5-15):        软 4.6s / 硬 7.5s,  软 45字 / 硬 90字
      快 (> 15):        软 3.0s / 硬 5.0s,  软 30字 / 硬 60字
    """
    if speed_chars_per_sec < 5:
        return 6.0, 9.0, 60, 120
    if speed_chars_per_sec > 15:
        return 3.0, 5.0, 30, 60
    return default_soft, default_hard, default_soft_chars, default_hard_chars


# ---- 流式切句决策阈值 (decide_stream_cut 用) ----
PUNCT_PAUSE_MIN = 0.20             # 句末标点切要求 last_token 距今 ≥ 此值
PAUSE_CUT_MIN = 0.95               # 无标点时等约 3 个 320ms 块，避免长单词中途断句
MIN_CHARS_AT_PAUSE = 8             # 停顿切至少 8 字符 (避免噪声)
# 时间上限到了但找不到子句边界 (只在最后一个空格能切) 时, 再等这么久。
# 实测多数句子在上限后 0.3-1.3s 内自己收尾 ("...extremely important" +
# "in interviews."), 立刻切会留下孤零零的半句。
HARD_GRACE_SEC = 1.5
# 时间/软上限切句时的英文子句边界: 切在连词**之前** (连词归后半句)
_EN_CLAUSE_CONJ = ("but", "and", "or", "so", "because", "which", "when", "while",
                   "although", "however,", "for example,", "for instance,")


def _sentence_boundary_cut(s: str) -> int | None:
    """s (已 rstrip) 里"句号之后又来了新句子的第一个 token"时返回切点。

    只认 s[:-1] 里的最后一个强句末标点 — 结尾那个不算 (那由停顿信号决定)。
    要求标点后紧跟空白 (英文 "Interviews. More" → 在 ". " 后切), 避开
    "3.5" / "U.S."; 全角 "。！？" 后面中文不带空格, 直接放行。
    """
    for i in range(len(s) - 2, -1, -1):
        if s[i] in STRONG_END_PUNCT:
            if s[i] not in "。！？" and not s[i + 1].isspace():
                continue
            if s[i] == "." and _ends_with_abbrev(s[:i + 1]):
                continue
            return i + 1
    return None


# 字符数上限 (软 30-60 / 硬 60-120) 是按中文字数定的; 英文一个词 5-6 个字符,
# 60 字符只有十来个词, 一句正常英文就被硬切 ("...my time more" / "effectively.")。
# 非中文文本按这个倍数放宽字符上限, 真正的约束交给时间上限。
NON_CJK_CHARS_SCALE = 2.5
# 同理, 语速 (字符/秒) 折算回"中文字符"口径再分档
NON_CJK_SPEED_SCALE = 3.0


def _ends_with_abbrev(s: str) -> bool:
    """s 以 "." 结尾且前面是称谓/缩写 ("Dr." "U.S.") → True, 不当句界。"""
    if len(s) < 3 or not s.endswith("."):
        return False
    word = s[:-1].rstrip().rsplit(" ", 1)[-1].lower()
    return word in ABBREV_BEFORE_DOT or (len(word) == 1 and word.isalpha())


def _clause_cut(s: str, min_head: int) -> int | None:
    """s 里最靠后的子句边界下标; 比 min_head 靠前的不算, 找不到返 None。

    两类边界: 软标点之后 (逗号/分号归前半句), 英文并列连词之前 (连词归后半句,
    "…details, but I've…" → 切在 "but" 前)。要求整词匹配 ("or" 不命中 "world")。
    """
    best = -1
    for p in SOFT_PUNCT:
        i = s.rfind(p)
        while i >= 0 and p in ",;:" and i + 1 < len(s) and not s[i + 1].isspace():
            i = s.rfind(p, 0, i)  # 跳过 1,000、12:30 和网址
        best = max(best, i + 1)
    for conj in _EN_CLAUSE_CONJ:
        i = s.rfind(" " + conj)
        if i >= 0:
            j = i + 1 + len(conj)
            if j >= len(s) or s[j] in " ,":
                best = max(best, i + 1)
    return best if best >= min_head else None


def split_at_cut(raw: str, cut_end: int) -> tuple[str, str]:
    """把累积 buffer raw 按 cut_end (相对 raw.strip() 的下标) 切成 (final 文本, 余下)。

    余下部分必须从**未 strip 的 raw** 里取: TextStreamer 只在遇到下一个空格时才
    放出一段文本 (避免输出不完整的词), 所以每段都以空格结尾 — buffer 尾部那个
    空格是 leftover 最后一个词后面的词间空格。从 stripped 里取会把它丢掉, 下一段
    接上来两个词就粘在一起 (" Self " + "awareness " → "Selfawareness")。
    """
    lead = len(raw) - len(raw.lstrip())
    body = raw.strip()
    return body[:cut_end].rstrip(), raw[lead + cut_end:]


def decide_stream_cut(s: str, *, elapsed: float, gap: float,
                      soft_sec: float, hard_sec: float,
                      soft_chars: int, hard_chars: int,
                      min_chars_pre: int) -> tuple[int, str] | None:
    """纯函数: 给当前累积文本 s (已 rstrip) 和各路信号, 返回 (cut_end, reason)
    或 None (不切)。s[:cut_end] emit 成 final, s[cut_end:] 留在 buffer。

    调用方在"收到 token"和"没等到 token (Empty)"两处都调 — gap 是真实的
    "距上个 token 秒数", 所以停顿/句末标点切在 Empty 分支才会命中。

      1) hard_limit   — 超硬上限, 最后空格处切, 没空格就整段
      2) punct_vad    — 句末标点 + 短停; 或句号后新句子的首 token 已到
      3) pause        — 长停, 单信号
      4) soft_landing — 软上限: 软标点/连词处切; 只有空格时等到临近硬上限
    """
    n = len(s)
    if n == 0:
        return None

    # 1) HARD CUT: 优先子句边界; 没有就进宽限期等句子收尾, 宽限期满才在最后
    #    空格硬切 (字符数超限不等待 — 那是内存/行宽的硬约束)
    if elapsed >= hard_sec or n >= hard_chars:
        clause = _clause_cut(s, max(min_chars_pre, n // 3))
        if clause is not None:
            return clause, "hard_limit"
        if n >= hard_chars or elapsed >= hard_sec + HARD_GRACE_SEC:
            cut = s.rfind(" ")
            if cut < min_chars_pre:
                cut = n
            return cut, "hard_limit"

    # 2) PUNCTUATION CUT
    if s[-1] in STRONG_END_PUNCT and gap >= PUNCT_PAUSE_MIN \
            and n - 1 >= min_chars_pre and not _ends_with_abbrev(s):
        return n, "punct_vad"
    boundary = _sentence_boundary_cut(s)
    if boundary is not None and boundary >= min_chars_pre:
        return boundary, "punct_vad"

    # 3) PAUSE CUT
    if gap >= PAUSE_CUT_MIN and n >= MIN_CHARS_AT_PAUSE:
        return n, "pause"

    # 4) SOFT-LANDING CUT: 软上限到了, 有子句边界就切 (逗号后 / 英文连词前 /
    #    中文连词后); 没有边界不切, 交给 1) 的硬上限 + 宽限期
    if elapsed >= soft_sec or n >= soft_chars:
        cut = _clause_cut(s, min_chars_pre) or -1
        if cut < 0:
            for conn in SOFT_CONNECTORS:
                i = s.rfind(conn)
                if i >= 0:
                    cut = max(cut, i + len(conn))
        # cut == n 说明标点在结尾、后面还没来 token — 等下一个 token 再决定
        if min_chars_pre <= cut < n:
            return cut, "soft_landing"
    return None


# 模块级常量 — 流式切句的弱信号集合, main() 里直接复用。
# 软标点: Nemotron streaming emit 时常用这些当软停顿 (而不是真句末)
# 半角 + 全角都要: 中文 partial 里只有全角标点, 旧集合缺 "，；：" 时中文长句
# 在软/硬上限处找不到子句边界, 只能整段切。
SOFT_PUNCT = "、,;:，；："
# 中文连接词: 模型 streaming 中"然后 / 就是 / 那个"之类频繁出现,
# 是天然切句点 (buffer 在连词前停下, 在那里切读起来自然)
SOFT_CONNECTORS = ("然后", "就是", "那个", "这个", "其实", "所以", "因为",
                   "但是", "而且", "如果", "虽然", "不过", "可能",
                   "啊", "嘛", "吧", "呢", "哦", "嗯", "哈")


# --------------- 语言检测 ---------------

CJK_OBSERVE_LOW = 0.3    # 进入观察区 (Nemotron 中文场景下保留用,不再触发切后端)

def _cjk_ratio(text: str) -> float:
    """返回文本中 CJK 字符的占比（用于中文观察区阈值判断）"""
    if not text:
        return 0.0
    cn_count = sum(1 for c in text if '一' <= c <= '鿿')
    return cn_count / len(text)

# --------------- 增量去重 ---------------

# --------------- 软最大值断句辅助 ---------------

SENTENCE_END_PUNCT = set("。！？.!?")
MID_PUNCT = set("，、；：,;:")  # 中间标点：文字过长时也可作为切割点
SOFT_MAX_MIN_CHARS = 35  # 文字超过此长度时，中间标点也可切割
SOFT_MAX_ASR_COOLDOWN = 0.6  # 软最大值 ASR 重试冷却（秒）

def find_audio_split_sec(text: str, total_sec: float, segments: list | None = None,
                         punct_set: set | None = None,
                         min_char_pos: int = 0) -> float:
    """找到 text 中 min_char_pos 之后最后一个标点对应的音频时间位置（秒）。
    优先使用 ASR segments 时间戳（精确），否则按字符比例估算。
    返回 0 表示没找到标点，不应分割。
    punct_set: 要搜索的标点集合，默认 SENTENCE_END_PUNCT
    min_char_pos: 忽略此位置之前的标点（避免切太短）
    """
    if punct_set is None:
        punct_set = SENTENCE_END_PUNCT
    last_punct_pos = -1
    for i in range(len(text) - 1, min_char_pos - 1, -1):
        if text[i] in punct_set:
            last_punct_pos = i
            break
    if last_punct_pos < 0:
        return 0.0

    # 方案 A: 用 ASR segments 时间戳 (精确)
    if segments:
        char_pos = 0
        for seg in segments:
            seg_text = seg.get("text", "")
            seg_start = char_pos
            seg_end = char_pos + len(seg_text)
            if last_punct_pos >= seg_start and last_punct_pos < seg_end:
                return seg.get("end", 0.0)
            char_pos = seg_end
        # fallback：标点在最后一个 segment
        if segments:
            return segments[-1].get("end", total_sec)

    # 方案 B：字符比例估算
    return total_sec * (last_punct_pos + 1) / len(text)

# --------------- 段文件消费 ---------------

def read_segments(next_seg: int) -> tuple[list[bytes], int]:
    """读取所有可用段文件，返回 (数据列表, 下一个序号)"""
    chunks = []
    while True:
        path = os.path.join(SEG_DIR, f"seg-{next_seg:06d}.pcm")
        if not os.path.exists(path):
            break
        try:
            with open(path, "rb") as f:
                data = f.read()
            os.unlink(path)
        except (OSError, IOError):
            break
        if data:
            chunks.append(data)
        next_seg += 1
    return chunks, next_seg

def drain_audio_queue(q: "queue_mod.Queue",
                      first_timeout: float) -> list[np.ndarray]:
    """live 模式(system/mic)的读取路径:直接消费 AudioSource.queue。

    阻塞至多 first_timeout 等首个 chunk,拿到后无等待排空当前可用的
    全部 chunks。chunk 到达即返回(采集回调粒度 ~0.1s),替代旧的
    SegDirWriter→/tmp 段文件→read_segments 磁盘往返(1s 段聚合 +
    0.15s 轮询,每段最多 +1.15s 延迟,且 /tmp 被系统清理会断链)。

    SENTINEL(None) = 当前 source 流结束(audio swap 时旧 source 冲刷
    完毕)——丢弃并停止 drain,下一轮主循环读到的是(swap 后的)新
    source.queue。
    """
    chunks: list[np.ndarray] = []
    try:
        first = q.get(timeout=first_timeout)
        if first is None:
            return chunks
        chunks.append(first)
        while True:
            nxt = q.get_nowait()
            if nxt is None:
                break
            chunks.append(nxt)
    except queue_mod.Empty:
        pass
    return chunks

# --------------- Event Logger ---------------

class EventLogger:
    """JSONL 结构化事件日志器"""

    def __init__(self, path: str):
        self.path = path
        # 两个文件的监听回调顺序不固定。同一句的草稿和定稿共享一个可排序的键。
        self._next_key()
        if path:
            dirname = os.path.dirname(path)
            if dirname:
                os.makedirs(dirname, exist_ok=True)
            self._f = open(path, "a", encoding="utf-8")
        else:
            self._f = None

    def write(self, event: dict):
        if self._f:
            self._f.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._f.flush()

    def log_status(self, status: str, **extra):
        event = {"event_type": "status", "status": status}
        event.update(extra)
        self.write(event)

    def log_reject(self, seg_start, seg_end, audio_start_sec, audio_end_sec, chunk_sec,
                   submit_wall_time, prompt_mode, prompt_chars, reject_reason,
                   submit_reason="", buffered_sec=0, speech_sec=0,
                   trailing_silence_sec=0, prompt_hash="", tail_source_chars=0,
                   language="", avg_logprob=0, avg_compression=0, no_speech_prob=0,
                   text=""):
        self.write({
            "event_type": "reject",
            "text": text,
            "seg_start": seg_start,
            "seg_end": seg_end,
            "audio_start_sec": round(audio_start_sec, 3),
            "audio_end_sec": round(audio_end_sec, 3),
            "chunk_sec": round(chunk_sec, 3),
            "submit_wall_time": round(submit_wall_time, 3),
            "prompt_mode": prompt_mode,
            "prompt_chars": prompt_chars,
            "reject_reason": reject_reason,
            "submit_reason": submit_reason,
            "buffered_sec": round(buffered_sec, 3),
            "speech_sec": round(speech_sec, 3),
            "trailing_silence_sec": round(trailing_silence_sec, 3),
            "prompt_hash": prompt_hash,
            "tail_source_chars": tail_source_chars,
            "language": language,
            "avg_logprob": round(avg_logprob, 4),
            "avg_compression": round(avg_compression, 4),
            "no_speech_prob": round(no_speech_prob, 4),
            "accepted": False,
        })

    def log_final(self, seg_start, seg_end, audio_start_sec, audio_end_sec, chunk_sec,
                  submit_wall_time, final_wall_time, transcribe_ms,
                  prompt_mode, prompt_chars, text,
                  submit_reason="", buffered_sec=0, speech_sec=0,
                  trailing_silence_sec=0, prompt_hash="", tail_source_chars=0,
                  asm_ms=0, postproc_ms=0,
                  language="", avg_logprob=0, avg_compression=0, no_speech_prob=0):
        event = {
            "event_type": "final",
            "source_key": self.source_key,
            "seg_start": seg_start,
            "seg_end": seg_end,
            "audio_start_sec": round(audio_start_sec, 3),
            "audio_end_sec": round(audio_end_sec, 3),
            "chunk_sec": round(chunk_sec, 3),
            "submit_wall_time": round(submit_wall_time, 3),
            "final_wall_time": round(final_wall_time, 3),
            "transcribe_ms": round(transcribe_ms, 1),
            "asm_ms": round(asm_ms, 1),
            "postproc_ms": round(postproc_ms, 1),
            "relative_confirm_latency_sec": round(final_wall_time - submit_wall_time, 3),
            "prompt_mode": prompt_mode,
            "prompt_chars": prompt_chars,
            "submit_reason": submit_reason,
            "buffered_sec": round(buffered_sec, 3),
            "speech_sec": round(speech_sec, 3),
            "trailing_silence_sec": round(trailing_silence_sec, 3),
            "prompt_hash": prompt_hash,
            "tail_source_chars": tail_source_chars,
            "text": text,
            "language": language,
            "avg_logprob": round(avg_logprob, 4),
            "avg_compression": round(avg_compression, 4),
            "no_speech_prob": round(no_speech_prob, 4),
            "accepted": True,
        }
        self.write(event)
        self._next_key()

    def _next_key(self):
        self.source_key = f"asr-{time.monotonic_ns()}"
        self.has_partial = False

    def discard_partial(self):
        if self.has_partial:
            self.write({"event_type": "discard", "source_key": self.source_key})
            self._next_key()

    def log_partial(self, seg_start: int, seg_end: int,
                    audio_start_sec: float, audio_end_sec: float,
                    text: str):
        self.has_partial = True
        self.write({
            "event_type": "partial",
            "source_key": self.source_key,
            "seg_start": seg_start,
            "seg_end": seg_end,
            "audio_start_sec": round(audio_start_sec, 3),
            "audio_end_sec": round(audio_end_sec, 3),
            "text": text,
            "accepted": False,
        })

    def close(self):
        if self._f:
            self._f.close()

# --------------- Metrics ---------------

class Metrics:
    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.chunks = 0
        self.rejects = 0
        self.total_transcribe_ms = 0.0
        self.total_chunk_sec = 0.0
        self.last_report = time.monotonic()

    def record(self, transcribe_ms: float, chunk_sec: float):
        if not self.enabled:
            return
        self.chunks += 1
        self.total_transcribe_ms += transcribe_ms
        self.total_chunk_sec += chunk_sec
        now = time.monotonic()
        if now - self.last_report >= 30:
            self.report()
            self.last_report = now

    def record_reject(self):
        if self.enabled:
            self.rejects += 1

    def report(self):
        if not self.enabled or self.chunks == 0:
            return
        avg_t = self.total_transcribe_ms / self.chunks / 1000
        avg_c = self.total_chunk_sec / self.chunks
        print(f"\n[stats] chunks={self.chunks} rejects={self.rejects} "
              f"avg_transcribe={avg_t:.1f}s avg_chunk={avg_c:.1f}s",
              file=sys.stderr, flush=True)

# --------------- 主循环 ---------------

def main():
    parser = argparse.ArgumentParser(description="whicc - 系统音频实时语音识别")
    # 原有参数
    parser.add_argument("--save-wav", metavar="DIR", help="[未实现] 保存每个 chunk 的 WAV 到指定目录")
    parser.add_argument("--dump-raw", action="store_true", help="stderr 输出 ASR 原始结果")
    parser.add_argument("--dump-filtered", action="store_true", help="stderr 输出过滤后结果")
    parser.add_argument("--stats", action="store_true", help="输出性能指标摘要")
    # 新增：扫参参数
    parser.add_argument("--run-id", default="local", help="运行 ID，用于输出目录命名")
    parser.add_argument("--min-chunk-sec", type=float, default=MIN_CHUNK_SEC)
    parser.add_argument("--max-chunk-sec", type=float, default=MAX_CHUNK_SEC)
    parser.add_argument("--overlap-sec", type=float, default=OVERLAP_SEC)
    parser.add_argument("--silence-threshold", type=float, default=SILENCE_THRESHOLD)
    parser.add_argument("--silence-submit-sec", type=float, default=SILENCE_SUBMIT_SEC)
    parser.add_argument("--no-speech-threshold", type=float, default=NO_SPEECH_THRESHOLD)
    parser.add_argument("--temperature", default="0.0", help="温度，逗号分隔，如 '0.0' 或 '0.0,0.2'")
    parser.add_argument("--prompt-mode", choices=[PROMPT_MODE_FIXED, PROMPT_MODE_TAIL, PROMPT_MODE_NONE],
                        default=PROMPT_MODE_TAIL, help="prompt 策略（默认 tail）")
    parser.add_argument("--prompt-tail-chars", type=int, default=160, help="tail 模式截取确认文本字符数")
    parser.add_argument("--initial-prompt", default=INITIAL_PROMPT, help="ASR initial_prompt 基底文本")
    parser.add_argument("--language", default="auto", help="源语言（默认 auto，Nemotron 自识别）")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"ASR 模型 ID 或本地路径（默认 {DEFAULT_MODEL}，"
                             f"但优先级低于 --model-state）")
    parser.add_argument("--model-state", default="",
                        help="[BackendLauncher 内部用] model_state.json 路径，"
                             "其中的 current_model 覆盖 --model")
    parser.add_argument("--models-dir", default="",
                        help="[BackendLauncher 内部用] 本地模型目录（~/Library/.../whicc/models/）")
    # 新增：结构化输出
    parser.add_argument("--events-jsonl", metavar="FILE", help="JSONL 事件日志路径")
    parser.add_argument("--output-text", metavar="FILE", help="final-only 输出文件路径")
    parser.add_argument("--audio-bin", default=AUDIO_BIN, help="音频捕获二进制路径（audiotee）")
    parser.add_argument("--audio-source", default="system",
                        choices=["system", "mic", "segdir"],
                        help="音频源:system=截取系统声音(默认,audiotee),"
                             "mic=麦克风(sounddevice),"
                             "segdir=轮询 SEG_DIR 段文件(离线评估,"
                             "由 tools/whicc_file_audio.py 等外部进程投喂)")
    parser.add_argument("--mic-device", default=None,
                        help="麦克风设备索引或名字(传给 sounddevice);默认系统默认")
    # --dual-model 已废弃,保留解析以兼容老启动脚本,但打印警告。
    parser.add_argument("--dual-model", action="store_true",
                        help="已废弃,无作用。")
    parser.add_argument("--lang-config", help="应用的语言和采集设置文件")
    args = parser.parse_args()
    swap_requested = False

    def request_swap(_signum, _frame):
        # 信号可能打断任意一次加锁或写日志，只做标记。
        nonlocal swap_requested
        swap_requested = True

    signal.signal(signal.SIGHUP, request_swap)

    def read_preferences():
        path = args.lang_config or "/tmp/whicc-out/lang_config.json"
        try:
            with open(path, encoding="utf-8") as f:
                settings = json.load(f)
            return settings if isinstance(settings, dict) else {}
        except (OSError, ValueError):
            return {}

    if args.lang_config:
        settings = read_preferences()
        mode = settings.get("audio_source")
        if args.audio_source != "segdir" and mode in ("system", "mic"):
            args.audio_source = mode
        if isinstance(settings.get("source_lang"), str):
            args.language = settings["source_lang"] or "auto"
    if args.dual_model:
        print("[warn] --dual-model 已废弃,忽略此参数。", file=sys.stderr, flush=True)

    # 解析模型路径：优先级 model_state.json > --model 参数 > 内置默认
    # 与 review #1/#3 修过的 lang_config 模式一致——只动自己关心的字段。
    # models_dir 来源：--models-dir > model_state.json > 老项目内 MODEL_DIR（兜底）
    state = read_model_state(args.model_state) if args.model_state else {}
    models_dir = args.models_dir or resolve_models_dir(state, MODEL_DIR)
    if state:
        args.model = resolve_model_id(state)
        print(f"[model-state] 启动主模型={args.model} "
              f"(non_chinese_asr 槽位 > current_model > 默认)", flush=True)
    resolved_model = args.model

    def _local_model_path(model_id: str) -> str:
        # 之前用老 MODEL_DIR（项目内 ../models/）拼路径，导致 --models-dir
        # 形同虚设。修：用上面算出的 models_dir（--models-dir > model_state > 兜底）。
        return os.path.join(models_dir, model_id.replace("/", "--"))

    # 启动候选链(打包模式):主槽 → 内置默认。主槽模型残缺
    # (下载中断,只有 config/tokenizer 没权重)时自动用下一个**完整**的
    # 本地模型顶上 — 之前 os.path.isdir 就当"本地模型存在",加载必失败,
    # 后端退出,用户已下载完好的另一个模型从没被试过,"说什么都没字幕"。
    model_candidates = [args.model, DEFAULT_MODEL]  # 仅 Nemotron 中文/英文都同一模型

    no_complete_local_model = False
    local_model = _local_model_path(args.model)
    if _is_model_complete(local_model):
        resolved_model = local_model
        print(f"使用本地模型: {resolved_model}", flush=True)
    elif os.path.isdir(args.model):
        # CLI 直接传本地目录(离线评估场景),尊重用户,不做完整性把关
        resolved_model = args.model
        print(f"使用本地模型: {resolved_model}", flush=True)
    elif state or args.model_state:
        # 打包模式:主槽不可用 → 候选链找完整的顶上。不回退成 HF ID —
        # 那会让 transformers 绕开 app 的下载管理直接联网拉 1GB+,启动卡死;
        # 模型下载统一归 model_downloader 管。
        if os.path.isdir(local_model):
            print(f"[model-state] 主模型残缺(未下载完),跳过: {local_model}",
                  flush=True)
        fb_id = next((cid for cid in model_candidates[1:]
                      if _is_model_complete(_local_model_path(cid))), None)
        if fb_id is not None:
            resolved_model = _local_model_path(fb_id)
            print(f"[model-state] 降级到已下载完的模型: {fb_id}", flush=True)
        else:
            # 没有任何完整本地模型 — logger 建立后统一 exit 3(等模型),
            # BackendLauncher 监控会弹"去设置页下载"指引。
            no_complete_local_model = True
    else:
        print(f"使用 HF 模型: {resolved_model}", flush=True)

    # 自动应用模型预设（CLI 参数优先，预设做默认值）
    preset = None
    for name, p in MODEL_PRESETS.items():
        if name in resolved_model:
            preset = p
            break
    if preset:
        if args.no_speech_threshold == 0.45:  # 还是默认值，用预设覆盖
            args.no_speech_threshold = preset["no_speech"]
        if args.min_chunk_sec == 2.0:
            args.min_chunk_sec = preset["min_chunk"]
        if args.max_chunk_sec == 5.5:
            args.max_chunk_sec = preset["max_chunk"]
        print(f"  预设: no_speech={args.no_speech_threshold}, chunk={args.min_chunk_sec}-{args.max_chunk_sec}s", flush=True)

    # 只 Nemotron 后端
    print(f"  后端: Nemotron (单模型路线)", flush=True)

    # 音频源:
    #  - system/mic: 采集线程写 AudioRing，推理线程按样本读取
    #  - segdir:     外部进程写 SEG_DIR 段文件(tools/whicc_file_audio.py
    #                离线评估),主循环轮询 read_segments() — 文件协议只保留
    #                在这条评估入口
    from audio import make_source
    use_segdir = args.audio_source == "segdir"
    audio_source = None
    if not use_segdir:
        audio_source = make_source(
            mode=args.audio_source,
            audiotee_path=args.audio_bin,
            mic_device=args.mic_device,
        )

    # 初始化日志器（在模型加载前，这样 status 事件能被 overlay 接收）
    logger = EventLogger(args.events_jsonl)
    logger.log_status("loading_model")

    if no_complete_local_model:
        # 主槽/中文槽/默认全都没下载完 — 音频采集还没 start,直接退。
        # exit 3 = "等模型",BackendLauncher 按 code 弹下载指引,
        # 检测到新 .complete 出现后自动重启(见 waitedResourceReady)。
        print("[model-load] 本地无完整 ASR 模型(主槽/中文槽/默认均未下载完)",
              file=sys.stderr, flush=True)
        print("[model-load]   请在 macui 设置 → 模型 页下载", file=sys.stderr,
              flush=True)
        logger.log_status("model_load_failed")
        logger.log_status("no complete local model")
        sys.exit(3)

    # ── 启动加速: 音频采集先行 ──
    # 采集在模型加载/warmup(共 3-5s)期间并行进行,音频进 source.queue
    # 积累(容量 ~20s,远大于加载时长)。主循环开始时已有存量音频可
    # 处理 → 首条字幕出现时间提前 ≈ 整个模型加载时长。
    # 之前的顺序是 加载模型 → warmup → 启动采集,用户开 app 后说的
    # 前几秒话全部丢失。
    # status 事件序列(loading_model → ready → listening)保持不变,
    # macui 的 banner 逻辑无感知。
    if not use_segdir:
        try:
            audio_source.start()
        except RuntimeError as e:
            print(f"音频源启动失败: {e}", file=sys.stderr)
            sys.exit(1)

    def _exit_with_audio_cleanup(code: int):
        """模型加载失败退出前把已启动的采集收干净
        (audiotee 子进程 / sounddevice stream)。"""
        if audio_source is not None:
            try:
                audio_source.stop()
            except Exception:  # noqa: BLE001
                pass
        sys.exit(code)

    #   whicc.py 不应该 crash 整个进程。加载失败时沿候选链找下一个
    #   路径不同且完整的本地模型 — 之前 fallback 固定指回 nemotron
    #   默认路径,主模型本身就是 nemotron 时等于原地重试,必然二次
    #   失败 → 后端退出。
    fallback_used = False
    try:
        print("正在加载 Nemotron ASR 模型...", flush=True)
        _load_nemotron_hf(resolved_model, live=not use_segdir)
    except Exception as e1:
        fallback_used = True
        fallback_path = next(
            (p for p in (_local_model_path(cid) for cid in model_candidates)
             if p != resolved_model and _is_model_complete(p)), None)
        if fallback_path is not None:
            print(f"[fallback] 主模型加载失败,切到本地 Nemotron: "
                  f"{fallback_path}", flush=True)
            try:
                _load_nemotron_hf(fallback_path, live=not use_segdir)
                resolved_model = fallback_path
                logger.log_status("model_fallback")
            except Exception as e2:
                # 连 fallback 都失败 — 致命错误, 但仍然 log 给 macui,
                # 不让进程静默 crash。
                print(
                    f"[model-load] FATAL both primary and fallback "
                    f"model load failed: {e2}",
                    file=sys.stderr,
                    flush=True,
                )
                logger.log_status("model_load_failed")
                logger.log_status(str(e2))
                # 不 raise — 让 whicc.py 干净退出留下 log 痕迹,
                # macui 能读到 model_load_failed status 提示用户。
                # exit 3 = "等模型"(未下载/残缺),不是程序故障 —
                # BackendLauncher 监控按 code 区分:3 → 提示用户去下载
                # + 检测到模型下载完成后立即重启;其他 → 崩溃重启。
                _exit_with_audio_cleanup(3)
        else:
            # 没有其他完整本地模型可退 → 让用户去 macui 下载
            print(f"[model-load] 主模型加载失败且无其他完整本地模型: {e1}",
                  file=sys.stderr, flush=True)
            print(f"[model-load]   请在 macui 设置里下载模型",
                  file=sys.stderr, flush=True)
            logger.log_status("model_load_failed")
            logger.log_status(str(e1))
            _exit_with_audio_cleanup(3)  # 3 = 等模型,见上方注释

    if fallback_used:
        print(f"[model-load] fallback 成功,继续运行", flush=True)

    language = _prompt_language(_nemotron_bundle[1], args.language)

    # 注:BackendLauncher.waitForASRReady 扫日志找"模型就绪"关键词,
    # 这行文案不要改。音频采集已在模型加载前启动(启动加速),这里
    # 只是宣告主循环即将开始消费。
    print("模型就绪。启动系统音频捕获...\n", flush=True)
    logger.log_status("ready")

    text_out = open(args.output_text, "w", encoding="utf-8") if args.output_text else None

    metrics = Metrics(args.stats)

    # 离线投喂可能早于模型加载完成，不能在这里清空已经写好的音频。
    logger.log_status("listening")

    # 切换时先启动新采集，旧 runner 读完尾音后再交接，避免并发调用同一模型。
    pending_source = None
    elapsed_audio = 0.0
    current_sample = 0

    def prepare_swap():
        mode = read_preferences().get("audio_source")
        if mode not in ("system", "mic") or mode == audio_source.label:
            return None
        candidate = make_source(mode=mode, audiotee_path=args.audio_bin,
                                mic_device=args.mic_device)
        try:
            candidate.start()
        except Exception as exc:
            try:
                candidate.stop()
            except Exception as cleanup_error:
                print(f"[audio] 清理失败: {cleanup_error}", file=sys.stderr)
            logger.log_status(f"audio swap to {mode} failed: {exc}",
                              audio_source=audio_source.label, status_color="red")
            return None
        try:
            audio_source.stop()
        except Exception as exc:
            audio_source.shutdown()
            print(f"[audio] 旧音频源停止失败: {exc}", file=sys.stderr)
        return candidate

    next_seg = 0            # segdir 模式的段文件游标

    # ---- 流式主循环状态 ----
    # NemotronStreamRunner 后台线程持续跑 model.generate, 主线程靠拉 token 推进。
    # 这里的状态都是"已经识别但还没切句"的累积文本 + 音频时间锚点。
    runner: NemotronStreamRunner | None = None
    token_buffer = ""              # 当前累积 partial 文本 (从 0 到最近的强句末标点)
    last_partial_emit_len = 0      # 上次 emit partial 时 token_buffer 长度
    seg_counter = 0                # 已 emit final 段号 (final events 用)
    partial_counter = 0            # 已 emit partial 序号 (partial events 用, 用于排序)
    last_partial_emit_at = 0.0     # 上次 emit partial 的 monotonic 时间
    PARTIAL_EMIT_COOLDOWN_SEC = 0.12  # 显示节流，翻译请求仍由翻译端独立限频

    # ---- 切句决策的阈值 (决策本身在 decide_stream_cut) ----
    # 四条规则按优先级: 硬上限 / 句末标点+停顿 或 句界 / 长停 / 软上限处的
    # 子句边界。停顿信号只有在"没等到 token"时才是真的 (见 _try_cut)。
    #
    # 语速自适应: 滑动窗口 5s 内 emit 的 char 数算速率, 动态调整上限 —
    # 慢语速放宽 (5-9s), 快语速收紧 (3-5s), 中等 (4.6s)。英文的语速和字符数
    # 在 _try_cut 里折算过 (NON_CJK_*), 这里的 DEFAULT_* 是中文口径。
    buffer_start_at = 0.0              # 按已处理音频的秒数计时
    last_token_at = 0.0                # 上次收到 token 时间 (停顿信号)
    # 中等语速档的默认值 — 实际值由 _speed_thresholds() 按语速动态算
    DEFAULT_SOFT_LIMIT_SEC = 4.6       # 软上限 (秒)
    DEFAULT_HARD_LIMIT_SEC = 7.5       # 硬上限 (秒)
    DEFAULT_SOFT_CHARS = 45            # 软上限 (字符) — 字幕单行可读上限
    DEFAULT_HARD_CHARS = 90            # 硬上限 (字符) — 远超此值必须切
    # PUNCT_PAUSE_MIN / PAUSE_CUT_MIN / MIN_CHARS_AT_PAUSE 是模块级常量
    # (decide_stream_cut 要用), 这里不再重复定义。
    # 语速滑动窗口: 最近 5 秒 emit 的字符数
    SPEED_WINDOW_SEC = 5.0
    speed_window: deque[tuple[float, int]] = deque()  # (monotonic_time, char_count)
    # EOF drain 时仍在跑的 runner — 等 _token_queue 收 None 哨兵再退出
    drain_grace_sec = 5.0          # stop 后等 runner 把尾巴推完

    # 启动 NemotronStreamRunner (live 模式才有 audio_source)
    if audio_source is not None:
        try:
            runner = NemotronStreamRunner(
                ring=audio_source.ring,
                source_done=audio_source.source_done, language=language,
            )
            runner.start()
            print("[asr] NemotronStreamRunner 启动", flush=True)
        except Exception as e:
            print(f"[asr] runner 启动失败: {e}", file=sys.stderr, flush=True)
            _exit_with_audio_cleanup(1)

    # ---- segdir 离线评估入口 ----
    # 直接读段文件 → 拼成完整 float32 ndarray → _segdir_transcribe →
    # emit final。segdir 模型跟 live 是同一个 bundle (_load_nemotron_hf 已加载)。
    if use_segdir:

        def _segdir_loop() -> None:
            nonlocal next_seg, seg_counter
            samples_ingested = 0
            while True:
                raw_segs, next_seg = read_segments(next_seg)
                if not raw_segs:
                    # 模拟器每秒才写一段。兼容无结束标记的投喂工具。
                    deadline = time.monotonic() + (2 if next_seg else 5)
                    while not raw_segs and time.monotonic() < deadline:
                        time.sleep(POLL_INTERVAL)
                        raw_segs, next_seg = read_segments(next_seg)
                    if not raw_segs:
                        return
                bufs = []
                for data in raw_segs:
                    try:
                        bufs.append(np.frombuffer(data, dtype=np.float32).copy())
                    except (ValueError, BufferError) as e:
                        print(f"[warn] 损坏段文件已跳过: {e}", file=sys.stderr, flush=True)
                if not bufs:
                    continue
                samples = np.concatenate(bufs) if len(bufs) > 1 else bufs[0]
                audio_start = samples_ingested / SAMPLE_RATE
                samples_ingested += len(samples)
                audio_end = samples_ingested / SAMPLE_RATE
                chunk_sec = len(samples) / SAMPLE_RATE
                # 一次性 ASR
                try:
                    res = _segdir_transcribe(samples, language=language,
                                              model_path=resolved_model)
                except Exception as e:
                    print(f"[segdir] ASR 失败: {e}", file=sys.stderr, flush=True)
                    continue
                text = (res.get("text") or "").strip()
                if not text:
                    continue
                # 用 postprocess / filter (跟旧 submit_chunk 等价,segdir 路径)
                reject_reason, final = filter_result(res)
                if final is None:
                    if args.dump_filtered:
                        print(f"[segdir][reject:{reject_reason}] {text[:80]}",
                              file=sys.stderr, flush=True)
                    continue
                seg_counter += 1
                logger.log_final(seg_counter - 1, seg_counter - 1,
                                 audio_start, audio_end,
                                 chunk_sec,
                                 time.monotonic(), time.monotonic(),
                                 0,
                                 "none", 0, final,
                                 submit_reason="segdir",
                                 buffered_sec=chunk_sec,
                                 speech_sec=chunk_sec,
                                 trailing_silence_sec=0,
                                 prompt_hash="segdir",
                                 tail_source_chars=0,
                                 asm_ms=0,
                                 postproc_ms=0,
                                 language=res.get("language", "en"),
                                 avg_logprob=-0.3,
                                 avg_compression=0.0,
                                 no_speech_prob=0.0)
                if text_out:
                    text_out.write(final + "\n")
                    text_out.flush()

        try:
            _segdir_loop()
        except KeyboardInterrupt:
            print("\n退出。", flush=True)
        finally:
            metrics.report()
            logger.close()
            if text_out:
                text_out.close()
        return

    # 切句、语速和时间戳使用同一个音频时钟。
    def _cur_audio_sec() -> float:
        return elapsed_audio + current_sample / SAMPLE_RATE

    def _emit_partial(text: str) -> None:
        nonlocal partial_counter
        cur_sec = _cur_audio_sec()
        partial_counter += 1
        try:
            logger.log_partial(partial_counter - 1, partial_counter - 1,
                               cur_sec, cur_sec, text)
        except Exception as e:
            print(f"[emit] partial log 失败: {e}", file=sys.stderr, flush=True)

    def _emit_final(text: str, audio_end_sec: float, submit_reason: str = "stream_punct_end") -> None:
        """Emit final 字幕事件 + 写 text_out。

        流式模型没有"chunk 边界"概念 — STRONG_END_PUNCT 出现即提交。
        audio_end_sec 用已处理的样本换算。
        与 chunk 模式字段对齐 (字段值是基于 token 数和 Nemotron ~12 字/秒
        streaming 速率的粗估,仅用于日志观察;字幕用 audio_end_sec 排版):
        - chunk_sec / buffered_sec: 用 token_buffer 长度 / 12 (≈ 12 char/s)
        - speech_sec 估 85%, trailing_silence_sec 估 15% (Nemotron 在句末
          标点切后通常很快就能识别尾巴; 数值不重要,只是占位日志字段)
        - prompt_*: streaming 路径无 prompt — 填 "stream" / 0
        - submit_reason 区分四种切句来源 (hard_limit / punct_vad / pause /
          soft_landing), 默认 stream_punct_end 兼容老调用方 (Ctrl-C 收尾)
        """
        nonlocal seg_counter
        if not text.strip():
            return
        cleaned = postprocess(text)
        # 单字幻觉过滤 (跟旧 filter_result 一致)
        stripped = cleaned.strip().rstrip(".!?")
        if len(stripped) <= 4 and stripped.lower() in {
            "the", "see", "you", "a", "oh", "so", "and", "but", "is"
        } or is_hallucination(cleaned):
            logger.discard_partial()
            return
        seg_counter += 1
        now = time.monotonic()
        chunk_sec = max(0.5, len(text) / 12.0)
        try:
            logger.log_final(seg_counter - 1, seg_counter - 1,
                             max(0.0, audio_end_sec - chunk_sec), audio_end_sec,
                             chunk_sec,
                             now, now,
                             0,
                             "none", 0, cleaned,
                             submit_reason=submit_reason,
                             buffered_sec=chunk_sec,
                             speech_sec=chunk_sec * 0.85,
                             trailing_silence_sec=chunk_sec * 0.15,
                             prompt_hash="stream",
                             tail_source_chars=0,
                             asm_ms=0,
                             postproc_ms=0,
                             language=language,
                             avg_logprob=-0.3,
                             avg_compression=0.0,
                             no_speech_prob=0.0)
        except Exception as e:
            print(f"[emit] final log 失败: {e}", file=sys.stderr, flush=True)
        # 流式切句已消费对应音频，连续说两遍也要保留两条定稿。
        if text_out:
            text_out.write(cleaned + "\n")
            text_out.flush()

    def _do_cut(cut_end: int, reason: str, now_mono: float) -> None:
        """按 decide_stream_cut 的结果切: s[:cut_end] emit final, 余下留在 buffer。

        - leftover 不 lstrip — 切点落在标点之后时余下部分以空格开头, 那是
          词间空格, 去掉会把两个词粘在一起 ("we're" + "focusing")。
        - buffer_start_at 每次切都重置 — 剩余部分重新计时, 否则 elapsed 一直
          超软上限, 之后每攒够 min_chars_pre 就再切一刀, 一句话被剁碎。
        """
        nonlocal token_buffer, last_partial_emit_len, last_partial_emit_at
        nonlocal buffer_start_at, last_token_at
        head, token_buffer = split_at_cut(token_buffer, cut_end)
        last_partial_emit_len = 0
        last_partial_emit_at = 0.0
        buffer_start_at = now_mono
        # 剩余文本重新起算停顿 — 否则下一轮 Empty 用旧的 last_token_at 算出
        # 一个很大的 gap, 把刚留下的半句当"停顿"立刻切掉
        last_token_at = buffer_start_at
        if not head:
            return
        _emit_final(head, _cur_audio_sec(), submit_reason=reason)
        # 记速度 — 这次 emit 的字符数
        _record_speed(speed_window, now_mono, len(head))

    def _try_cut(now_mono: float) -> bool:
        """跑一次切句决策。切了返 True (调用方 continue), 没切返 False。

        两个调用点: 收到 token 后 (gap≈0, 命中 hard/句界/软上限) 和
        queue.Empty 时 (gap 是真实停顿时长, 命中 punct_vad/pause)。
        """
        stripped = token_buffer.strip()
        if not stripped:
            return False
        cur_lang = "zh" if _cjk_ratio(stripped) > 0.3 else "en"
        min_chars_pre = MIN_CHARS_BEFORE_PUNCT_ZH if cur_lang == "zh" \
            else MIN_CHARS_BEFORE_PUNCT_EN
        speed = _current_speed(speed_window, now_mono)
        # 语速分档 (>15 字符/秒 = 快) 和字符数上限都是按中文定的 — 英文正常
        # 语速 (150 wpm) 就是 ~15.7 字符/秒, 一个词 5-6 个字符。不折算的话
        # 正常英文全被判成"快语速", 上限收紧到 3s/5s/60 字符。
        if cur_lang == "en":
            speed = speed / NON_CJK_SPEED_SCALE
        soft_sec, hard_sec, soft_chars, hard_chars = _speed_thresholds(
            speed, DEFAULT_SOFT_LIMIT_SEC, DEFAULT_HARD_LIMIT_SEC,
            DEFAULT_SOFT_CHARS, DEFAULT_HARD_CHARS,
        )
        if cur_lang == "en":
            soft_chars = int(soft_chars * NON_CJK_CHARS_SCALE)
            hard_chars = int(hard_chars * NON_CJK_CHARS_SCALE)
        decision = decide_stream_cut(
            stripped,
            elapsed=now_mono - buffer_start_at,
            gap=now_mono - last_token_at,
            soft_sec=soft_sec, hard_sec=hard_sec,
            soft_chars=soft_chars, hard_chars=hard_chars,
            min_chars_pre=min_chars_pre,
        )
        if decision is None:
            return False
        _do_cut(*decision, now_mono=now_mono)
        return True

    def _cut_and_refresh_partial(wall_time: float, *, waiting: bool = False) -> bool:
        """切句决策; 切了的话把 buffer 里余下的部分当作新一句的第一帧发出去。

        切句判断必须先于 partial: 切完 buffer 只剩下一句的开头, 这时发的
        partial 才不会带上"已经提交给上一句的词"。否则翻译端看到的草稿
        ("...improve. Self") 比 final ("...improve.") 长, 屏幕上的译文和
        原文对不上。
        """
        nonlocal last_partial_emit_len, last_partial_emit_at
        # 模型还没处理完的块可能恰好包含下一个词，等待时不能把它算进停顿。
        clock = elapsed_audio + runner.finished_samples / SAMPLE_RATE if waiting else _cur_audio_sec()
        if waiting and runner.waiting_for_word and token_buffer.rstrip()[-1] not in STRONG_END_PUNCT:
            return False
        if not _try_cut(max(last_token_at, clock)):
            return False
        if token_buffer.strip():
            _emit_partial(token_buffer.strip())
            last_partial_emit_len = len(token_buffer)
            last_partial_emit_at = wall_time
        return True

    def emit_pending_partial(now: float):
        nonlocal last_partial_emit_len, last_partial_emit_at
        if len(token_buffer) == last_partial_emit_len or now - last_partial_emit_at < PARTIAL_EMIT_COOLDOWN_SEC:
            return
        text = token_buffer.strip()
        if len(text) >= 2:
            _emit_partial(text)
            last_partial_emit_len = len(token_buffer)
            last_partial_emit_at = now

    def consume(update: StreamUpdate):
        nonlocal current_sample, token_buffer, last_token_at, buffer_start_at
        nonlocal last_partial_emit_len, last_partial_emit_at
        current_sample = update.sample
        was_empty = not token_buffer.strip()
        token_buffer += update.text
        if update.reason:
            if token_buffer.strip():
                _emit_final(token_buffer, _cur_audio_sec(), update.reason)
            token_buffer = ""
            last_partial_emit_len = last_partial_emit_at = 0
            if update.reason == "overflow":
                print("[audio] 推理落后采集，已跳过被覆盖的音频", file=sys.stderr)
            if update.reason != "pause":
                speed_window.clear()
            return

        now_mono = time.monotonic()
        # 切句按模型实际读到的音频时间，不能把 CPU 推理耗时当成说话停顿。
        # 屏幕刷新节流仍用墙钟，避免追赶积压音频时刷屏。
        last_token_at = _cur_audio_sec()
        if was_empty:
            buffer_start_at = last_token_at

        # ---- final emit 决策: 4 级触发 + 语速自适应 (先于 partial) ----
        if _cut_and_refresh_partial(now_mono):
            return

        emit_pending_partial(now_mono)

    interrupted = False
    try:
        while True:
            if swap_requested and pending_source is None:
                swap_requested = False
                pending_source = prepare_swap()
            try:
                update = runner._token_queue.get(timeout=POLL_INTERVAL)
            except queue_mod.Empty:
                if token_buffer.strip():
                    now = time.monotonic()
                    if not _cut_and_refresh_partial(now, waiting=True):
                        emit_pending_partial(now)
                continue
            if update is not None:
                consume(update)
                continue
            if runner.error is not None:
                raise RuntimeError("识别线程退出") from runner.error
            if pending_source is None:
                break
            current_sample = runner.processed_samples
            consume(StreamUpdate("", current_sample, "audio_switch"))
            speed_window.clear()
            elapsed_audio = _cur_audio_sec()
            current_sample = 0
            audio_source, pending_source = pending_source, None
            runner = NemotronStreamRunner(audio_source.ring, audio_source.source_done, language)
            runner.start()
            logger.log_status(f"audio source → {audio_source.label}",
                              audio_source=audio_source.label)
    except KeyboardInterrupt:
        interrupted = True
        print("\n退出。", flush=True)
    finally:
        for source in (pending_source, audio_source):
            if source is not None:
                try:
                    source.stop()
                except Exception as e:
                    source.shutdown()
                    print(f"[audio] stop() 异常: {e}", file=sys.stderr)
        if interrupted:
            # Ctrl-C 先结束采集，再消费模型的最后一批词。正常 EOF 已读到哨兵。
            deadline = time.monotonic() + drain_grace_sec
            while time.monotonic() < deadline:
                try:
                    update = runner._token_queue.get(timeout=max(0, deadline - time.monotonic()))
                except queue_mod.Empty:
                    break
                if update is None:
                    break
                consume(update)
        runner.stop()
        runner._thread.join(timeout=1)
        if token_buffer.strip():
            current_sample = runner.processed_samples
            _emit_final(token_buffer, _cur_audio_sec(), "eof")
        metrics.report()
        logger.close()
        if text_out:
            text_out.close()

if __name__ == "__main__":
    main()
