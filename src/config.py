"""共享常量：whicc.py 和 audio.py 的音频协议参数"""

SEG_DIR = "/tmp/whicc-seg"
SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 4  # float32
SEG_DURATION_SEC = 1.0  # 每个段文件对应秒数
SEG_BYTES = int(SAMPLE_RATE * BYTES_PER_SAMPLE * SEG_DURATION_SEC)  # 64000 bytes
# 系统音频 tap 静默超时：健康的 tap 即便静音也持续输出零字节流,完全无数据
# 超过这个秒数 = tap 已死(切换默认输出设备的常见诱因)。
SYSTEM_AUDIO_STALL_SEC = 5.0
# 采集断帧时只收尾识别会话，保留音频设备。
NO_DATA_FLUSH_SEC = 0.5

# "." 前是这些词时不是句末 (称谓/缩写): "Dr. Smith" "U.S." "5 p.m."。
# whicc.py (ASR 切句) 和 translate_stream.py (子句切分) 都要判断"这是不是
# 句末", 共用一份, 免得两边各维护一个列表慢慢漂移。
ABBREV_BEFORE_DOT = frozenset((
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "inc",
    "u.s", "u.k", "e.g", "i.e", "a.m", "p.m",
))
