"""情報スポット生成スケジューラ (Portainer Stack の常駐プロセス).

毎時 :10 に交通情報、:40 に天気情報を生成する (放送は :15 / :45、
生成は5分前)。生成そのものは tools/make_spot.py をサブプロセスで
呼ぶだけ。同一時間帯の二重生成は state ファイル (JSON) で防ぐ。

環境変数:
  SPOT_OUT_DIR    出力先 (既定 /data/output)
  SPOT_ASSETS_DIR ジングル置き場 (既定 /data/assets)
  SPOT_STATE_FILE 状態ファイル (既定 /data/state/scheduler_state.json)
  VOICEVOX_HOST   make_spot 側が読む (サブプロセスへそのまま継承)
  DISCORD_WEBHOOK_URL 設定されていれば生成の開始・成功・失敗を
                      Discord へ通知する (notify.py、スポットは失敗のみ)
  SCHEDULE_DIR    曜日別の番組表 (schedule/*.yaml) の置き場所
                  (既定 リポジトリ直下の schedule/)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from notify import notify

PY_DIR = Path(__file__).resolve().parent.parent  # py/
JOBS = [(10, "traffic"), (40, "weather")]  # (生成する分, 種別) 放送の5分前
# 曜日別グリッドの枠: (生成する時, 分, 放送枠) 放送の40分前に生成開始。
# :40 開始は天気スポット (:40) と衝突して枠が飛ぶため不可、:45 では
# 遅い日 (生成16分) の余裕がほぼ無いので :20 に置く (2026-11-28 変更)。
# 通常8分・遅くても16分程度の生成なら :36 までに終わり、:40 の天気
# スポットにも掛からない。
# 深夜2時枠 (gadgetlab) も他枠と同じ放送40分前の1:20開始。
# 1:00開始だと生成が10分を超えた日に1:10の交通スポットが飛ぶため、
# スポットと衝突しない :20 に揃えた (2026-12-16)。
# どの番組を生成するかは当日の曜日で schedule/*.yaml を引いて決める
GRID_TIMES = [(1, 20, "02"), (11, 20, "12"), (14, 20, "15"),
              (17, 20, "18"), (20, 20, "21")]
DAY_FILES = {0: "mon-thu.yaml", 1: "mon-thu.yaml", 2: "mon-thu.yaml",
             3: "mon-thu.yaml", 4: "fri.yaml", 5: "sat.yaml", 6: "sun.yaml"}
SCHEDULE_DIR = Path(os.environ.get(
    "SCHEDULE_DIR",
    Path(__file__).resolve().parent.parent.parent / "schedule"))
# グリッドの種別 -> (生成スクリプト, 通知用の番組名)
GRID_PROGRAMS = {"gadget": ("tools/run_program_job.py", "ガジェットマニア"),
                 "blog": ("tools/run_blog_job.py", "ブログトーク"),
                 "jisaba": ("tools/run_jisaba_job.py", "自鯖のある生活"),
                 "nemurenai": ("tools/run_nemurenai_job.py", "ねるるの眠れない話"),
                 "nichijo": ("tools/run_nichijo_job.py", "ねるるの日常"),
                 "gadgetlab": ("tools/run_gadgetlab_job.py",
                               "Neruru's Gadget Lab")}
# ニュース: 長編の無い時間帯を埋める約10分枠 (放送の10分前に生成開始)
# 22時枠は AzuraCast 側にブロックが無く、22時以降はニュース不要
# (優決定 2026-12-25) のため生成しない
NEWS_JOBS = [(9, 50, "10"), (10, 50, "11"), (12, 50, "13"), (13, 50, "14"),
             (15, 50, "16"), (16, 50, "17"), (18, 50, "19"), (19, 50, "20")]
KEEP_DONE = 100  # state に残す直近の実行キー数


def load_day_slots(now: datetime) -> dict | None:
    """当日の曜日に対応する番組表 (枠 -> 種別) を読む。

    読めない・形式が違う場合は None を返し、その枠はスキップする
    (scheduler 自体は止めない)。種別は GRID_PROGRAMS のキーか "none"。
    """
    path = SCHEDULE_DIR / DAY_FILES[now.weekday()]
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        slots = data["slots"]
        result = {}
        for slot, kind in slots.items():
            kind = str(kind)
            if kind != "none" and kind not in GRID_PROGRAMS:
                raise ValueError(f"unknown program kind: {kind!r}")
            result[str(slot)] = kind
        return result
    except Exception as e:
        log(f"schedule load FAILED ({path}): {e}")
        return None


def log(msg: str) -> None:
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


def write_credits(out_dir: Path) -> None:
    """配役辞書から credits.json を書き出す (cast フッター表示用)。

    配役の変更は pull + scheduler 再起動が前提の運用なので、起動時の
    生成で足りる。失敗しても scheduler は止めず、ログだけ残す
    (cast 側は固定文フォールバックで表示を守る)。
    """
    try:
        from synthesize_program import credits_payload
        payload = credits_payload()
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / ".credits.json.part"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, out_dir / "credits.json")
        log(f"credits.json written: {len(payload['credits'])} characters "
            f"-> {out_dir / 'credits.json'}")
    except Exception as e:
        log(f"credits.json write FAILED: {e}")


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"done": []}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def summarize(stdout: str, lines: int = 6) -> str:
    """通知の本文用に、ジョブ出力の末尾の数行を抜き出す。"""
    tail = [ln for ln in stdout.splitlines() if ln.strip()]
    return "\n".join(tail[-lines:])[:1200]


def run_job(kind: str, out_dir: Path, assets_dir: Path) -> bool:
    cmd = [
        sys.executable, "tools/make_spot.py", kind,
        "--out-dir", str(out_dir),
        "--assets-dir", str(assets_dir),
    ]
    log(f"generate {kind}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=PY_DIR, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout, flush=True)
    if proc.returncode != 0:
        log(f"FAILED {kind} (rc={proc.returncode})")
        if proc.stderr:
            print(proc.stderr[-2000:], flush=True)
        # スポットは毎時2本あるので、通知は失敗のときだけ
        notify("error", f"❌ 生成失敗: スポット {kind}",
               (proc.stderr or "")[-1000:])
        return False
    log(f"done {kind}")
    return True


def main() -> int:
    out_dir = Path(os.environ.get("SPOT_OUT_DIR", "/data/output"))
    assets_dir = Path(os.environ.get("SPOT_ASSETS_DIR", "/data/assets"))
    state_file = Path(os.environ.get(
        "SPOT_STATE_FILE", "/data/state/scheduler_state.json"))
    state = load_state(state_file)
    log(f"scheduler start: jobs={JOBS} out={out_dir} assets={assets_dir} "
        f"VOICEVOX_HOST={os.environ.get('VOICEVOX_HOST', '(unset)')}")
    # サイドカー JSON と同じ場所に置く (cast の /data/ で見える場所)
    write_credits(Path(os.environ.get("PROGRAM_OUT_DIR", str(out_dir))))
    while True:
        now = datetime.now()
        for minute, kind in JOBS:
            if now.minute != minute:
                continue
            key = f"{now:%Y-%m-%d %H}:{kind}"
            if key in state["done"]:
                continue
            if run_job(kind, out_dir, assets_dir):
                state["done"] = (state["done"] + [key])[-KEEP_DONE:]
                save_state(state_file, state)
        for hour, minute, slot in GRID_TIMES:
            if (now.hour, now.minute) != (hour, minute):
                continue
            slots = load_day_slots(now)
            if slots is None:
                continue
            kind = slots.get(slot, "none")
            if kind == "none":
                log(f"grid {slot}: none "
                    f"({DAY_FILES[now.weekday()]}), skip")
                continue
            key = f"{now:%Y-%m-%d}:grid-{slot}-{kind}"
            if key in state["done"]:
                continue
            script, label = GRID_PROGRAMS[kind]
            cmd = [sys.executable, script, "--slot", slot]
            log(f"grid {slot}: {kind} ({DAY_FILES[now.weekday()]}): "
                f"{' '.join(cmd)}")
            notify("start", f"▶ 生成開始: {label} {slot}時枠")
            proc = subprocess.run(cmd, cwd=PY_DIR, capture_output=True,
                                  text=True)
            if proc.stdout:
                print(proc.stdout[-3000:], flush=True)
            if proc.returncode == 0:
                state["done"] = (state["done"] + [key])[-KEEP_DONE:]
                save_state(state_file, state)
                log(f"done grid {slot} ({kind})")
                notify("success", f"✅ 生成完了: {label} {slot}時枠",
                       summarize(proc.stdout))
            else:
                log(f"FAILED grid {slot} ({kind}, rc={proc.returncode})")
                if proc.stderr:
                    print(proc.stderr[-2000:], flush=True)
                notify("error", f"❌ 生成失敗: {label} {slot}時枠",
                       (proc.stderr or "")[-1000:])
        for hour, minute, slot in NEWS_JOBS:
            if (now.hour, now.minute) != (hour, minute):
                continue
            key = f"{now:%Y-%m-%d}:news-{slot}"
            if key in state["done"]:
                continue
            cmd = [sys.executable, "tools/run_news_job.py", "--slot", slot]
            log(f"generate news {slot}: {' '.join(cmd)}")
            notify("start", f"▶ 生成開始: ネルラジニュース {slot}時枠")
            proc = subprocess.run(cmd, cwd=PY_DIR, capture_output=True,
                                  text=True)
            if proc.stdout:
                print(proc.stdout[-3000:], flush=True)
            if proc.returncode == 0:
                state["done"] = (state["done"] + [key])[-KEEP_DONE:]
                save_state(state_file, state)
                log(f"done news {slot}")
                notify("success", f"✅ 生成完了: ネルラジニュース {slot}時枠",
                       summarize(proc.stdout))
            else:
                log(f"FAILED news {slot} (rc={proc.returncode})")
                if proc.stderr:
                    print(proc.stderr[-2000:], flush=True)
                notify("error", f"❌ 生成失敗: ネルラジニュース {slot}時枠",
                       (proc.stderr or "")[-1000:])
        time.sleep(20)


if __name__ == "__main__":
    raise SystemExit(main())

