#!/usr/bin/env python3
"""緊急地震速報の割り込み放送 (実行部)。

Streamer として AzuraCast に接続し、チャイム→固定文→詳細 (その場で
VOICEVOX 合成) →固定文→締め、を途切れなく送出する。

使い方:
  # テストイベント (サンドボックスの実例) でファイルに書き出す
  python3 alert_broadcast.py --test --dry-run /tmp/test_alert.mp3
  # イベント JSON を使って実際に割り込む
  python3 alert_broadcast.py --event spool/20230511041647.json

環境変数:
  VOICEVOX_HOST / VOICEVOX_HOSTS  合成先 (既定 .201:50021)
  QUAKE_SPEAKER                   話者 id (既定 2)
  QUAKE_STREAM_HOST               AzuraCast のホスト (既定 192.168.108.200)
  QUAKE_STREAM_PORT               Streamer 接続ポート (必須・本番時)
  QUAKE_STREAM_MOUNT              マウント名 (必須・本番時)
  QUAKE_STREAM_USER               Streamer ユーザー名 (必須・本番時)
  QUAKE_STREAM_PASSWORD           Streamer パスワード (必須・本番時)
  QUAKE_MAX_SEC                   放送の上限秒数 (既定 240)
"""
from __future__ import annotations

import argparse
import base64
import collections
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from quake_common import (BYTES_PER_SEC, VoiceVox, mag_text, pcm_duration,  # noqa: E402
                          scale_name, silence_pcm, wav_to_pcm)

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
LOCK_FILE = Path("/tmp/quake_alert.lock")

# サンドボックスで実際に取得した EEW (2023-05-11 千葉県南部 M5.5)
SAMPLE_EVENT = {
    "code": 556, "cancelled": False,
    "issue": {"eventId": "20230511041647", "serial": "1",
              "time": "2023/05/11 04:16:53"},
    "earthquake": {
        "originTime": "2023/05/11 04:16:45",
        "arrivalTime": "2023/05/11 04:16:47", "condition": "",
        "hypocenter": {"name": "千葉県南部", "reduceName": "千葉県",
                       "magnitude": 5.5, "depth": 10,
                       "latitude": 35.2, "longitude": 140.2},
    },
    "areas": [
        {"pref": "千葉", "name": "千葉県南部", "scaleFrom": 40,
         "scaleTo": 45, "kindCode": "11", "arrivalTime": None},
        {"pref": "千葉", "name": "千葉県北東部", "scaleFrom": 40,
         "scaleTo": 40, "kindCode": "11", "arrivalTime": None},
    ],
}

_stop = threading.Event()
_ffmpeg_tail: "collections.deque[str]" = collections.deque(maxlen=30)


class BroadcastError(Exception):
    """放送をきれいに中断するための例外 (トレースバックを出さない)。"""


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def build_detail_lines(event: dict) -> list[str]:
    """EEW (code 556) の JSON から詳細アナウンスの行を作る。"""
    eq = event.get("earthquake") or {}
    hypo = eq.get("hypocenter") or {}
    name = hypo.get("name") or ""
    mag = hypo.get("magnitude")
    areas = event.get("areas") or []
    lines: list[str] = []
    if name:
        lines.append(f"{name}で地震が発生しました。"
                     f"マグニチュードは{mag_text(mag)}です。")
    else:
        lines.append(f"地震が発生しました。"
                     f"マグニチュードは{mag_text(mag)}です。")
    scales = [a.get("scaleTo") or 0 for a in areas]
    if scales:
        lines.append(f"最大震度{scale_name(max(scales))}が予想されます。")
    strong = sorted((a for a in areas if (a.get("scaleTo") or 0) >= 45),
                    key=lambda a: -(a.get("scaleTo") or 0))
    names: list[str] = []
    for a in strong:
        n = a.get("name") or a.get("pref") or ""
        if n and n not in names:
            names.append(n)
        if len(names) >= 3:
            break
    if names:
        lines.append(f"{'、'.join(names)}では、強い揺れに警戒してください。")
    return lines


class Pacer:
    """PCM を実時間ペースで sink (ffmpeg の stdin) に書き込む。

    時計ベースでペーシングするので、合成が速くても放送は実時間で進む。
    上限時間を超えたら BroadcastDone を送出側に伝える。
    """

    CHUNK_SEC = 0.2

    def __init__(self, sink, max_sec: float):
        self.sink = sink
        self.max_sec = max_sec
        self.start = time.monotonic()
        self.written_sec = 0.0

    @property
    def done(self) -> bool:
        return _stop.is_set() or self.written_sec >= self.max_sec

    def write(self, pcm: bytes) -> None:
        chunk = int(BYTES_PER_SEC * self.CHUNK_SEC)
        for i in range(0, len(pcm), chunk):
            if self.done:
                return
            part = pcm[i:i + chunk]
            try:
                self.sink.write(part)
                self.sink.flush()
            except (BrokenPipeError, ConnectionResetError) as e:
                _stop.set()
                raise BroadcastError(
                    "ffmpeg への送出が切断されました"
                    " (Streamer 接続に失敗した可能性)") from e
            self.written_sec += len(part) / BYTES_PER_SEC
            target = self.start + self.written_sec
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)

    def gap(self, seconds: float) -> None:
        self.write(silence_pcm(seconds))


