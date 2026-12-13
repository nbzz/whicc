"""模型状态共享文件：~/Library/Application Support/whicc/models/ 下的
模型清单 + 用户当前选择的模型 ID。

文件位置：/tmp/whicc-out/model_state.json
被 macui（Swift ModelState）写、被 whicc.py（这里）读。

设计原则（review #15 + 苹果最佳实践）：
- 只读自己关心的字段，不动其他键（与 lang_config.json 共享模式一致）
- 写盘用临时文件 + fsync + os.replace 原子替换，避免半写状态
- 文件不存在 / 解析失败时返回安全默认值，不抛异常
"""

import json
import os


# 当前项目主 ASR 模型。Nemotron 3.5 streaming 0.6B — HuggingFace nvidia 原版,
# 通过 transformers AutoModelForRNNT 加载 + MPS 推理。
DEFAULT_MODEL = "nvidia/nemotron-3.5-asr-streaming-0.6b"

# 向上兼容：旧版 whicc 支持 Whisper / 早期模型 ID。本机 model_state.json
# 可能还残留这些字段（macui 写下来的）。新版读到后静默修正成 DEFAULT_MODEL。
DEPRECATED_MODELS = frozenset({
    "whisper-large-v3-turbo",
    "whisper-tiny",
    "whisper-base",
    "whisper-small",
    "whisper-medium",
    "whisper-large-v3",
    "openai/whisper-large-v3",
    "openai/whisper-large-v3-turbo",
})


def read_model_state(path: str) -> dict:
    """读 model_state.json。文件不存在 / 解析失败时返回空 dict。

    current_model 为空或已废弃时，自动填 DEFAULT_MODEL。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (ValueError, OSError):
        return {}

    if not isinstance(data, dict):
        return {}
    data["current_model"] = _model_id(data.get("current_model")) or DEFAULT_MODEL
    return data


def _model_id(value) -> str:
    value = value.strip() if isinstance(value, str) else ""
    return "" if value in DEPRECATED_MODELS else value


def has_weights(local_path: str) -> bool:
    """排除只有缓存、配置、空权重或残留完成标记的目录。"""
    try:
        with os.scandir(local_path) as files:
            return any(f.name.endswith((".safetensors", ".npz", ".bin")) and f.is_file()
                       and f.stat().st_size > 0 for f in files)
    except OSError:
        return False


def write_model_state(path: str, models_dir: str, current_model: str) -> None:
    """原子写 model_state.json（临时文件 + fsync + os.replace）。

    read-modify-write:macui 侧在同一文件写 non_chinese_asr 槽位
    (用户的模型选择),这里只更新自己负责的两个键 — 之前"全量覆盖 2 键"
    会在模型 fallback 触发时把用户的槽位配置抹掉。
    """
    data: dict = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except (ValueError, OSError):
        pass
    data["models_dir"] = models_dir
    data["current_model"] = current_model
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def resolve_model_id(model_state: dict) -> str:
    """启动主模型(非中文槽)解析。优先级:
    non_chinese_asr(macui 槽位,用户显式选择) > current_model(旧字段)
    > DEFAULT_MODEL。

    之前只读 current_model — macui 的模型切换 UI 写的是槽位键,
    后端不消费,"UI 上切换 ASR 模型"完全无效。
    """
    return (_model_id(model_state.get("non_chinese_asr"))
            or _model_id(model_state.get("current_model")) or DEFAULT_MODEL)


def resolve_models_dir(model_state: dict, fallback: str) -> str:
    """从 model_state 拿 models_dir，找不到/为空时回退到 fallback。"""
    d = model_state.get("models_dir", "")
    return d if isinstance(d, str) and d.strip() else fallback
