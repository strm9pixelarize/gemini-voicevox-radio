#!/usr/bin/env python3
"""ねるるの日常 LAN内限定 管理UI (radio-admin)。

依存なし (Python標準ライブラリ + ffmpeg/ffprobe)。
- パワープレイ曲の検索・差し替え (py/tools/make_powerplay.py を実行)
- schedule/*.yaml の枠ごとの番組種別変更 (コメント保持の行単位編集)
- お題プール (state側の実プール) の表示・追加 (削除なし、原子書き込み)
- 各枠サイドカーの状態表示

認証: 環境変数 ADMIN_TOKEN が設定されていればトークン必須。
未設定時は LAN 内の誰でも触れる (UIとREADMEに明記)。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

OUTPUT_DIR = Path(os.environ.get("ADMIN_OUTPUT_DIR", "/data/output"))
NAS_DIR = Path(os.environ.get("ADMIN_NAS_DIR", str(OUTPUT_DIR / "nas_music")))
STATE_DIR = Path(os.environ.get("ADMIN_STATE_DIR", "/data/state"))
SCHEDULE_DIR = Path(os.environ.get("ADMIN_SCHEDULE_DIR", "/app/schedule"))
TOOLS_DIR = Path(os.environ.get("ADMIN_TOOLS_DIR", "/app/py/tools"))
ASSETS_DIR = Path(os.environ.get("ADMIN_ASSETS_DIR", "/data/assets"))
PORT = int(os.environ.get("ADMIN_PORT", "8932"))
TOKEN = os.environ.get("ADMIN_TOKEN", "")
HERE = Path(__file__).resolve().parent

# run_scheduler.py の GRID_PROGRAMS と一致させること
KINDS = {
    "gadget": "ガジェットマニア", "blog": "ブログトーク",
    "jisaba": "自鯖のある生活", "nemurenai": "ねるるの眠れない話",
    "nichijo": "ねるるの日常", "gadgetlab": "Neruru's Gadget Lab",
    "none": "(生成しない)",
}
SCHEDULE_FILES = ["mon-thu.yaml", "fri.yaml", "sat.yaml", "sun.yaml"]
# (表示名, state側ファイル名, 種ファイル名)
POOLS = [
    ("ガジェットマニア", "program_topics.json"),
    ("自鯖のある生活", "jisaba_topics.json"),
    ("ねるるの日常", "nichijo_topics.json"),
    ("眠れない話・お題", "nemurenai_topics.json"),
    ("眠れない話・語り", "nemurenai_story_topics.json"),
    ("Gadget Lab", "gadgetlab_topics.json"),
    ("Gadget Lab・From the Lab", "gadgetlab_lab_topics.json"),
]
_pp_lock = threading.Lock()


def atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp-admin")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def probe_tags(path: Path) -> dict:
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags",
             "-of", "json", str(path)], capture_output=True, text=True,
            timeout=15)
        tags = json.loads(p.stdout).get("format", {}).get("tags", {})
        return {k.lower(): v for k, v in tags.items()}
    except Exception:
        return {}


def pool_path(name: str) -> Path:
    """実プールは state 側。無ければ種 (py/tools) からコピーして作る。"""
    p = STATE_DIR / name
    if not p.exists():
        seed = TOOLS_DIR / name
        data = json.loads(seed.read_text(encoding="utf-8")) if seed.exists() else []
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(p, json.dumps(data, ensure_ascii=False, indent=1))
    return p


def load_pool(name: str) -> list:
    data = json.loads(pool_path(name).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{name}: JSONリストではありません")
    return data


SLOT_RE = re.compile(r'^(\s*")(\d{2})(":\s*)(\S+)(.*)$')


def parse_schedule(text: str) -> dict:
    slots, in_slots = {}, False
    for line in text.splitlines():
        if re.match(r"^slots:\s*$", line):
            in_slots = True
            continue
        if in_slots and line and not line[0].isspace() and not line.startswith("#"):
            in_slots = False
        if in_slots:
            m = SLOT_RE.match(line)
            if m:
                slots[m.group(2)] = m.group(4)
    return slots


def edit_schedule(text: str, new_slots: dict) -> str:
    """コメントを保持したまま slots の値だけ差し替える。"""
    out, in_slots, seen = [], False, set()
    for line in text.splitlines():
        if re.match(r"^slots:\s*$", line):
            in_slots = True
        elif in_slots and line and not line[0].isspace() and not line.startswith("#"):
            in_slots = False
        m = SLOT_RE.match(line) if in_slots else None
        if m and m.group(2) in new_slots:
            line = f"{m.group(1)}{m.group(2)}{m.group(3)}{new_slots[m.group(2)]}{m.group(5)}"
            seen.add(m.group(2))
        out.append(line)
    missing = set(new_slots) - seen
    if missing:
        raise ValueError(f"枠が見つかりません: {sorted(missing)}")
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[admin] {self.address_string()} {fmt % args}", flush=True)

    def authed(self) -> bool:
        if not TOKEN:
            return True
        if self.headers.get("X-Admin-Token") == TOKEN:
            return True
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return "admin_token" in c and c["admin_token"].value == TOKEN

    def send_json(self, obj, code=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            body = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.authed():
            return self.send_json({"error": "unauthorized"}, 401)
        try:
            if u.path == "/api/status":
                self.api_status()
            elif u.path == "/api/songs":
                self.api_songs(parse_qs(u.query).get("q", [""])[0])
            elif u.path == "/api/schedule":
                self.send_json({"kinds": KINDS, "files": {
                    f: parse_schedule((SCHEDULE_DIR / f).read_text(encoding="utf-8"))
                    for f in SCHEDULE_FILES if (SCHEDULE_DIR / f).exists()}})
            elif u.path == "/api/topics":
                self.send_json({"pools": [
                    {"label": label, "file": name, "topics": load_pool(name)}
                    for label, name in POOLS]})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            data = self.read_json()
            if u.path == "/api/login":
                if TOKEN and data.get("token") == TOKEN:
                    return self.send_json({"ok": True}, extra_headers={
                        "Set-Cookie": f"admin_token={TOKEN}; Path=/; HttpOnly; SameSite=Lax"})
                return self.send_json({"error": "トークンが違います"}, 401)
            if not self.authed():
                return self.send_json({"error": "unauthorized"}, 401)
            if u.path == "/api/powerplay":
                self.api_powerplay(data.get("path", ""))
            elif u.path == "/api/schedule":
                self.api_schedule_save(data)
            elif u.path == "/api/topics":
                self.api_topic_add(data)
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def api_status(self):
        pp = OUTPUT_DIR / "powerplay_latest.mp3"
        powerplay = {"exists": pp.exists(),
                     **(probe_tags(pp) if pp.exists() else {})}
        sidecars = []
        for f in sorted(OUTPUT_DIR.glob("program_*_latest.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                d = {}
            sidecars.append({"file": f.name, "slot": f.name[8:10],
                             "program": d.get("program") or d.get("title") or "",
                             "topics": d.get("topics") or [],
                             "generated_at": (d.get("generated_at")
                                              or d.get("created_at") or "")})
        self.send_json({"powerplay": powerplay, "sidecars": sidecars,
                        "token_required": bool(TOKEN)})

    def api_songs(self, q: str):
        q = q.strip().lower()
        results = []
        if NAS_DIR.is_dir():
            for p in NAS_DIR.rglob("*.mp3"):
                rel = str(p.relative_to(NAS_DIR))
                if q and q not in rel.lower():
                    continue
                results.append(rel)
                if len(results) >= 200:
                    break
        results.sort()
        songs = []
        for rel in results[:100]:
            tags = probe_tags(NAS_DIR / rel)
            songs.append({"path": rel, "title": tags.get("title", ""),
                          "artist": tags.get("artist", "")})
        self.send_json({"songs": songs, "truncated": len(results) > 100})

    def api_powerplay(self, rel: str):
        target = (NAS_DIR / rel).resolve()
        if NAS_DIR.resolve() not in target.parents or target.suffix.lower() != ".mp3" \
                or not target.is_file():
            return self.send_json({"error": "nas_music配下のMP3を指定してください"}, 400)
        if not _pp_lock.acquire(blocking=False):
            return self.send_json({"error": "別の差し替え処理中です"}, 409)
        try:
            env = {**os.environ, "PROGRAM_OUT_DIR": str(OUTPUT_DIR),
                   "PROGRAM_BGM_DIR": str(ASSETS_DIR / "neruru_bgm")}
            p = subprocess.run(
                ["python3", str(TOOLS_DIR / "make_powerplay.py"), str(target)],
                capture_output=True, text=True, timeout=600, env=env)
            if p.returncode != 0:
                return self.send_json(
                    {"error": (p.stderr or p.stdout)[-1000:]}, 500)
            tags = probe_tags(OUTPUT_DIR / "powerplay_latest.mp3")
            self.send_json({"ok": True, "powerplay": tags,
                            "log": p.stdout[-500:]})
        finally:
            _pp_lock.release()

    def api_schedule_save(self, data: dict):
        fname, slots = data.get("file", ""), data.get("slots", {})
        if fname not in SCHEDULE_FILES:
            return self.send_json({"error": "対象ファイルが不正です"}, 400)
        for slot, kind in slots.items():
            if not re.fullmatch(r"\d{2}", str(slot)) or kind not in KINDS:
                return self.send_json(
                    {"error": f"不正な指定: {slot}={kind}"}, 400)
        path = SCHEDULE_DIR / fname
        new_text = edit_schedule(path.read_text(encoding="utf-8"), slots)
        if parse_schedule(new_text) != {**parse_schedule(
                path.read_text(encoding="utf-8")), **slots}:
            return self.send_json({"error": "編集結果の検証に失敗しました"}, 500)
        atomic_write(path, new_text)
        self.send_json({"ok": True, "slots": parse_schedule(new_text)})

    def api_topic_add(self, data: dict):
        name, topic = data.get("file", ""), str(data.get("topic", "")).strip()
        if name not in [n for _, n in POOLS] or not topic:
            return self.send_json({"error": "プールまたはお題が不正です"}, 400)
        pool = load_pool(name)
        if topic in pool:
            return self.send_json({"error": "同じお題が既にあります"}, 409)
        pool.append(topic)
        atomic_write(pool_path(name),
                     json.dumps(pool, ensure_ascii=False, indent=1))
        self.send_json({"ok": True, "count": len(pool)})


if __name__ == "__main__":
    print(f"[admin] listening on 0.0.0.0:{PORT} token={'set' if TOKEN else 'UNSET'}",
          flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