def produce_lines(vv: VoiceVox, lines: list[str],
                  out: "queue.Queue") -> None:
    """合成スレッド: 行を先行合成してキューに積む。"""
    try:
        for line in lines:
            if _stop.is_set():
                break
            t0 = time.monotonic()
            wav = vv.synth(line)
            pcm = wav_to_pcm(wav)
            log(f"synth ok ({time.monotonic() - t0:.1f}s, "
                f"{pcm_duration(pcm):.1f}s audio): {line}")
            out.put(pcm)
    except Exception as e:
        log(f"ERROR: 合成スレッドで失敗: {e}")
    finally:
        out.put(None)  # sentinel


def feed_details(pacer: Pacer, q: "queue.Queue") -> None:
    """詳細セクション: キューから行を受けて送出。合成が間に合わない
    間は無音を送って接続を維持する。"""
    underrun_logged = False
    while not pacer.done:
        try:
            item = q.get(timeout=0.2)
        except queue.Empty:
            if not underrun_logged:
                log("buffer underrun: 無音で接続を維持します")
                underrun_logged = True
            pacer.gap(0.2)
            continue
        if item is None:
            return
        pacer.write(item)
        pacer.gap(0.35)


def stream_config() -> dict:
    """Streamer 接続情報を環境変数から読む (不足はここで止める)。"""
    cfg = {
        "host": os.environ.get("QUAKE_STREAM_HOST", "192.168.108.200"),
        "port": os.environ.get("QUAKE_STREAM_PORT", ""),
        "mount": os.environ.get("QUAKE_STREAM_MOUNT", ""),
        "user": os.environ.get("QUAKE_STREAM_USER", ""),
        "password": os.environ.get("QUAKE_STREAM_PASSWORD", ""),
    }
    missing = [k for k in ("port", "mount", "user", "password")
               if not cfg[k]]
    if missing:
        raise SystemExit("Streamer 接続情報が不足しています: "
                         + ", ".join("QUAKE_STREAM_" + k.upper()
                                     for k in missing)
                         + " (AzuraCast の Streamer 設定で確認)")
    if not cfg["mount"].startswith("/"):
        cfg["mount"] = "/" + cfg["mount"]
    return cfg


def connect_source(cfg: dict) -> socket.socket:
    """Icecast SOURCE ハンドシェイクで Streamer として接続する。

    ffmpeg の icecast 出力はマウント "/" を「未指定」として拒否するが、
    AzuraCast のマウントは "/" が正規の値 (局の接続情報に表示される)。
    DJ ソフト (BUTT 等) と同じ SOURCE プロトコルを直接喋ることで、
    マウント "/" のまま接続できるようにする。
    """
    auth = base64.b64encode(
        f"{cfg['user']}:{cfg['password']}".encode()).decode()
    sock = socket.create_connection((cfg["host"], int(cfg["port"])),
                                    timeout=15)
    request = (
        f"SOURCE {cfg['mount']} HTTP/1.0\r\n"
        f"Authorization: Basic {auth}\r\n"
        "User-Agent: quake-alert/0.1\r\n"
        "Content-Type: audio/mpeg\r\n"
        "ice-name: Emergency Alert\r\n"
        "ice-public: 0\r\n"
        "ice-audio-info: samplerate=24000;channels=1;bitrate=96\r\n"
        "\r\n"
    )
    sock.sendall(request.encode())
    sock.settimeout(15)
    buf = b""
    while (b"\r\n\r\n" not in buf and b"\n\n" not in buf
           and len(buf) < 65536):
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    status = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    if " 200" not in status:
        sock.close()
        raise BroadcastError(f"Streamer 接続が拒否されました: {status}")
    log(f"Streamer 接続 OK ({status})")
    sock.settimeout(None)
    return sock


def _pump_to_socket(proc: subprocess.Popen, sock: socket.socket) -> None:
    """ffmpeg がエンコードした MP3 をソケットへ流し続ける。"""
    try:
        while True:
            data = proc.stdout.read1(8192)
            if not data:
                break
            sock.sendall(data)
    except OSError as e:
        log(f"Streamer 送信エラー: {e}")
        _stop.set()
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def start_ffmpeg(dry_run: str | None) -> subprocess.Popen:
    if dry_run:
        cmd = ["ffmpeg", "-y", "-v", "warning",
               "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
               "-c:a", "libmp3lame", "-b:a", "128k", dry_run]
    else:
        # エンコードだけ ffmpeg に任せ、送出は connect_source のソケット
        cmd = ["ffmpeg", "-v", "warning",
               "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
               "-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3", "pipe:1"]
    log("ffmpeg 起動: " + ("dry-run -> " + str(dry_run) if dry_run
                           else "エンコード開始"))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    threading.Thread(target=_pump_stderr, args=(proc,), daemon=True).start()
    return proc


def _pump_stderr(proc: subprocess.Popen) -> None:
    """ffmpeg の stderr を表示しつつ、末尾をエラー報告用に保持する。"""
    try:
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            _ffmpeg_tail.append(line)
            print(f"  [ffmpeg] {line}", flush=True)
    except Exception:
        pass


