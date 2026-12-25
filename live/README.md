# Neruru Live

「ねるるの日常」YouTubeライブ配信。オリジナルキャラが放送に合わせて口パクし、
曲名・アートワーク・リスナー数をリアルタイム表示する。サーバー完結・OBS不要。

## 構成

```
page/index.html   キャラ表示ページ（口パク・まばたき・nowplaying表示）
Dockerfile        Chromium + Xvfb + PulseAudio + ffmpeg(VAAPI)
entrypoint.sh     ページ描画 → キャプチャ → RTMP送信（自動再起動ループ付き）
docker-compose.yml Portainer Stack用
```

- 音声はページがストリームを再生し、PulseAudio null sink 経由で ffmpeg が拾う（口パクと完全同期）
- 口パクは実音量連動（ストリームのCORSでOrigin反射を確認済み）。塞がれた場合は疑似リズムに自動フォールバック
- エンコードは QuickSync (VAAPI) 720p30。`ENCODER=x264` でソフトウェアエンコードに切替可
- コーナー判定（v2）: nowplaying の playlist 名・タイトルからニュース／天気／交通／
  POWER PLAY／Gadget Lab／眠れない話／日常を判定し、バッジ・アクセント色・
  キャラのパーカー／ヘッドホン色を切替。次番組（編成表から計算）・次の曲・
  曲の進行バー・リクエストバッジも表示。`?demo=1` ではテーマが4秒ごとに循環する

## デプロイ（Portainer）

このフォルダはラジオrepo（gemini-voicevox-radio）の `live/` 配下にある。
compose は `build: .` 方式のため、Portainer Webエディタに貼るだけでは
ビルド材料が無く失敗する。次のどちらかで登録する。

方法A（Repository方式）:
1. Stack を Repository 方式で作成し、ラジオrepoを指定
   （compose path: `live/docker-compose.yml`）
2. 環境変数 `YT_STREAM_KEY` にYouTubeライブのストリームキーを設定
3. Deploy。更新時は Pull and redeploy

方法B（ホストでビルドしてイメージ指定Stack）:
1. ホスト clone で `git pull` 後、`cd live && docker build -t neruru-live .`
2. Portainer で Webエディタ方式の Stack を作り、compose の `build: .` を
   `image: neruru-live` に置き換えた内容を貼る（環境変数はStack側で設定）
3. 更新時はホストで pull＋再ビルドしてから Stack を再デプロイ

初回は環境変数に `TEST_RECORD=1` を足すと、YouTubeへ送らず60秒mp4録画して
`live/data/`（方法Bでは volume の `./data`）に出力するので、
映像・音声・口パクを先に確認できる。本番切替は `TEST_RECORD` を外して
キーを入れ再デプロイ。

## ページのURLパラメータ

| パラメータ | 意味 |
|---|---|
| `?demo=1` | 疑似音量・疑似曲情報で単体確認 |
| `?mute=1` | 音声再生なし（口パクは疑似） |
| `?char=<画像URL>` | 本番キャラ絵に差し替え（透過PNG推奨） |
| `?stream=<URL>` / `?api=<URL>` | ストリーム / nowplaying API 差し替え |

## 次の進化候補

- 本番キャラ絵（パーツ分けPNG: 体・目開/閉・口開/半/閉）
- 番組ごとのキャラ切替（テーマ色切替はv2で実装済み。キャラ絵自体の切替は本番絵待ち）
- 話者連動（生成台本の話者タイミングをサイドカーJSONに出して、喋ってるキャラだけ口を動かす）
- YouTubeチャット連携（コメント表示・リアクション）
- 背景を専用の部屋イラストへ（時間帯で昼/夕/夜）
