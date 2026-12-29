# radio-admin (LAN内限定 管理UI)

azuracast_program Stack 内の別コンテナ。`http://192.168.108.200:8932/`

## できること (v1)
- パワープレイ: 現在の曲表示、nas_music 内MP3検索、選択して差し替え
  (`py/tools/make_powerplay.py` をそのまま実行するので手動時と同一処理)
- 番組編成: `schedule/*.yaml` の枠ごとの種別変更。次の生成枠から反映、再起動不要
- お題プール: state 側の実プール表示・追加 (削除なし、重複チェック付き、原子書き込み)
- 生成状態: 各枠サイドカーの一覧

## 認証
Stack 環境変数 `ADMIN_TOKEN` を設定するとトークン必須になる。
**未設定時は LAN 内の誰でも操作できる。** 外部公開はしないこと
(Cloudflare Tunnel 等に載せない)。

## マウント
output (rw: powerplay書き込み・nas_music読み取り)、state (rw: お題実プール)、
schedule (rw: 編成)、py (ro: make_powerplay実行)、assets (ro: ジングル)。