def dj_live_check() -> str | None:
    """生放送中の Streamer がいれば、その名前を返す。

    人間 (または他の Streamer) の生放送を速報で奪わないためのガード。
    生放送が無ければ None。判定に失敗した場合も None を返して放送を
    優先する (警告だけログに残す)。AzuraCast 本体が落ちている場合は
    どのみち接続段で失敗する。
    """
    base = os.environ.get("QUAKE_AZURACAST_API",
                          "http://192.168.108.200/api").rstrip("/")
    shortcode = os.environ.get("QUAKE_STATION_SHORTCODE",
                               "nerurus_room_rest")
    url = f"{base}/nowplaying/{shortcode}"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "quake-alert/0.1"})
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
    except Exception as e:
        log(f"DJ放送チェックに失敗 (放送を続行します): {e}")
        return None
    live = data.get("live") or {}
    if live.get("is_live"):
        return live.get("streamer_name") or "(名前不明)"
    return None


def acquire_lock() -> None:
    if LOCK_FILE.exists():
        try:
            pid = int(LOCK_FILE.read_text().strip())
            os.kill(pid, 0)
            raise SystemExit(f"既に放送中です (pid {pid})")
        except (ValueError, ProcessLookupError):
            pass  # 残骸ロックは上書き
    LOCK_FILE.write_text(str(os.getpid()))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--event", help="EEW イベント JSON ファイル")
    ap.add_argument("--test", action="store_true",
                    help="組み込みのテストイベントを使う")
    ap.add_argument("--dry-run", metavar="OUT.mp3",
                    help="Streamer 接続せずファイルに書き出す")
    ap.add_argument("--force", action="store_true",
                    help="DJ放送中ガードを無効化する (手動テスト用)")
    args = ap.parse_args()

    if args.test:
        event = SAMPLE_EVENT
    elif args.event:
        data = json.loads(Path(args.event).read_text(encoding="utf-8"))
        event = data[0] if isinstance(data, list) else data
    else:
        raise SystemExit("--event か --test を指定してください")
    if event.get("cancelled"):
        raise SystemExit("このイベントは取消報です")

    lines = build_detail_lines(event)
    log("詳細アナウンス:")
    for ln in lines:
        log(f"  {ln}")

    assets = {}
    for name in ("chime", "fixed_1", "fixed_2", "fixed_3"):
        p = ASSETS_DIR / f"{name}.wav"
        if not p.exists():
            raise SystemExit(f"アセットがありません: {p} "
                             "(prepare_assets.py を先に実行)")
        assets[name] = wav_to_pcm(p.read_bytes())

    hosts_env = os.environ.get("VOICEVOX_HOSTS") or \
        os.environ.get("VOICEVOX_HOST", "http://192.168.108.201:50021")
    vv = VoiceVox([h.strip() for h in hosts_env.split(",") if h.strip()],
                  speaker=int(os.environ.get("QUAKE_SPEAKER", "2")))

    if not args.dry_run and not args.force:
        live_name = dj_live_check()
        if live_name is not None:
            log(f"DJ放送中のため見送ります (streamer: {live_name})")
            return

    acquire_lock()
    signal.signal(signal.SIGTERM, lambda *a: _stop.set())
    signal.signal(signal.SIGINT, lambda *a: _stop.set())
    proc = None
    sock = None
    failed: BroadcastError | None = None
    try:
        proc = start_ffmpeg(args.dry_run)
        time.sleep(0.8)  # 起動エラー等は直後に出る
        if proc.poll() is not None:
            raise BroadcastError(
                f"ffmpeg が起動直後に終了しました (rc={proc.returncode})")
        if not args.dry_run:
            sock = connect_source(stream_config())
            threading.Thread(target=_pump_to_socket, args=(proc, sock),
                             daemon=True).start()
        pacer = Pacer(proc.stdin,
                      float(os.environ.get("QUAKE_MAX_SEC", "240")))
        q: "queue.Queue" = queue.Queue()
        th = threading.Thread(target=produce_lines, args=(vv, lines, q),
                              daemon=True)
        th.start()  # チャイム再生中から先行合成を始める

        pacer.write(assets["chime"])
        pacer.gap(0.3)
        pacer.write(assets["fixed_1"])
        pacer.gap(0.4)
        feed_details(pacer, q)
        pacer.gap(0.4)
        pacer.write(assets["fixed_2"])
        pacer.gap(0.3)
        pacer.write(assets["fixed_3"])
        log(f"送出完了: {pacer.written_sec:.1f}s")
    except BroadcastError as e:
        failed = e
        log(f"ERROR: {e}")
    finally:
        if proc is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                rc = proc.wait(timeout=15)
                log(f"ffmpeg 終了 (rc={rc})")
            except subprocess.TimeoutExpired:
                proc.kill()
                log("ffmpeg を強制終了しました")
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
            log("Streamer 切断")
        LOCK_FILE.unlink(missing_ok=True)
    if failed is not None:
        sys.exit(1)


if __name__ == "__main__":
    main()
