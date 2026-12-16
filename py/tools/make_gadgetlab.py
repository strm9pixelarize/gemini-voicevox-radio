"""「Neruru's Gadget Lab」の通し生成（英語番組）。

フロー: ネタ出し (メイントークのお題) → セクション生成
(OP/メイントーク/From the Lab/ED) → 固定文を「番組の並び」の順に
差し込んで結合 → 英語チェッカー (単語数・形式) →
fix ループ (最大 --fix-rounds 周、既定3)。fix のあとは固定文
ガードで、書き換えられた固定文を結合時の文面に復元してから
再チェックする。

ねるるの日常 (make_nichijo.py) の型を踏襲し、配役・構成・言語を
海外ガジェット層向けの英語番組へ置き換えたもの。英語台本なので
読み辞書と gadget_check は使わず、チェッカーは本ファイルに内蔵する
(セクション別単語数、行頭ホスト名形式、日本語混入の検出)。
台本総量の目安は 3,600〜4,200語 (英語140語/分で26〜30分)。

- 共通部品は prompts/parts/gadgetlab-common.md の ## ブロックを
  {共通:名前} へ差し込む (# コメント行は除く)
- 固定文も同ファイルの「固定文」ブロックを正とする

出力:
  gadgetlab_program_raw.txt    結合直後
  gadgetlab_program_fixed.txt  fix ループ後の最終版
  materials.json               お題・Labネタ・放送日の記録

Usage:
  python3 tools/make_gadgetlab.py --out-dir <dir> \
      [--topics-json topics.json] [--fix-rounds 3]
  topics.json は {topic, lab_topic, date}。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = Path.home() / ("workspace/custom-connectors/custom.anthropic/"
                        "bin/anthropic_api.py")
MODEL = os.environ.get("RADIO_MODEL", "claude-haiku-5-5")  # 他番組と同じ既定。RADIO_MODEL で差し替え可能

TOPIC = "Starting a homelab: what to buy first and what to skip"
LAB_TOPIC = ("This station itself: Neruru's Room runs around the clock "
             "from a home server in Japan using AzuraCast, an "
             "open-source radio automation system, with AI-generated "
             "talk programs produced automatically every day")
BROADCAST_DATE = datetime.date.today()

WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday",
                 "Friday", "Saturday", "Sunday"]

# セクション別の単語数目安 (下限, 上限)。固定文と合わせて
# 総量 3,600〜4,200語に収まる配分。チェッカーと修正指示に使う
SECTION_WORDS = {
    "opening": (300, 520),
    "topic": (1650, 2200),
    "lab": (750, 1150),
    "ending": (250, 470),
}
TOTAL_WORDS = (3600, 4200)

LINE_RE = re.compile(r"^(Emma|Liam):\s*(.+)$")
WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['-][A-Za-z0-9]+)*")
JAPANESE_RE = re.compile(r"[぀-ヿ㐀-鿿]")


def season_of(month: int) -> str:
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "autumn"
    return "winter"


def broadcast_info() -> str:
    """プロンプトへ渡す放送日の情報 (日付・曜日・季節)。"""
    d = BROADCAST_DATE
    return (f"The broadcast date is {WEEKDAY_NAMES[d.weekday()]}, "
            f"{d.strftime('%B')} {d.day}, {d.year}. "
            f"The season in Tokyo is {season_of(d.month)}. "
            f"The show airs at 2 a.m. Tokyo time.")


def load_blocks() -> dict[str, str]:
    text = (ROOT / "prompts/parts/gadgetlab-common.md").read_text()
    blocks: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if current is not None:
                blocks[current] = "\n".join(buf).strip()
            current = line[3:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        blocks[current] = "\n".join(buf).strip()
    for name, body in blocks.items():
        lines = [ln for ln in body.splitlines()
                 if not ln.startswith("#")
                 and not (ln.startswith("（") and ln.endswith("）"))]
        blocks[name] = "\n".join(lines).strip()
    return blocks


def load_fixed() -> dict[str, list[str]]:
    """固定文ブロックを ### 小見出しごとに分けて読む。

    load_blocks は # コメント行を除くため ### 小見出しも消えてしまう。
    固定文だけは生ファイルから直接読む。
    """
    text = (ROOT / "prompts/parts/gadgetlab-common.md").read_text()
    fixed: dict[str, list[str]] = {}
    in_fixed = False
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            in_fixed = line[3:].strip() == "固定文"
            current = None
            continue
        if not in_fixed:
            continue
        if line.startswith("### "):
            current = line[4:].strip()
            fixed[current] = []
        elif current is not None and LINE_RE.match(line.strip()):
            fixed[current].append(line.strip())
    return fixed


def fill(template: str, blocks: dict[str, str], **vars: str) -> str:
    out = template
    for name, body in blocks.items():
        out = out.replace("{共通:" + name + "}", body)
    for k, v in vars.items():
        out = out.replace("{" + k + "}", v)
    return out


PROVIDER = os.environ.get("RADIO_LLM", "anthropic")
GEMINI_HELPER = Path.home() / ("workspace/custom-connectors/custom.google-gemini/"
                               "bin/gemini_api.py")
GEMINI_MODEL = "gemini-3.8-flash"


def _call_anthropic_direct(prompt: str, budget: int) -> tuple[str, str]:
    """ANTHROPIC_API_KEY がある環境（コンテナ等）では API を直接叩く。"""
    import urllib.request
    body = json.dumps({
        "model": MODEL, "max_tokens": budget,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                 "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as resp:
        d = json.loads(resp.read())
    for b in d.get("content", []):
        if b.get("type") == "text":
            return b["text"].strip(), str(d.get("stop_reason"))
    return "", str(d.get("stop_reason"))


def _call_once(prompt: str, budget: int) -> tuple[str, str]:
    """LLM を1回呼んで (本文, 終了理由) を返す。本文が無い場合は ("", 理由)"""
    if PROVIDER != "gemini" and os.environ.get("ANTHROPIC_API_KEY"):
        return _call_anthropic_direct(prompt, budget)
    if PROVIDER == "gemini":
        p = subprocess.run(
            [sys.executable, str(GEMINI_HELPER), "generate",
             "--model", GEMINI_MODEL, "--max-tokens", str(budget),
             "--prompt", prompt, "--thinking-level", "LOW"],
            capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            raise RuntimeError(f"LLM call failed: {p.stderr[-500:]}")
        d = json.loads(p.stdout)
        cands = d.get("candidates") or []
        if not cands:
            return "", f"no candidates: {d.get('promptFeedback')}"
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(pt.get("text", "") for pt in parts
                       if not pt.get("thought"))
        return text.strip(), str(cands[0].get("finishReason"))
    p = subprocess.run(
        [sys.executable, str(HELPER), "messages", "--model", MODEL,
         "--max-tokens", str(budget), "--prompt", prompt,
         "--thinking", "disabled"],
        capture_output=True, text=True, timeout=900)
    if p.returncode != 0:
        raise RuntimeError(f"LLM call failed: {p.stderr[-500:]}")
    d = json.loads(p.stdout)
    # Sonnet 系は thinking ブロックが先に返ることがあるので、text ブロックを探す
    for b in d.get("content", []):
        if b.get("type") == "text":
            return b["text"].strip(), str(d.get("stop_reason"))
    return "", str(d.get("stop_reason"))


def call_llm(prompt: str, max_tokens: int) -> str:
    # thinking が予算を食い切ると本文が出ないことがある。その場合は
    # 予算を広げて1回だけ再試行する。Gemini の 503 (需要過多) は
    # 少し待って最大3回まで再試行する
    reason = ""
    for budget in (max_tokens, min(max_tokens * 3, 32768)):
        text = ""
        for attempt in range(4):
            try:
                text, reason = _call_once(prompt, budget)
                break
            except RuntimeError as e:
                if PROVIDER == "gemini" and "503" in str(e) and attempt < 3:
                    time.sleep(45)
                    continue
                raise
        if text:
            return text
        if reason not in ("max_tokens", "MAX_TOKENS"):
            break
    raise RuntimeError(f"no text in response: reason={reason}")


def strip_fence(text: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())


def count_words(text: str) -> int:
    """台本の単語数 (話者ラベルは数えない)。"""
    total = 0
    for line in text.splitlines():
        m = LINE_RE.match(line.strip())
        body = m.group(2) if m else line
        total += len(WORD_RE.findall(body))
    return total


def restore_fixed_lines(before: str, after: str,
                        fixed_lines: list[str]) -> tuple[str, list]:
    """fix で書き換え・削除された固定文を、結合時の文面に復元する。

    戻り値: (復元後のテキスト, [(復元した固定文, 行番号), ...])
    似た行があれば置き換え、無ければ次の固定文の直前に挿入する。
    """
    import difflib
    from collections import Counter

    expected = list(fixed_lines)
    a_raw = after.splitlines()
    counts = Counter(a_raw)
    missing = []
    for raw in expected:
        if counts[raw] > 0:
            counts[raw] -= 1
        else:
            missing.append(raw)

    restored = []
    exp_set = set(expected)
    for raw in missing:
        best_i, best_r = -1, 0.0
        for i, cand in enumerate(a_raw):
            if cand in exp_set or not cand.strip():
                continue
            r = difflib.SequenceMatcher(None, cand, raw).ratio()
            if r > best_r:
                best_i, best_r = i, r
        if best_i >= 0 and best_r >= 0.5:
            a_raw[best_i] = raw
            exp_set.add(raw)
            restored.append((raw, best_i + 1))
            continue
        insert_at = len(a_raw)
        pos = expected.index(raw)
        for nxt in expected[pos + 1:]:
            if nxt in a_raw:
                insert_at = a_raw.index(nxt)
                break
        a_raw[insert_at:insert_at] = [raw, ""]
        exp_set.add(raw)
        restored.append((raw, insert_at + 1))
    return "\n".join(a_raw).strip() + "\n", restored


def check_script(text: str, section_ranges: dict[str, tuple[int, int]],
                 fixed_lines: list[str]) -> list[tuple[str, str, str]]:
    """英語チェッカー。戻り値は [(レベル, 報告文, 修正指示), ...]。

    section_ranges はセクション名 -> (開始行, 終了行) (1始まり、両端含む)。
    修正指示が空の指摘は fix ループの対象にしない (報告のみ)。
    """
    findings: list[tuple[str, str, str]] = []
    lines = text.splitlines()
    fixed_set = set(fixed_lines)
    prev_speaker = None
    prev_fixed = False
    for i, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        m = LINE_RE.match(line)
        if not m:
            findings.append((
                "ERROR", f"line {i}: not a dialogue line: {line[:60]}",
                f"Line {i} is not dialogue. Rewrite it as an Emma or "
                f"Liam line, or delete the whole line if it is a "
                f"heading or stage direction."))
            prev_speaker = None
            prev_fixed = False
            continue
        speaker, body = m.group(1), m.group(2)
        # 固定文の前後は同じ話者が続いてよい (お題紹介 Emma → Emma の振り等)
        if (speaker == prev_speaker and line not in fixed_set
                and not prev_fixed):
            findings.append((
                "FIX", f"line {i}: {speaker} speaks twice in a row",
                f"Line {i}: {speaker} also spoke the previous turn. "
                f"Insert a short reaction from the other host before "
                f"line {i}, or merge the two turns."))
        prev_speaker = speaker
        prev_fixed = line in fixed_set
        if JAPANESE_RE.search(body):
            findings.append((
                "ERROR", f"line {i}: Japanese text in English script",
                f"Line {i} contains Japanese characters. Rewrite the "
                f"whole line in English, explaining any Japanese term "
                f"in English words."))
        if re.search(r"[\[\]*_]|\(\w+\)", body) and line not in fixed_set:
            findings.append((
                "FIX", f"line {i}: symbols or parentheses in dialogue",
                f"Line {i} contains brackets, asterisks, or a "
                f"parenthesized aside. Rewrite the line without them, "
                f"working any explanation into the sentence."))
    for raw in fixed_lines:
        if raw not in lines:
            findings.append((
                "ERROR", f"fixed line missing: {raw[:60]}", ""))
    for name, (lo, hi) in section_ranges.items():
        if name not in SECTION_WORDS:
            continue
        words = count_words("\n".join(lines[lo - 1:hi]))
        low, high = SECTION_WORDS[name]
        if words < low:
            findings.append((
                "FIX",
                f"section {name}: {words} words (target {low}-{high})",
                f"The {name} section (lines {lo} to {hi}) is about "
                f"{low - words} words short. Add turns within that "
                f"range, expanding concrete examples and questions, "
                f"without changing existing lines."))
        elif words > high:
            findings.append((
                "FIX",
                f"section {name}: {words} words (target {low}-{high})",
                f"The {name} section (lines {lo} to {hi}) is about "
                f"{words - high} words too long. Trim turns within "
                f"that range, keeping the conversation natural."))
    total = count_words(text)
    if total < TOTAL_WORDS[0]:
        findings.append((
            "FIX", f"total {total} words (target "
                   f"{TOTAL_WORDS[0]}-{TOTAL_WORDS[1]})", ""))
    elif total > TOTAL_WORDS[1]:
        findings.append((
            "FIX", f"total {total} words (target "
                   f"{TOTAL_WORDS[0]}-{TOTAL_WORDS[1]})",
            f"The whole script is about {total - TOTAL_WORDS[1]} "
            f"words too long. Trim the longest section, keeping the "
            f"conversation natural."))
    return findings


def numbered_script(text: str) -> str:
    return "\n".join(f"[{i}] {line}" if line.strip() else ""
                     for i, line in enumerate(text.splitlines(), start=1))


def last_turns(script: str, n: int = 2) -> str:
    turns = [ln for ln in script.splitlines() if ln.strip()]
    return "\n\n".join(turns[-n:])


def main() -> int:
    global TOPIC, LAB_TOPIC, BROADCAST_DATE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(ROOT / "test/gadgetlab_trial"))
    ap.add_argument("--topics-json",
                    help="お題の JSON {topic, lab_topic, date}。"
                         "あれば既定のお題を差し替える")
    ap.add_argument("--fix-rounds", type=int, default=3,
                    help="fix ループの最大周数 (0 で無効、既定3)")
    args = ap.parse_args()
    if args.topics_json:
        cfg = json.loads(Path(args.topics_json).read_text())
        TOPIC = cfg.get("topic", TOPIC)
        LAB_TOPIC = cfg.get("lab_topic", LAB_TOPIC)
        if cfg.get("date"):
            BROADCAST_DATE = datetime.date.fromisoformat(cfg["date"])
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    print(f"[gadgetlab] date={BROADCAST_DATE} topic={TOPIC}", flush=True)

    blocks = load_blocks()
    steps = ROOT / "prompts/steps"
    info = broadcast_info()

    # --- 1. ネタ出し (メイントーク) ---
    ideation_tpl = (steps / "gadgetlab-ideation.md").read_text()
    prompt = fill(ideation_tpl, blocks, topic=TOPIC, topic_note="none")
    material = strip_fence(call_llm(prompt, 3000))
    (out / "ideation_topic.json").write_text(material)
    print("[ideation] topic done", flush=True)

    # --- 固定文 (番組の並び順) ---
    # 固定文は gadgetlab-common.md の「固定文」を正とする (ここに直書きしない)
    fx = load_fixed()

    def _fx_many(name: str) -> list[str]:
        if name not in fx or not fx[name]:
            raise SystemExit(
                f"gadgetlab-common.md の固定文に「{name}」がありません")
        return [ln.replace("{topic}", TOPIC) for ln in fx[name]]

    def _fx_one(name: str) -> str:
        return _fx_many(name)[0]

    fixed = {
        "greet": _fx_many("挨拶"),
        "show": _fx_one("番組名"),
        "topic_intro": _fx_one("お題紹介"),
        "lab_intro": _fx_one("コーナー紹介"),
        "credit": _fx_one("提供"),
        "sponsors": _fx_many("スポンサー紹介"),
        "close": _fx_many("締め"),
    }
    fixed_lines = (fixed["greet"] + [fixed["show"], fixed["topic_intro"],
                                     fixed["lab_intro"], fixed["credit"]]
                   + fixed["sponsors"] + fixed["close"])

    # --- 2. セクション生成 ---
    sections: dict[str, str] = {}

    tpl = (steps / "gadgetlab-section-opening.md").read_text()
    sections["opening"] = call_llm(
        fill(tpl, blocks, prev_line=fixed["show"],
             next_line=fixed["topic_intro"], broadcast_info=info), 2500)
    print("[section] opening done", flush=True)

    tpl = (steps / "gadgetlab-section-topic.md").read_text()
    sections["topic"] = call_llm(
        fill(tpl, blocks, material_json=material,
             prev_line=last_turns(sections["opening"]),
             next_line=fixed["lab_intro"], topic=TOPIC), 7000)
    print("[section] topic done", flush=True)

    tpl = (steps / "gadgetlab-section-lab.md").read_text()
    sections["lab"] = call_llm(
        fill(tpl, blocks, lab_topic=LAB_TOPIC,
             prev_line=fixed["lab_intro"]), 4500)
    print("[section] lab done", flush=True)

    talked = [f"Main topic: {TOPIC}"]
    try:
        pts = json.loads(material)["points"][:2]
        talked += [f"- {p}" for p in pts]
    except Exception:
        pass
    talked.append(f"From the Lab: {LAB_TOPIC}")
    tpl = (steps / "gadgetlab-section-ending.md").read_text()
    sections["ending"] = call_llm(
        fill(tpl, blocks, talked="\n".join(talked),
             prev_line=last_turns(sections["lab"])), 2500)
    print("[section] ending done", flush=True)

    for name, body in sections.items():
        (out / f"section_{name}.txt").write_text(body)

    # --- 3. 結合 (番組の並び) ---
    named_parts: list[tuple[str, str]] = (
        [(f"greet{i}", g) for i, g in enumerate(fixed["greet"], start=1)]
        + [("show", fixed["show"]), ("opening", sections["opening"]),
           ("topic_intro", fixed["topic_intro"]),
           ("topic", sections["topic"]),
           ("lab_intro", fixed["lab_intro"]), ("lab", sections["lab"]),
           ("ending", sections["ending"]), ("credit", fixed["credit"])]
        + [(f"sponsor{i}", s)
           for i, s in enumerate(fixed["sponsors"], start=1)]
        + [(f"close{i}", c) for i, c in enumerate(fixed["close"], start=1)])
    parts = [text for _name, text in named_parts]
    raw_full = "\n\n".join(p.strip() for p in parts) + "\n"
    (out / "gadgetlab_program_raw.txt").write_text(raw_full)
    print(f"[assemble] raw ({count_words(raw_full)} words)", flush=True)

    # セクションの行範囲 (チェッカー用)。結合時の行位置から求める。
    # fix で行数が変わるため、各周のチェック前に現在の台本から
    # 固定文の位置を手がかりに引き直す
    def section_ranges(text: str) -> dict[str, tuple[int, int]]:
        lines = text.splitlines()

        def find(raw: str, start: int = 0) -> int:
            for i in range(start, len(lines)):
                if lines[i].strip() == raw:
                    return i + 1
            return -1

        show = find(fixed["show"])
        topic_intro = find(fixed["topic_intro"])
        lab_intro = find(fixed["lab_intro"])
        credit = find(fixed["credit"])
        ranges = {}
        if 0 < show < topic_intro:
            ranges["opening"] = (show + 1, topic_intro - 1)
        if 0 < topic_intro < lab_intro:
            ranges["topic"] = (topic_intro + 1, lab_intro - 1)
        if 0 < lab_intro < credit:
            # lab と ending の境は固定文が無いので、結合時の比率で割る
            lab_words = count_words(sections["lab"])
            end_words = count_words(sections["ending"])
            span = credit - lab_intro - 1
            split = lab_intro + max(
                1, round(span * lab_words / max(1, lab_words + end_words)))
            ranges["lab"] = (lab_intro + 1, split)
            ranges["ending"] = (split + 1, credit - 1)
        return ranges

    (out / "materials.json").write_text(json.dumps(
        {"topic": TOPIC, "lab_topic": LAB_TOPIC,
         "broadcast_date": BROADCAST_DATE.isoformat()},
        ensure_ascii=False, indent=1))

    # --- 4. 機械チェック + fix ループ ---
    def run_check(text: str):
        return check_script(text, section_ranges(text), fixed_lines)

    def print_findings(findings, label: str) -> None:
        for level, msg, _fix in findings:
            print(f"[check] {level}: {msg}", flush=True)
        print(f"[check] {label}: {len(findings)} findings, "
              f"{count_words(current)} words", flush=True)

    current = raw_full
    findings = run_check(current)
    print_findings(findings, "initial")

    fix_tpl = (steps / "gadgetlab-fix.md").read_text()
    for rnd in range(1, args.fix_rounds + 1):
        instructions = [fix for _lv, _msg, fix in findings if fix]
        if not instructions:
            print(f"[fix] round{rnd}: 修正対象なし、ループ終了", flush=True)
            break
        prompt = fill(fix_tpl, blocks,
                      fix_instructions="\n".join(
                          f"- {ins}" for ins in instructions),
                      numbered_script=numbered_script(current))
        (out / f"fix_prompt_round{rnd}.txt").write_text(prompt)
        new_text = None
        for attempt in range(2):
            resp = call_llm(prompt, 16384)
            # 修正係が行番号つきで返してくることがあるので、先頭の [N] を落とす
            resp_lines = [re.sub(r"^\[\d+\]\s*", "", ln)
                          for ln in resp.splitlines()]
            start = next((i for i, ln in enumerate(resp_lines)
                          if LINE_RE.match(ln.strip())), None)
            if start is not None:
                new_text = "\n".join(resp_lines[start:]).strip() + "\n"
                break
            print(f"[fix] round{rnd}: 応答に台本が含まれていない"
                  f" (試行{attempt + 1})", flush=True)
        if new_text is None:
            # 2回とも台本の形で返らなかった場合は、その周を諦めて直前の原稿を残す
            print(f"[fix] round{rnd}: 修正を諦めてループ終了", flush=True)
            break
        new_text, restored = restore_fixed_lines(current, new_text,
                                                 fixed_lines)
        for raw, ln in restored:
            print(f"[fix] round{rnd}: 固定文の書き換えを復元 "
                  f"({ln}行目): {raw[:40]}…", flush=True)
        current = new_text
        (out / f"gadgetlab_program_round{rnd}.txt").write_text(current)
        findings = run_check(current)
        print_findings(findings, f"round{rnd}")

    (out / "gadgetlab_program_fixed.txt").write_text(current)
    print(f"[fix] final: {count_words(current)} words", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
