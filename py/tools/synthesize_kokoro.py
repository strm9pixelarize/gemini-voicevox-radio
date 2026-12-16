#!/usr/bin/env python3
"""英語原稿（掛け合い台本）を Kokoro-82M で音声化する。

「Neruru's Gadget Lab」専用の合成器。VOICEVOX 版
(synthesize_program.py) とは独立していて、CAST 解決など
VOICEVOX 固有の処理は一切巻き込まない。最終段 (BGM ダッキング・
ジングル連結・loudnorm・ID3・APIC・原子化) の方式だけを踏襲する。

使い方:
  python3 tools/synthesize_kokoro.py <原稿.txt> --out <出力.mp3>

- 話者は Emma = af_heart / Liam = am_michael (Kokoro のボイス名)。
- モデル (kokoro-v1.0.int8.onnx / voices-v1.0.bin) は
  GADGETLAB_MODEL_DIR (既定 /data/state/kokoro) に無ければ
  GitHub Releases から自動ダウンロードする。失敗したら明確な
  エラーで終了する (放送枠を無言で落とさないため)。
- 行単位で並列合成する (multiprocessing、ワーカー数は
  GADGETLAB_WORKERS、既定3)。深夜でもスポット生成や Liquidsoap と
  競合しすぎないよう控えめな既定値にしてある。
- 1発言が長い場合は文単位に割って合成し、短い無音でつなぐ
  (Kokoro の音素長上限を超えないため)。
- 行間には 0.35 秒の無音を入れる (VOICEVOX 版と同じ較正)。
- 最終段で loudnorm により音量を目標 LUFS に揃える
  (--no-loudnorm で無効)。--bgm / --intro / --outro / --pad-sec /
  --title / --artist / --artwork は VOICEVOX 版と同じ意味。
"""
from __future__ import annotations

import argparse
import io
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import wave
from datetime import datetime
from pathlib import Path

GAP_SEC = 0.35
CHUNK_GAP_SEC = 0.12
SAMPLE_RATE = 24000  # Kokoro の出力サンプリングレート
VOICES = {"Emma": "af_heart", "Liam": "am_michael"}
LINE_RE = re.compile(r"^(Emma|Liam):\s*(.+)$")

MODEL_FILES = {
    "kokoro-v1.0.int8.onnx":
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
        "model-files-v1.0/kokoro-v1.0.int8.onnx",
    "voices-v1.0.bin":
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/"
        "model-files-v1.0/voices-v1.0.bin",
}


def ensure_model(model_dir: Path) -> tuple[Path, Path]:
    """モデル2ファイルを用意する。無ければダウンロード、失敗は即エラー。"""
    model_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, url in MODEL_FILES.items():
        dest = model_dir / name
        if not dest.is_file() or dest.stat().st_size == 0:
            print(f"model download: {url} -> {dest}", flush=True)
            tmp = dest.with_name(dest.name + ".part")
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "radio-job"})
                with urllib.request.urlopen(req, timeout=600) as resp, \
                        open(tmp, "wb") as f:
                    shutil.copyfileobj(resp, f)
                if tmp.stat().st_size == 0:
                    raise RuntimeError("downloaded file is empty")
                os.replace(tmp, dest)
            except Exception as e:
                tmp.unlink(missing_ok=True)
                raise SystemExit(
                    f"Kokoro モデルのダウンロードに失敗しました: "
                    f"{name} ({e})\n"
                    f"手動で {url} を取得し、{dest} に置いてください。")
            print(f"model ready: {dest.name} "
                  f"({dest.stat().st_size} bytes)", flush=True)
        paths[name] = dest
    return paths["kokoro-v1.0.int8.onnx"], paths["voices-v1.0.bin"]


# --- 並列合成ワーカー (プロセスごとに Kokoro を1つ持つ) ---
_KOKORO = None


def _worker_init(model_path: str, voices_path: str) -> None:
    global _KOKORO
    from kokoro_onnx import Kokoro
    _KOKORO = Kokoro(model_path, voices_path)


def _synth_chunk(task: tuple[str, str]) -> bytes:
    """(ボイス名, テキスト) -> int16 PCM バイト列 (モノラル 24kHz)。"""
    import numpy as np
    voice, text = task
    samples, sr = _KOKORO.create(text, voice=voice, speed=1.0,
                                 lang="en-us")
    if sr != SAMPLE_RATE:
        raise RuntimeError(f"unexpected sample rate: {sr}")
    pcm = np.clip(samples, -1.0, 1.0)
    return (pcm * 32767).astype("<i2").tobytes()


