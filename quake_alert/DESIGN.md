# 緊急地震速報 割り込み放送 (プロトタイプ) 設計

AzuraCast のラジオに、緊急地震速報 (EEW) を「Streamer (DJ) のライブ割り込み」
として流す仕組み。検知したら専用 Streamer として接続し、AutoDJ を引き継いで
速報を読み上げ、切断すれば通常放送に自動で戻る。

## 位置づけ (大事)

- P2P地震情報の公式仕様書自身が、EEW としての利活用は「無保証・非推奨」と
  明記している。無料ソースの遅延 (JSON API で約1秒＋処理) と配信バッファの
  遅延 (数十秒) もあるため、**スマホの EEW より速くはならない**。
- これは身を守る防災装置ではなく、「自分のラジオがちゃんと割り込んで
  知らせる」体験と記録のための機能として作る。

## 全体構成

```
P2P地震情報 API ──(10秒ポーリング)──> quake_watch.py (検知デーモン)
                                         │ 条件に合う EEW を検出
                                         │ event JSON を spool/ に書く
                                         │ (任意) Discord 通知
                                         v
                              alert_broadcast.py (放送実行部)
                                         │ Streamer として AzuraCast に接続
                                         │ チャイム→固定文→詳細(TTS)→締め
                                         v
                              AzuraCast (AutoDJ 引き継ぎ → 復帰)
```

- 検知と放送を分ける。検知デーモンは常駐、放送部はイベント毎に起動して
  終わればプロセスが消える (常駐部品を増やさない)。
- プロトタイプの範囲では、検知デーモンの既定は **ログのみ** (放送しない)。
  `--broadcast` を付けたときだけ放送部を起動する。

## 検知 (quake_watch.py)

- ソース: P2P地震情報 JSON API v2 `GET /history` (無料・二次利用可)
  - レート制限は 60 リクエスト/分。10秒間隔 (6/分) なら十分余裕がある
  - 本番: `https://api.p2pquake.net/v2`
  - テスト: サンドボックス `https://api-v2-sandbox.p2pquake.net/v2`
    (2023年の実イベントを再生配信する公式テスト環境。地震が無くても
    検知〜放送の全経路を試せる)
- 取得は `codes` にコードを1つずつ指定して行う (カンマ区切りの複数指定は
  400 になることを実測で確認)。10秒間隔×2コード = 12リクエスト/分。
- 監視コード:
  - **556 = 緊急地震速報（警報）** ← 放送トリガーはこれ
    `issue.eventId` / `issue.serial`、`cancelled`、
    `earthquake.hypocenter {name, magnitude, depth}`、
    `areas[] {pref, name, scaleFrom, scaleTo}` (震度は 45=5弱, 50=5強,
    55=6弱, 60=6強, 70=7 の数値コード)
  - 551 = 地震情報 (確定した震度)。プロトタイプでは記録のみ。
    将来の「続報スポット」用
- 発動条件 (プロトタイプの既定):
  - code 556 かつ `cancelled == false`
  - areas の `scaleTo` の最大値が **45 (震度5弱) 以上** (= 警報の発表基準)
  - 同じ `eventId` では最初の1回だけ (続報 serial は記録のみ)
- 重複排除は state ファイル (処理済み eventId の集合) で行う。
  API が同じ情報を複数回返すことは仕様上あり得る。

## 放送の構成 (alert_broadcast.py)

実際の速報放送の流れに寄せた5部構成。全体で約40〜60秒。

| # | 内容 | 音源 |
|---|------|------|
| 1 | チャイム (約3秒) | 自前生成の2音アラート (JMA/NHK のチャイム音そのものは使わない) |
| 2 | 「緊急地震速報です。緊急地震速報です。」 | 固定文 (事前合成) |
| 3 | 詳細: 震源地・マグニチュード・最大予測震度・強い揺れの地域 (最大3つ) | **その場で VOICEVOX 合成** (テンプレートにデータ流し込み) |
| 4 | 「落ち着いて、身を守ってください。…」 | 固定文 (事前合成) |
| 5 | 「緊急地震速報をお伝えしました。」 | 固定文 (事前合成) |

- 話者はラジオの声と揃える (既定: 四国めたん id=2、設定で変更可)。
- 詳細の文例 (サンドボックスの実イベント: 2023-05-11 千葉県南部 M5.5):
  > 「千葉県南部で地震が発生しました。マグニチュードは5.5です。
  > 最大震度5弱が予想されます。千葉県南部、千葉県北東部では、
  > 強い揺れに警戒してください。」

## 放送エンジン (途切れないための仕組み)

