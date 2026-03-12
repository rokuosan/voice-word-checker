# YouTube Live Word Counter

YouTubeライブ配信の音声をリアルタイムで文字起こしし、指定語の出現回数をカウントします。

## 前提
- Python 3.10+
- `ffmpeg` がインストール済み
- `yt-dlp` が配信URLを解決できる環境

## インストール
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 使い方
```bash
python stream_keyword_counter.py "https://www.youtube.com/watch?v=..." -w "注目" -w "質問" --print-transcript
```

## オプション
- `-w / --word`: カウントしたい語を複数回指定（必須）
- `--model`: whisperモデル (`tiny`/`base`/`small`/`medium`/`large-v3`)
- `--device`: `cpu` または `cuda`
- `--lang`: 文字起こし言語 (`ja`, `en` など)
- `--chunk`: 何秒ごとに文字起こしを実行するか（デフォルト5秒）
- `--sample-rate`: ffmpeg出力サンプリングレート（デフォルト16000）
- `--print-transcript`: 認識テキストを表示
- `--js-runtime`: yt-dlpのJavaScriptランタイムを明示 (`node:/path/to/node` など)

## 注意
- この実装はストリーミング文字起こしを小分けにして順次処理するため、100%のリアルタイム性を保証するものではありません。
- 長時間運用する場合は、`--model`を高速化したもの（`tiny`）にするか、GPUを使ってください。
- `--print-transcript` を使うと、`[playback=.., elapsed=..]` 形式で時刻を表示します。
  `playback` はYouTube配信開始時刻推定値から計算した再生位置（時刻差）で、`elapsed` は実行開始からの経過時間です。
  ネットワーク遅延や再接続があると `playback` はYouTube上のシーク位置と数秒〜数十秒程度ズレる場合があります。

## 同義語グループ（YAML）でのカウント

YAMLを使うと、表記ゆれを1カテゴリとしてまとめて数えられます。
モデル名もYAMLで指定可能です。

`keyword_groups.sample.yml` の例:

```yml
model: small

groups:
  ありがと:
    - "ありがとう"
    - "有り難う"
    - "サンキュー"
```

起動:

```bash
python3 stream_keyword_counter.py "https://www.youtube.com/watch?v=..." --groups keyword_groups.sample.yml --print-transcript
```

`--model` を明示的に指定した場合はYAMLより優先されます。
`-w` と併用して、手動の語とYAMLグループを同時に指定できます。

### yt-dlp の JavaScript ランタイム警告対策

Node が入っているのに警告が出る場合は、実行環境の PATH に Node が見つからないケースがあります。
本体は起動時に `--js-runtime` オプションで明示指定できるようにしています。

```bash
python3 stream_keyword_counter.py "https://www.youtube.com/watch?v=..." \
  --groups keyword_groups.sample.yml \
  --js-runtime "node:/Users/rokuosan/.local/bin/node" \
  --print-transcript
```

`deno` を使う場合は `--js-runtime "deno:/usr/bin/deno"` のように指定してください。