def split_chunks(text: str, limit: int = 300) -> list[str]:
    """発言を文単位に割り、limit 字程度までの塊に詰める。"""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text)
                 if s.strip()]
    chunks: list[str] = []
    buf = ""
    for s in sentences:
        if buf and len(buf) + 1 + len(s) > limit:
            chunks.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}" if buf else s
    if buf:
        chunks.append(buf)
    return chunks or [text]


def concat_pcm(turns: list[list[bytes]], gap_sec: float) -> tuple[bytes, float]:
    """発言ごとの PCM 塊リストを、無音を挟んで1本の WAV にする。"""
    chunk_gap = b"\x00\x00" * int(SAMPLE_RATE * CHUNK_GAP_SEC)
    turn_gap = b"\x00\x00" * int(SAMPLE_RATE * gap_sec)
    frames_all: list[bytes] = []
    total_frames = 0
    for ti, chunks in enumerate(turns):
        if ti:
            frames_all.append(turn_gap)
            total_frames += len(turn_gap) // 2
        for ci, pcm in enumerate(chunks):
            if ci:
                frames_all.append(chunk_gap)
                total_frames += len(chunk_gap) // 2
            frames_all.append(pcm)
            total_frames += len(pcm) // 2
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        for frames in frames_all:
            w.writeframes(frames)
    return out.getvalue(), total_frames / SAMPLE_RATE


def _ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(["ffmpeg", "-y", "-v", "error", *args],
                          capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.decode()[:300]}")


def measure_loudnorm(src: Path, target_i: float) -> dict | None:
    """loudnorm の測定パス。測れたら測定値の dict、失敗したら None。"""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(src), "-af",
         f"loudnorm=I={target_i}:TP=-1.5:LRA=11:print_format=json",
         "-f", "null", "-"], capture_output=True)
    blocks = re.findall(r"\{[^{}]*\}",
                        proc.stderr.decode(errors="replace"), re.S)
    for block in reversed(blocks):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if "input_i" in data:
            return data
    return None


def loudnorm_filter(target_i: float, measured: dict | None) -> str:
    base = f"loudnorm=I={target_i}:TP=-1.5:LRA=11"
    if not measured:
        return base
    return (base + f":measured_I={measured['input_i']}"
            f":measured_TP={measured['input_tp']}"
            f":measured_LRA={measured['input_lra']}"
            f":measured_thresh={measured['input_thresh']}"
            f":offset={measured['target_offset']}:linear=true")