- Streamer 接続は **Icecast SOURCE プロトコルを直接喋る** (自前ソケット)。
  ffmpeg の icecast 出力はマウント "/" を「未指定」として拒否するが、
  AzuraCast のマウントは "/" が正規の値 (局の接続情報画面に表示される。
  2026-12-05 の実地テストで確認)。そのため、エンコードだけ ffmpeg に
  任せ (PCM → MP3 を stdout へ)、接続と送出は DJ ソフト (BUTT 等) と
  同じ `SOURCE / HTTP/1.0` ハンドシェイクで行う。
- 音声は VOICEVOX のネイティブ形式 (24kHz / 16bit / mono PCM) のまま流す。
  サンプリング変換を挟まないので構成が単純。局側の形式変換は
  AzuraCast (Liquidsoap) が引き継ぎ時に行う。
- **先行バッファ方式**: 合成スレッドが詳細の行を先行合成してキューに積み、
  送出スレッドが実時間ペースで ffmpeg に書き込む。
  実測で合成は再生の約5倍速 (1行 約1.2〜1.9秒 vs 再生 8〜10秒) なので、
  3行先行すれば通常は枯れない。キューが空の間は無音 PCM を送って
  接続を維持する (無音でも「放送が途切れた」扱いにはならない)。
- チャイム＋固定文 (約15秒) が流れている間に詳細の先行合成が始まるため、
  詳細の頭からバッファは溜まった状態で入れる。

### フェイルセーフ

- 放送全体の上限時間 (既定 240秒) を超えたら送出を止めて切断する
- ロックファイルで多重起動を防ぐ (放送は常に1本だけ)
- SIGTERM / 例外時も ffmpeg を閉じて切断する (AutoDJ に戻す)
- Streamer のパスワードは環境変数でのみ受け取る。リポジトリに書かない

## アセット準備 (prepare_assets.py)

初回だけ実行し、`assets/` に以下を作る:

- `chime.wav` — 純 Python で生成する2音アラート (24kHz mono)
- `fixed_1.wav` 〜 `fixed_3.wav` — 固定文を VOICEVOX で合成

## 設定 (環境変数)

| 変数 | 内容 |
|------|------|
| `VOICEVOX_HOST` / `VOICEVOX_HOSTS` | 合成先 (ラジオ側と同じ) |
| `QUAKE_SPEAKER` | 話者 id (既定 2) |
| `QUAKE_STREAM_HOST` | AzuraCast のホスト (既定 192.168.108.200) |
| `QUAKE_STREAM_PORT` | Streamer 接続ポート |
| `QUAKE_STREAM_MOUNT` | マウント名 (この局では `/`) |
| `QUAKE_STREAM_USER` / `QUAKE_STREAM_PASSWORD` | Streamer 認証情報 |
| `QUAKE_AZURACAST_API` | DJ放送中ガード用の API ベース (既定 `http://192.168.108.200/api`) |
| `QUAKE_STATION_SHORTCODE` | ガード対象の局 (既定 `nerurus_room_rest`) |
| `QUAKE_API_BASE` | 検知 API (本番/サンドボックス切替) |
| `QUAKE_MIN_SCALE_TO` | 発動する最大予測震度の下限 (既定 45) |
| `DISCORD_WEBHOOK_URL` | 検出時の通知先 (任意) |

## テスト手順

1. `python3 prepare_assets.py` でアセットを作る
2. `python3 alert_broadcast.py --test --dry-run /tmp/test.mp3` で
   音声だけ確認する (実エンジンで約25秒)
3. Streamer 接続情報を環境変数に入れて
   `python3 alert_broadcast.py --test` で実接続し、引き継ぎと
   AutoDJ への復帰を確認する
4. 検知は `QUAKE_API_BASE` をサンドボックスにして
   `python3 quake_watch.py --once` で確認できる

## 本番運用 (2026-12-05 決定・設置)

- 発動範囲: **警報級 (最大予測震度5弱以上) は全国どこでも** (優が決定)
- 常駐: ホスト (op3060m) の systemd サービス `quake-watch` として
  `quake_watch.py --broadcast` を動かす。同梱の `quake-watch.service` と
  `quake-watch.env.example` (→ `quake-watch.env`、chmod 600) を使う。
  ログは `journalctl -u quake-watch -f` で追える
- **DJ放送中ガード**: 放送直前に AzuraCast の nowplaying API
  (`/api/nowplaying/<shortcode>`) を確認し、生放送中の Streamer が
  いれば割り込まずに見送る (ログに残る)。判定に失敗した場合は放送を
  優先する (警告ログのみ)。手動テストでガードを外す場合は
  `alert_broadcast.py --force`

## 未決事項・将来

- 551 (地震情報) を使った「続報スポット」(確定震度の読み上げ)
- 検知の WebSocket 化 (P2P の /ws、遅延短縮)
- 複数局への同時割り込み (現在は id=11 のみ)