#!/usr/bin/env python3
"""緊急地震速報の検知デーモン。

P2P地震情報 API をポーリングし、条件に合う EEW (code 556) を検出したら
イベント JSON を spool/ に保存する。既定はログのみ (放送しない)。
--broadcast を付けると alert_broadcast.py を起動して割り込み放送する。

使い方:
  python3 quake_watch.py                 # 常駐 (ログのみ)
  python3 quake_watch.py --once          # 1回だけ取得して判定を表示
  python3 quake_watch.py --broadcast     # 検出時に実際に放送する
  QUAKE_API_BASE=https://api-v2-sandbox.p2pquake.net/v2 \
      python3 quake_watch.py --once      # サンドボックスで動作確認

環境変数:
  QUAKE_API_BASE       API ベース URL (既定は本番)
  QUAKE_MIN_SCALE_TO   発動する最大予測震度の下限 (既定 45 = 震度5弱)
  QUAKE_INTERVAL       ポーリング間隔秒 (既定 10)
  DISCORD_WEBHOOK_URL  検出時に通知する Webhook (任意)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state" / "quake_watch_state.json"
SPOOL_DIR = BASE_DIR / "spool"
PROD_API = "https://api.p2pquake.net/v2"


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"events": {}, "items": []}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # 肥大化防止: 直近分だけ残す
    state["items"] = state.get("items", [])[-300:]
    events = state.get("events", {})
    if len(events) > 100:
        state["events"] = dict(list(events.items())[-100:])
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False),
                          encoding="utf-8")


def fetch(api_base: str) -> list[dict]:
    """codes は複数指定できない (400 になる) ので、コード毎に取得する。
    10秒間隔×2リクエスト = 12/分で、制限 (60/分) の内側。"""
    items: list[dict] = []
    for code in (556, 551):
        url = f"{api_base}/history?codes={code}&limit=10"
        req = urllib.request.Request(
            url, headers={"User-Agent": "quake-alert-proto/0.1"})
        with urllib.request.urlopen(req, timeout=15) as res:
            items.extend(json.loads(res.read().decode("utf-8")))
    return items


def notify_discord(text: str) -> bool:
    url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not url:
        return False
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"content": text}).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     # Discord (Cloudflare) は Python 既定 UA を
                     # 403 で弾くことがあるため明示する
                     "User-Agent": "quake-alert/1.0"})
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:200]
        log(f"Discord 通知に失敗: {e} / {body}")
    except Exception as e:
        log(f"Discord 通知に失敗: {e}")
    return False


def max_scale_to(event: dict) -> float:
    areas = event.get("areas") or []
    return max((a.get("scaleTo") or 0 for a in areas), default=0)


def handle_eew(event: dict, state: dict, broadcast: bool,
               min_scale: float) -> None:
    issue = event.get("issue") or {}
    event_id = issue.get("eventId") or event.get("id") or ""
    if event.get("cancelled"):
        log(f"EEW 取消報 (eventId={event_id})")
        state["events"][event_id] = time.strftime("%Y-%m-%d %H:%M:%S")
        return
    scale = max_scale_to(event)
    hypo = (event.get("earthquake") or {}).get("hypocenter") or {}
    desc = (f"{hypo.get('name', '震源不明')} M{hypo.get('magnitude', '?')} "
            f"最大予測震度 {scale:g} (serial {issue.get('serial', '?')})")
    if event_id in state["events"]:
        log(f"EEW 続報 (処理済み): {desc}")
        return
    state["events"][event_id] = time.strftime("%Y-%m-%d %H:%M:%S")
    if scale < min_scale:
        log(f"EEW 検出 (閾値未満のため放送なし): {desc}")
        return
    SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    path = SPOOL_DIR / f"{event_id}.json"
    path.write_text(json.dumps(event, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    log(f"★ EEW 発動条件に合致: {desc} -> {path}")
    notify_discord(f"緊急地震速報を検出しました: {desc}")
    if broadcast:
        log("割り込み放送を開始します")
        rc = subprocess.run(
            [sys.executable, str(BASE_DIR / "alert_broadcast.py"),
             "--event", str(path)]).returncode
        log(f"割り込み放送が終了しました (rc={rc})")
    else:
        log("(ログのみモード: 放送はしません)")


def poll_once(api_base: str, state: dict, broadcast: bool,
              min_scale: float) -> None:
    items = fetch(api_base)
    seen_items = set(state.get("items", []))
    new_items = [it for it in items if it.get("id") not in seen_items]
    for it in items:
        if it.get("id"):
            state.setdefault("items", []).append(it["id"])
    for it in new_items:
        code = it.get("code")
        if code == 556:
            handle_eew(it, state, broadcast, min_scale)
        elif code == 551:
            eq = it.get("earthquake") or {}
            hypo = eq.get("hypocenter") or {}
            log(f"地震情報: {hypo.get('name', '?')} "
                f"M{hypo.get('magnitude', '?')} 最大震度 {eq.get('maxScale')}")
    save_state(state)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="1回だけ実行")
    ap.add_argument("--broadcast", action="store_true",
                    help="検出時に実際に割り込み放送する")
    ap.add_argument("--test-notify", action="store_true",
                    help="Discord にテスト通知を送って終了する")
    args = ap.parse_args()

    if args.test_notify:
        if not os.environ.get("DISCORD_WEBHOOK_URL"):
            log("DISCORD_WEBHOOK_URL が設定されていません")
            raise SystemExit(1)
        ok = notify_discord(
            "【テスト通知】緊急地震速報ウォッチャーからのテストです。"
            "この通知が届いていれば Webhook 設定は正常です。")
        if ok:
            log("テスト通知を送信しました (Discord を確認してください)")
            return
        raise SystemExit(1)

    api_base = os.environ.get("QUAKE_API_BASE", PROD_API).rstrip("/")
    interval = float(os.environ.get("QUAKE_INTERVAL", "10"))
    min_scale = float(os.environ.get("QUAKE_MIN_SCALE_TO", "45"))
    state = load_state()
    log(f"検知開始: api={api_base} interval={interval}s "
        f"min_scale_to={min_scale:g} broadcast={args.broadcast}")
    while True:
        try:
            poll_once(api_base, state, args.broadcast, min_scale)
        except Exception as e:
            log(f"取得エラー (継続します): {e}")
        if args.once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
