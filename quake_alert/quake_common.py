#!/usr/bin/env python3
"""緊急地震速報 割り込み放送プロトタイプの共通部品。

- 震度コード <-> 表記
- VOICEVOX の最小クライアント (audio_query -> synthesis、複数ホスト対応)
- WAV -> PCM (24kHz / 16bit / mono) 変換

標準ライブラリのみ (WAV 形式が想定と違う場合だけ ffmpeg にフォールバック)。
"""
from __future__ import annotations

import http.client
import io
import json
import subprocess
import time
import urllib.parse
import wave

PCM_RATE = 24000          # VOICEVOX の出力に合わせる
PCM_CHANNELS = 1
PCM_WIDTH = 2             # 16bit
BYTES_PER_SEC = PCM_RATE * PCM_CHANNELS * PCM_WIDTH

SCALE_NAMES = {
    10: "1", 20: "2", 30: "3", 40: "4", 45: "5弱",
    50: "5強", 55: "6弱", 60: "6強", 70: "7",
}


def scale_name(value) -> str:
    """震度コード (45 など。小数や None にも耐える) を表記に変換する。"""
    if value is None:
        return "不明"
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return "不明"
    if v in SCALE_NAMES:
        return SCALE_NAMES[v]
    if v < 0:
        return "不明"
    # 範囲外は近い値に丸める (99=「程度以上」は上限側で扱う前提)
    keys = sorted(SCALE_NAMES)
    for k in keys:
        if v <= k:
            return SCALE_NAMES[k]
    return SCALE_NAMES[keys[-1]]


def mag_text(magnitude) -> str:
    """マグニチュードの読み上げ用表記。7.0 -> '7'、5.5 -> '5.5'。"""
    try:
        m = float(magnitude)
    except (TypeError, ValueError):
        return "不明"
    if m == int(m):
        return str(int(m))
    return f"{m:.1f}"


class VoiceVox:
    """VOICEVOX Engine の最小クライアント。

    hosts が複数ある場合は行ごとにホストを回し、失敗したら次のホストで
    リトライする (ラジオ側の行分散・フェイルオーバーと同じ考え方)。
    """

    def __init__(self, hosts: list[str], speaker: int = 2,
                 timeout: float = 60.0):
        if not hosts:
            raise ValueError("VOICEVOX host が空です")
        self.hosts = [h.rstrip("/") for h in hosts]
        self.speaker = speaker
        self.timeout = timeout
        self._counter = 0

    def _post(self, host: str, path: str, body: bytes | None,
              content_type: str) -> bytes:
        parsed = urllib.parse.urlparse(host)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80,
                                          timeout=self.timeout)
        try:
            conn.request("POST", path, body=body,
                         headers={"Content-Type": content_type})
            res = conn.getresponse()
            data = res.read()
            if res.status != 200:
                raise RuntimeError(f"{host} {path} -> HTTP {res.status}")
            return data
        finally:
            conn.close()

    def synth(self, text: str) -> bytes:
        """1行を合成して WAV バイト列を返す。"""
        query_path = ("/audio_query?text=" + urllib.parse.quote(text)
                      + f"&speaker={self.speaker}")
        last_err: Exception | None = None
        attempts = len(self.hosts) + 1
        for i in range(attempts):
            host = self.hosts[(self._counter + i) % len(self.hosts)]
            try:
                q = self._post(host, query_path, b"", "application/json")
                wav = self._post(host,
                                 f"/synthesis?speaker={self.speaker}",
                                 q, "application/json")
                self._counter += 1
                return wav
            except Exception as e:  # 次のホストでリトライ
                last_err = e
                time.sleep(1.0)
        raise RuntimeError(f"全ホストで合成に失敗: {text[:20]}... ({last_err})")


def wav_to_pcm(wav_bytes: bytes) -> bytes:
    """WAV を 24kHz/16bit/mono の生 PCM に変換する。"""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            if (w.getframerate() == PCM_RATE and w.getnchannels() == 1
                    and w.getsampwidth() == 2):
                return w.readframes(w.getnframes())
    except wave.Error:
        pass
    # 形式が違う場合は ffmpeg で変換 (ホストには常備されている)
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0",
         "-f", "s16le", "-ar", str(PCM_RATE), "-ac", "1", "pipe:1"],
        input=wav_bytes, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg での WAV 変換に失敗しました")
    return proc.stdout


def pcm_duration(pcm: bytes) -> float:
    return len(pcm) / BYTES_PER_SEC


def silence_pcm(seconds: float) -> bytes:
    return b"\x00" * int(BYTES_PER_SEC * seconds)