def finalize(wav_bytes: bytes, mp3_path: Path, duration: float,
             bgm: Path | None, bgm_db: float, target_i: float,
             loudnorm_on: bool, intro: Path | None = None,
             outro: Path | None = None, pad_sec: float = 2.0,
             title: str | None = None,
             artist: str | None = None,
             jingle_volume: float = 1.0,
             artwork: Path | None = None) -> None:
    """最終段: BGM を敷き、ジングルを前後に付け、loudnorm で音量を揃える。

    synthesize_program.py の finalize と同じ方式 (BGM ダッキング、
    ジングル連結、loudnorm 2パス、頭末無音、ID3/APIC)。
    """
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found")
    tmp_voice = mp3_path.with_name(mp3_path.stem + ".voice.wav")
    tmp_mix = mp3_path.with_name(mp3_path.stem + ".mix.wav")
    tmp_full = mp3_path.with_name(mp3_path.stem + ".full.wav")
    tmp_norm = mp3_path.with_name(mp3_path.stem + ".norm.wav")
    tmp_pad = mp3_path.with_name(mp3_path.stem + ".pad.wav")
    try:
        tmp_voice.write_bytes(wav_bytes)
        src = tmp_voice
        if bgm is not None:
            dur = f"{duration:.2f}"
            fade_out = max(0.0, duration - 3)
            # 声はモノラル前提でステレオ化してから BGM と混ぜる。
            # loudnorm は混ぜた後にかける (BGM 込みの最終音量で揃えるため)
            fc = (
                "[0:a]aresample=48000,pan=stereo|c0=c0|c1=c0,"
                "asplit=2[v][key];"
                f"[1:a]aresample=48000,volume={bgm_db:.1f}dB,"
                f"afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out:.2f}:d=3,"
                f"atrim=0:{dur}[bed];"
                "[bed][key]sidechaincompress=threshold=0.03:ratio=6:"
                "attack=150:release=800[duck];"
                "[v][duck]amix=inputs=2:duration=first:normalize=0,"
                f"alimiter=limit=0.9,atrim=0:{dur}[out]"
            )
            _ffmpeg(["-i", str(tmp_voice), "-stream_loop", "-1",
                     "-i", str(bgm), "-filter_complex", fc,
                     "-map", "[out]", str(tmp_mix)])
            src = tmp_mix
            print(f"bgm: {bgm.name} ({bgm_db:+.0f} dB, ducking on)")
        if intro is not None or outro is not None:
            # イントロ → 本編 → アウトロ の順に連結する。全パートを
            # 48kHz ステレオへ揃えてから concat する
            inputs: list[str] = []
            parts: list[int] = []
            if intro is not None:
                inputs += ["-i", str(intro)]
                parts.append(len(parts))
            inputs += ["-i", str(src)]
            parts.append(len(parts))
            if outro is not None:
                inputs += ["-i", str(outro)]
                parts.append(len(parts))
            # ジングル (先頭と末尾) だけ音量を調整できるようにする。
            # 本編は jingle_volume の影響を受けない
            def _seg(j: int, i: int) -> str:
                is_jingle = ((j == 0 and intro is not None)
                             or (j == len(parts) - 1 and outro is not None
                                 and len(parts) > 1))
                vol = f",volume={jingle_volume:.3f}" if is_jingle else ""
                return (f"[{i}:a]aresample=48000{vol},"
                        f"aformat=channel_layouts=stereo[p{j}]")
            fc = ";".join(_seg(j, i) for j, i in enumerate(parts))
            fc += ";" + "".join(f"[p{j}]" for j in range(len(parts)))
            fc += f"concat=n={len(parts)}:v=0:a=1[out]"
            _ffmpeg(inputs + ["-filter_complex", fc, "-map", "[out]",
                              str(tmp_full)])
            src = tmp_full
            names = " + ".join(
                ([intro.name] if intro is not None else [])
                + ["本編"]
                + ([outro.name] if outro is not None else []))
            print(f"jingle: {names}")
        if loudnorm_on:
            measured = measure_loudnorm(src, target_i)
            _ffmpeg(["-i", str(src), "-af",
                     loudnorm_filter(target_i, measured),
                     "-ar", "48000", str(tmp_norm)])
            src = tmp_norm
            src_i = measured["input_i"] if measured else "?"
            print(f"loudnorm: {src_i} LUFS -> target {target_i} LUFS")
        if pad_sec > 0:
            # 頭と末尾に無音を足す (loudnorm の後に足すので音量は不変)
            ms = int(round(pad_sec * 1000))
            _ffmpeg(["-i", str(src), "-af",
                     f"adelay={ms}|{ms},apad=pad_dur={pad_sec}",
                     str(tmp_pad)])
            src = tmp_pad
            print(f"pad: +{pad_sec:.1f}s head/tail silence")
        encode = ["-i", str(src)]
        if artwork is not None:
            encode += ["-i", str(artwork), "-map", "0:a", "-map", "1:v",
                       "-codec:v", "copy",
                       "-metadata:s:v", "title=Album cover",
                       "-metadata:s:v", "comment=Cover (front)"]
            print(f"artwork: {artwork.name}")
        encode += ["-codec:a", "libmp3lame", "-b:a", "128k"]
        if title or artist:
            if title:
                encode += ["-metadata", f"title={title}"]
            if artist:
                encode += ["-metadata", f"artist={artist}"]
            encode += ["-metadata", f"date={datetime.now():%Y-%m-%d}"]
            print(f"tags: title={title} / artist={artist}")
        _ffmpeg(encode + [str(mp3_path)])
    finally:
        for tmp in (tmp_voice, tmp_mix, tmp_full, tmp_norm, tmp_pad):
            tmp.unlink(missing_ok=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("script", help="原稿テキスト（Emma: / Liam: の形式）")
    ap.add_argument("--out", default="gadgetlab_program.mp3",
                    help="出力 MP3 パス")
    ap.add_argument("--gap", type=float, default=GAP_SEC,
                    help="行間の無音（秒）")
    ap.add_argument("--bgm", help="下に敷く BGM のファイル (任意)")
    ap.add_argument("--bgm-volume-db", type=float, default=-18.0,
                    help="BGM の音量調整 (dB、既定 -18)")
    ap.add_argument("--target-lufs", type=float, default=-16.0,
                    help="loudnorm の目標ラウドネス (既定 -16 LUFS)")
    ap.add_argument("--no-loudnorm", action="store_true",
                    help="loudnorm をかけない")
    ap.add_argument("--intro", help="本編の前に付けるジングル (任意)")
    ap.add_argument("--outro", help="本編の後に付けるジングル (任意)")
    ap.add_argument("--jingle-volume", type=float, default=1.0,
                    help="ジングル (intro/outro) の音量倍率 (既定 1.0、"
                         "0.85 で15%%下げ)")
    ap.add_argument("--pad-sec", type=float, default=2.0,
                    help="頭と末尾に入れる無音の秒数 (既定 2、0 で無効)")
    ap.add_argument("--title", help="ID3 タグの title (番組名、任意)")
    ap.add_argument("--artist", help="ID3 タグの artist (任意)")
    ap.add_argument("--artwork", help="カバーアート画像 (任意)")
    args = ap.parse_args()

    lines = []
    skipped = 0
    for raw in Path(args.script).read_text(encoding="utf-8").splitlines():
        m = LINE_RE.match(raw.strip())
        if m:
            lines.append((m.group(1), m.group(2)))
        elif raw.strip():
            skipped += 1
    if not lines:
        raise SystemExit("台本に Emma: / Liam: の行がありません")
    print(f"script: {len(lines)} lines, "
          f"{sum(len(t.split()) for _, t in lines)} words"
          f" (skipped {skipped} non-dialogue lines)")

    # 発言を文単位の塊に割り、塊単位で並列合成する
    tasks: list[tuple[str, str]] = []
    turn_sizes: list[int] = []
    for label, text in lines:
        chunks = split_chunks(text)
        turn_sizes.append(len(chunks))
        tasks.extend((VOICES[label], c) for c in chunks)
    model_dir = Path(os.environ.get("GADGETLAB_MODEL_DIR",
                                    "/data/state/kokoro"))
    model_path, voices_path = ensure_model(model_dir)
    workers = max(1, int(os.environ.get("GADGETLAB_WORKERS", "3")))
    workers = min(workers, len(tasks))
    print(f"kokoro: model={model_path.name} workers={workers} "
          f"chunks={len(tasks)}")
    t0 = time.perf_counter()
    if workers == 1:
        _worker_init(str(model_path), str(voices_path))
        pcm_chunks = [_synth_chunk(t) for t in tasks]
    else:
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(workers, initializer=_worker_init,
                      initargs=(str(model_path),
                                str(voices_path))) as pool:
            pcm_chunks = []
            for i, pcm in enumerate(pool.imap(_synth_chunk, tasks),
                                    start=1):
                pcm_chunks.append(pcm)
                if i % 25 == 0 or i == len(tasks):
                    print(f"  synth {i}/{len(tasks)} "
                          f"({time.perf_counter() - t0:.0f}s)",
                          flush=True)
    turns: list[list[bytes]] = []
    pos = 0
    for size in turn_sizes:
        turns.append(pcm_chunks[pos:pos + size])
        pos += size
    wav_bytes, duration = concat_pcm(turns, args.gap)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 最終MP3は仮名 (.part.mp3) に書き切ってから os.replace で差し替える。
    # 放送開始と書き込みが重なっても、再生側が書きかけを掴まないため
    tmp_out = out.with_name(out.stem + ".part.mp3")
    bgm = Path(args.bgm) if args.bgm else None
    if bgm is not None and not bgm.exists():
        raise SystemExit(f"BGM ファイルがありません: {bgm}")
    intro = Path(args.intro) if args.intro else None
    if intro is not None and not intro.exists():
        raise SystemExit(f"イントロファイルがありません: {intro}")
    outro = Path(args.outro) if args.outro else None
    if outro is not None and not outro.exists():
        raise SystemExit(f"アウトロファイルがありません: {outro}")
    artwork = Path(args.artwork) if args.artwork else None
    if artwork is not None and not artwork.exists():
        raise SystemExit(f"アートワークファイルがありません: {artwork}")
    finalize(wav_bytes, tmp_out, duration, bgm, args.bgm_volume_db,
             args.target_lufs, not args.no_loudnorm, intro, outro,
             args.pad_sec, args.title, args.artist,
             jingle_volume=args.jingle_volume, artwork=artwork)
    os.replace(tmp_out, out)
    print(f"done: {out} ({out.stat().st_size} bytes, "
          f"audio {duration / 60:.1f} min, "
          f"synth {time.perf_counter() - t0:.0f}s)")


if __name__ == "__main__":
    main()
