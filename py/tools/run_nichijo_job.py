#!/usr/bin/env python3
"""「ねるるの日常」の自動生成ジョブ（1回実行して終わる）。

run_scheduler.py から放送枠の40分前に呼ばれ、次の一連を行う:
  1. お題プールから次の2件を選ぶ（ローテーション、状態ファイルで管理）
  2. 単語シートを作る（新出単語の読みを LLM に自動で付けさせる）
  3. make_nichijo.py で原稿を生成する
     （季節コーナー「今日の小さな話」は放送日の日付から作る）
  4. synthesize_program.py で音声化し、output に program_<枠>_latest.mp3 を置く
  5. サイト表示用に program_<枠>_latest.json も MP3 の隣に置く

枠は月〜木21時と土曜21時（週末版）。土曜は自動で週末版になり、
--weekend で手動実行時にも週末版を強制できる（試作用）。

環境変数:
  PROGRAM_OUT_DIR       出力先 (既定 /data/output、番組間で共有)
  NICHIJO_STATE_FILE    状態ファイル (既定 /data/state/nichijo_state.json)
  NICHIJO_WORK_DIR      作業ディレクトリ (既定 /data/state/nichijo_work)
  NICHIJO_TOPICS        お題プール (既定 /data/state/nichijo_topics.json、
                        無ければ tools/nichijo_topics.json から種をコピー)
                        ※他番組と環境変数を共用するとプールと状態が
                        混ざるため、必ず NICHIJO_ 専用名を使うこと
  NICHIJO_VOICEVOX_HOST 合成先 Engine の上書き (任意)
                        既定は上書きなし = VOICEVOX_HOST (プライマリ)。
  ANTHROPIC_API_KEY     make_nichijo が直接 API を叩くために使う

NICHIJO_* はすべて /data/state 配下の既定値だけで動くため、
docker-compose.yml への環境変数追加 (Portainer 再作成) は不要。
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
from job_common import build_word_sheet, load_json, log, probe_duration_sec, program_artwork, run, save_podcast_episode  # noqa: E402
SLOTS = {"21": ("21時", "こんばんは")}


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
                    help="放送枠 (21)")
    ap.add_argument("--weekend", action="store_true", default=None,
                    help="週末版として生成する (既定は土曜なら自動で週末版)")
    args = ap.parse_args()
    time_str, greeting = SLOTS[args.slot]
    today = date.today()
    weekend = args.weekend if args.weekend is not None \
        else today.weekday() == 5  # 土曜は週末版
    show_title = "ねるるの日常（週末版）" if weekend else "ねるるの日常"

    out_dir = Path(os.environ.get("PROGRAM_OUT_DIR", "/data/output"))
    state_file = Path(os.environ.get(
        "NICHIJO_STATE_FILE", "/data/state/nichijo_state.json"))
    work = Path(os.environ.get(
        "NICHIJO_WORK_DIR", "/data/state/nichijo_work")) / args.slot
    work.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    pool = seed_pool("NICHIJO_TOPICS", "/data/state/nichijo_topics.json",
                     "nichijo_topics.json")
    if len(pool) < 2:
        raise RuntimeError("topic pool needs at least 2 entries")

    state = load_json(state_file, {"next_index": 0})
    idx = int(state.get("next_index", 0)) % len(pool)
    topics = [pool[(idx + k) % len(pool)] for k in range(2)]
    log(f"slot {args.slot}: topics={topics} weekend={weekend} date={today}")

    topics_json = {"topics": topics, "time": time_str,
                   "greeting": greeting, "weekend": weekend,
                   "date": today.isoformat()}
    topics_path_out = work / "topics.json"
    topics_path_out.write_text(json.dumps(topics_json, ensure_ascii=False),
                               encoding="utf-8")

    sheet_path = work / "word_sheet.json"
    build_word_sheet(topics, {}, sheet_path, "nichijo-common.md")

    trial_dir = work / "trial"
    cmd = [sys.executable, "tools/make_nichijo.py",
           "--out-dir", str(trial_dir),
           "--topics-json", str(topics_path_out),
           "--extra-dict", str(sheet_path)]
    run(cmd, PY_DIR)
    mp3 = out_dir / f"program_{args.slot}_latest.mp3"
    synth_cmd = [sys.executable, "tools/synthesize_program.py",
                 str(trial_dir / "nichijo_program_fixed.txt"),
                 "--out", str(mp3),
                 "--title", show_title,
                 "--artist", "ねるるの日常(健全版)",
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
    # イントロ/アウトロは番組フォルダ (nichijo/) にあれば付ける
    if bgm_base is not None:
        intro = bgm_base / "nichijo" / "intro.mp3"
        if intro.exists():
            synth_cmd += ["--intro", str(intro)]
            log("intro: nichijo/intro.mp3")
        outro = bgm_base / "nichijo" / "outro.mp3"
        if outro.exists():
            synth_cmd += ["--outro", str(outro)]
            log("outro: nichijo/outro.mp3")
    # 番組アートワークがあれば、カバーアートとして埋め込む
    art = program_artwork("nichijo")
    if art is not None:
        synth_cmd += ["--artwork", str(art)]
        log(f"artwork: {art.name}")
    # 合成先は通常プライマリ。NICHIJO_VOICEVOX_HOST が指定された
    # ときだけ差し替える (非常用の逃げ道として残す)
    vv_host = os.environ.get("NICHIJO_VOICEVOX_HOST", "")
    if vv_host:
        prev_host = os.environ.get("VOICEVOX_HOST")
        os.environ["VOICEVOX_HOST"] = vv_host
        log(f"voicevox host (nichijo override): {vv_host}")
        try:
            run(synth_cmd, PY_DIR)
        finally:
            if prev_host is None:
                os.environ.pop("VOICEVOX_HOST", None)
            else:
                os.environ["VOICEVOX_HOST"] = prev_host
    else:
        run(synth_cmd, PY_DIR)

    # コーナーのテーマ（素材 JSON から。取れなければ既定名で代用）
    corner_title = "今日の小さな話"
    try:
        _cm = json.loads((trial_dir / "material_corner.json").read_text(
            encoding="utf-8"))
        if _cm.get("title"):
            corner_title = str(_cm["title"])
    except Exception:
        pass

    # サイト表示用のサイドカー JSON (MP3 と同名で隣に上書き)。
    # 音声化が成功したときだけ書くので、内容は常に最新の放送と一致する
    sidecar = {
        "kind": "nichijo",
        "program": show_title,
        "slot": args.slot,
        "air_time": f"{args.slot}:00",
        "generated_at": datetime.now().astimezone().isoformat(
            timespec="seconds"),
        "mp3": mp3.name,
        "duration_sec": probe_duration_sec(mp3),
        "topics": topics,
        "corner": {"title": corner_title},
        "weekend": weekend,
    }
    sidecar_path = out_dir / f"program_{args.slot}_latest.json"
    sidecar_path.write_text(json.dumps(sidecar, ensure_ascii=False,
                                       indent=2), encoding="utf-8")
    log(f"sidecar: {sidecar_path.name}")

    # ポッドキャスト用に、日付入りの固定名でも保存する
    desc_lines = ["お題: " + " / ".join(topics),
                  f"今日の小さな話: {corner_title}"]
    save_podcast_episode(mp3, sidecar, "\n".join(desc_lines))

    state["next_index"] = (idx + 2) % len(pool)
    state["last_slot"] = args.slot
    state["last_weekend"] = weekend
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    log(f"done: {mp3}")


if __name__ == "__main__":
    main()
