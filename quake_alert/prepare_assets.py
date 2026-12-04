#!/usr/bin/env python3
"""放送アセットの事前準備 (初回だけ実行)。

assets/ に以下を作成する:
- chime.wav   : 純 Python で生成する2音アラート (JMA/NHK のチャイムその
                ものは使わない、独自の単純な警告音)
- fixed_1.wav : 「緊急地震速報です。緊急地震速報です。」
- fixed_2.wav : 行動喚起の固定文
- fixed_3.wav : 締めの固定文

環境変数:
  VOICEVOX_HOST  合成先 (既定 http://192.168.108.201:50021)
  QUAKE_SPEAKER  話者 id (既定 2 = 四国めたん)
"""
from __future__ import annotations

import math
import os
import struct
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from quake_common import PCM_RATE, VoiceVox  # noqa: E402

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

FIXED_LINES = {
    "fixed_1": "緊急地震速報です。緊急地震速報です。",
    "fixed_2": ("落ち着いて、身を守ってください。丈夫な机の下など、"
                "安全な場所に移動してください。"
                "火の始末は、揺れが収まってからにしてください。"),
    "fixed_3": "緊急地震速報をお伝えしました。",
}


def make_chime(path: Path) -> None:
    """2音アラート (高→低を2回) を生成する。各音にフェードを付けて
    クリックノイズを防ぐ。合計約2.9秒。"""
    bursts = [(1568.0, 0.45), (1175.0, 0.45), (1568.0, 0.45), (1175.0, 0.85)]
    gap = 0.12
    frames = bytearray()
    for freq, dur in bursts:
        n = int(PCM_RATE * dur)
        fade = int(PCM_RATE * 0.03)
        for i in range(n):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > n - fade:
                env = (n - i) / fade
            v = int(0.45 * 32767 * env * math.sin(2 * math.pi * freq * i
                                                 / PCM_RATE))
            frames += struct.pack("<h", v)
        frames += b"\x00" * int(PCM_RATE * gap) * 2
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(PCM_RATE)
        w.writeframes(bytes(frames))


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    chime = ASSETS_DIR / "chime.wav"
    make_chime(chime)
    print(f"chime: {chime}")

    host = os.environ.get("VOICEVOX_HOST", "http://192.168.108.201:50021")
    speaker = int(os.environ.get("QUAKE_SPEAKER", "2"))
    vv = VoiceVox([host], speaker=speaker)
    for name, text in FIXED_LINES.items():
        out = ASSETS_DIR / f"{name}.wav"
        wav = vv.synth(text)
        out.write_bytes(wav)
        print(f"{name}: {out} ({len(wav)} bytes) <- {text}")
    print("assets の準備ができました")


if __name__ == "__main__":
    main()
