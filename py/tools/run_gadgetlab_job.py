#!/usr/bin/env python3
"""「Neruru's Gadget Lab」の自動生成ジョブ（1回実行して終わる）。

run_scheduler.py から放送枠の60分前 (深夜1時) に呼ばれ、次の一連を行う:
  1. お題プールと From the Lab ネタプールから次の1件ずつを選ぶ
     (ローテーション、状態ファイルで管理)
  2. make_gadgetlab.py で英語原稿を生成する
  3. synthesize_kokoro.py (Kokoro ローカル英語TTS) で音声化し、
     output に program_02_latest.mp3 を置く
  4. サイト表示用に program_02_latest.json も MP3 の隣に置く

枠は毎日深夜2時 (日本時間)。欧米の昼〜夕方に当たる海外向け枠で、
生成開始を60分前に置くのは Kokoro 合成に余裕を持たせるため。
英語番組なので単語シート (読み辞書) は作らない。

環境変数:
  PROGRAM_OUT_DIR      出力先 (既定 /data/output、番組間で共有)
  GADGETLAB_STATE_FILE 状態ファイル (既定 /data/state/gadgetlab_state.json)
  GADGETLAB_WORK_DIR   作業ディレクトリ (既定 /data/state/gadgetlab_work)
  GADGETLAB_TOPICS     お題プール (既定 /data/state/gadgetlab_topics.json、
                       無ければ tools/gadgetlab_topics.json から種をコピー)
  GADGETLAB_LAB_TOPICS From the Lab ネタプール
                       (既定 /data/state/gadgetlab_lab_topics.json、同上)
                       ※他番組と環境変数を共用するとプールと状態が
                       混ざるため、必ず GADGETLAB_ 専用名を使うこと
  GADGETLAB_MODEL_DIR  Kokoro モデル置き場 (既定 /data/state/kokoro、
                       synthesize_kokoro が読む)
  GADGETLAB_WORKERS    Kokoro 並列合成のワーカー数 (既定3、同上)
  ANTHROPIC_API_KEY    make_gadgetlab が直接 API を叩くために使う

GADGETLAB_* はすべて /data/state 配下の既定値だけで動くため、
docker-compose.yml への環境変数追加 (Portainer 再作成) は不要。
ただし kokoro-onnx はイメージ側の依存なので、初回は Dockerfile の
反映 (Pull and redeploy でイメージ再構築) が要る。
py/ と prompts/ は bind mount なので、ホストで pull すれば
次回ジョブ実行から有効になる。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
PY_DIR = TOOLS.parent

sys.path.insert(0, str(TOOLS))
from job_common import load_json, log, probe_duration_sec, program_artwork, run, save_podcast_episode  # noqa: E402
SLOTS = {"02": "2 a.m."}
SHOW_TITLE = "Neruru's Gadget Lab"


def seed_pool(env_name: str, default_path: str, seed_name: str) -> list:
    path = Path(os.environ.get(env_name, default_path))
    if not path.exists():
        seed = load_json(TOOLS / seed_name, [])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(seed, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    return load_json(path, [])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", required=True, choices=sorted(SLOTS),
                    help="放送枠 (02)")
    args = ap.parse_args()
    today = date.today()

    out_dir = Path(os.environ.get("PROGRAM_OUT_DIR", "/data/output"))
    state_file = Path(os.environ.get(
        "GADGETLAB_STATE_FILE", "/data/state/gadgetlab_state.json"))
    work = Path(os.environ.get(
        "GADGETLAB_WORK_DIR", "/data/state/gadgetlab_work")) / args.slot
    work.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    pool = seed_pool("GADGETLAB_TOPICS", "/data/state/gadgetlab_topics.json",
                     "gadgetlab_topics.json")
    lab_pool = seed_pool("GADGETLAB_LAB_TOPICS",
                         "/data/state/gadgetlab_lab_topics.json",
                         "gadgetlab_lab_topics.json")
    if not pool or not lab_pool:
        raise RuntimeError("topic pool is empty")

    state = load_json(state_file, {"next_index": 0, "lab_index": 0})
    idx = int(state.get("next_index", 0)) % len(pool)
    lab_idx = int(state.get("lab_index", 0)) % len(lab_pool)
    topic = pool[idx]
    lab_topic = lab_pool[lab_idx]
    log(f"slot {args.slot}: topic={topic!r} lab={lab_topic[:60]!r} "
        f"date={today}")

    topics_json = {"topic": topic, "lab_topic": lab_topic,
                   "date": today.isoformat()}
    topics_path_out = work / "topics.json"
    topics_path_out.write_text(json.dumps(topics_json, ensure_ascii=False),
                               encoding="utf-8")

    trial_dir = work / "trial"
    cmd = [sys.executable, "tools/make_gadgetlab.py",
           "--out-dir", str(trial_dir),
           "--topics-json", str(topics_path_out)]
    run(cmd, PY_DIR)
    mp3 = out_dir / f"program_{args.slot}_latest.mp3"
    synth_cmd = [sys.executable, "tools/synthesize_kokoro.py",
                 str(trial_dir / "gadgetlab_program_fixed.txt"),
                 "--out", str(mp3),
                 "--title", SHOW_TITLE,
                 "--artist", "Neruru's Room",
                 # ジングルは本編より少し大きめに聞こえるので 15% 下げる
                 "--jingle-volume", "0.85"]
    # BGM は assets/neruru_bgm フォルダの曲をローテーションで使う
    # (無ければ声のみ)。コンテナでは assets は /data/assets にマウント
    # される (compose 参照)。PROGRAM_BGM_DIR で上書きもできる
    bgm_dirs = [PY_DIR.parent / "assets" / "neruru_bgm",
                Path("/data/assets/neruru_bgm")]
    if os.environ.get("PROGRAM_BGM_DIR"):
        bgm_dirs.insert(0, Path(os.environ["PROGRAM_BGM_DIR"]))
    bgm_base = next((d for d in bgm_dirs if d.is_dir()), None)
    tracks: list[Path] = []
    if bgm_base is not None:
        tracks = sorted(
            p for p in bgm_base.iterdir()
            if p.is_file() and p.suffix.lower() == ".mp3")
    if tracks:
        bgm_idx = int(state.get("bgm_index", 0)) % len(tracks)
        synth_cmd += ["--bgm", str(tracks[bgm_idx])]
        state["bgm_index"] = bgm_idx + 1
        log(f"bgm: {tracks[bgm_idx].name} ({bgm_idx + 1}/{len(tracks)})")
    # イントロ/アウトロは専用フォルダ (gadget_lab/)。中身は当面
    # ガジェットマニアと同じだが、将来差し替えるかもしれないため分離
    # (2026-12-20、優がフォルダを作成)
    if bgm_base is not None:
        intro = bgm_base / "gadget_lab" / "intro.mp3"
        if intro.exists():
            synth_cmd += ["--intro", str(intro)]
            log("intro: gadget_lab/intro.mp3")
        outro = bgm_base / "gadget_lab" / "outro.mp3"
        if outro.exists():
            synth_cmd += ["--outro", str(outro)]
            log("outro: gadget_lab/outro.mp3")
    # 番組アートワークがあれば、カバーアートとして埋め込む
    art = program_artwork("gadgetlab")
    if art is not None:
        synth_cmd += ["--artwork", str(art)]
        log(f"artwork: {art.name}")
    run(synth_cmd, PY_DIR)

    # サイト表示用のサイドカー JSON (MP3 と同名で隣に上書き)。
    # 音声化が成功したときだけ書くので、内容は常に最新の放送と一致する
    sidecar = {
        "kind": "gadgetlab",
        "program": SHOW_TITLE,
        "slot": args.slot,
        "air_time": f"{args.slot}:00",
        "generated_at": datetime.now().astimezone().isoformat(
            timespec="seconds"),
        "mp3": mp3.name,
        "duration_sec": probe_duration_sec(mp3),
        "topics": [topic],
        "corner": {"title": "From the Lab", "topic": lab_topic},
    }
    sidecar_path = out_dir / f"program_{args.slot}_latest.json"
    sidecar_path.write_text(json.dumps(sidecar, ensure_ascii=False,
                                       indent=2), encoding="utf-8")
    log(f"sidecar: {sidecar_path.name}")

    # ポッドキャスト用に、日付入りの固定名でも保存する
    # (フィード名は sidecar の program = Neruru's Gadget Lab)
    desc_lines = [f"Topic: {topic}",
                  f"From the Lab: {lab_topic}"]
    save_podcast_episode(mp3, sidecar, "\n".join(desc_lines))

    state["next_index"] = (idx + 1) % len(pool)
    state["lab_index"] = (lab_idx + 1) % len(lab_pool)
    state["last_slot"] = args.slot
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False),
                          encoding="utf-8")
    log(f"done: {mp3}")


if __name__ == "__main__":
    main()
