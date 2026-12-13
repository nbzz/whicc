#!/usr/bin/env python3
"""文件音频模拟器：替代 whicc-audio Swift 二进制，从 PCM 文件读取音频并写段文件"""
import sys
import os
import re
import signal
import time

SEG_DIR = "/tmp/whicc-seg"
SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 4
SEG_BYTES = SAMPLE_RATE * BYTES_PER_SAMPLE  # 1秒 = 64000 bytes

def main():
    if len(sys.argv) < 2:
        print("用法: whicc_file_audio.py <input.pcm>", file=sys.stderr)
        sys.exit(1)

    pcm_path = sys.argv[1]
    if not os.path.exists(pcm_path):
        print(f"文件不存在: {pcm_path}", file=sys.stderr)
        sys.exit(1)

    file_size = os.path.getsize(pcm_path)
    if file_size % BYTES_PER_SAMPLE:
        sys.exit("输入不是完整的 float32 PCM")
    total_segs = (file_size + SEG_BYTES - 1) // SEG_BYTES

    os.makedirs(SEG_DIR, exist_ok=True)
    if os.path.samefile(os.path.dirname(os.path.abspath(pcm_path)), SEG_DIR) and re.fullmatch(
            r"seg-\d{6,}\.pcm", os.path.basename(pcm_path)):
        sys.exit("输入文件与输出段文件同名，请移出分段目录")
    for f in os.listdir(SEG_DIR):
        if re.fullmatch(r"seg-\d{6,}\.pcm", f):
            try:
                os.unlink(os.path.join(SEG_DIR, f))
            except OSError:
                pass

    print("whicc-audio: OK", file=sys.stderr, flush=True)

    running = True
    def on_signal(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    with open(pcm_path, "rb") as f:
        for seg_idx in range(total_segs):
            if not running:
                break
            data = f.read(SEG_BYTES)
            if not data:
                break
            path = os.path.join(SEG_DIR, f"seg-{seg_idx:06d}.pcm")
            with open(path + ".tmp", "wb") as out:
                out.write(data)
            os.replace(path + ".tmp", path)
            if seg_idx + 1 < total_segs:
                time.sleep(1)
    # 消费端读取后删除段文件，投喂结束时可能还有音频未被识别。


if __name__ == "__main__":
    main()
