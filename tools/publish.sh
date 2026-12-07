#!/bin/bash
# 局を GitHub Pages に公開する：gh-pages ブランチを「main の中身＋直近の音声」のコミット 1 つで上書きする。
# 音声は git の履歴に入らない（古い音声は履歴ごと消える）。直近の日数と音声のフォルダは station.json の audio（既定 30 日、audio/）。
# usage: tools/publish.sh   （局のリポジトリの中で。origin に push できること）
# 共有カード（share/）も作る：Pillow のある python を SHARE_PYTHON に、日本語の入ったフォントを SHARE_FONT に（tools/share.py）
set -euo pipefail
export PYTHONUTF8=1                               # read and write UTF-8 also on Windows
# python3 か python のうち、動くほう（Windows の python3 はストアへの案内だけのことがある）
PYTHON=${PYTHON:-$(for p in python3 python; do "$p" -c "import sys" >/dev/null 2>&1 && { echo "$p"; break; }; done)}
[ -n "$PYTHON" ] || { echo "python が見つかりません" >&2; exit 1; }
cd "$(git rev-parse --show-toplevel)"
read -r DIR KEEP < <("$PYTHON" -c 'import json; a = json.load(open("station.json")).get("audio", {}); print(a.get("dir", "audio"), a.get("keep_days", 30))')
CUT=$("$PYTHON" -c "import datetime; print((datetime.date.today() - datetime.timedelta(days=$KEEP)).isoformat())")
REMOTE=$(git remote get-url origin)
NAME=$(git config user.name || echo myradio); EMAIL=$(git config user.email || echo myradio@users.noreply.github.com)

TMP=$(mktemp -d); OLD=$(mktemp -d); trap 'rm -rf "$TMP" "$OLD"' EXIT
git archive HEAD | tar -x -C "$TMP"              # what main has (committed)
mkdir -p "$TMP/$DIR"
n=0
for f in "$DIR"/*; do                            # audio files named <YYYY-MM-DD>...; keep the recent ones
  [ -e "$f" ] || continue
  d=$(basename "$f"); d=${d:0:10}
  if [[ ! "$d" < "$CUT" ]]; then cp "$f" "$TMP/$DIR/"; n=$((n + 1)); fi
done
# 前回公開した音声（gh-pages）のうち、ここにないものも直近の分は残す。
# GitHub Actions のように、その日の音声しか手元にない所から公開しても、過去の回の音声が消えないように
k=0
if git fetch -q "$REMOTE" gh-pages 2>/dev/null; then
  { git archive FETCH_HEAD -- "$DIR" 2>/dev/null | tar -x -C "$OLD"; } || true
  for f in "$OLD/$DIR"/*; do
    [ -e "$f" ] || continue
    b=$(basename "$f"); d=${b:0:10}
    if [[ ! -e "$TMP/$DIR/$b" && ! "$d" < "$CUT" ]]; then cp "$f" "$TMP/$DIR/"; n=$((n + 1)); k=$((k + 1)); fi
  done
fi
# share cards (tools/share.py) when Pillow is there: SHARE_PYTHON picks the python, SHARE_FONT the font
PY=${SHARE_PYTHON:-$PYTHON}
if "$PY" -c "import PIL" 2>/dev/null; then "$PY" tools/share.py "$TMP" --all --front; else echo "share cards: skipped (no Pillow)"; fi
touch "$TMP/.nojekyll"                           # serve files as they are
cd "$TMP"
git init -q -b gh-pages
git add -A -f                                     # the audio too (the copied .gitignore keeps it off main only)
git -c user.name="$NAME" -c user.email="$EMAIL" commit -q -m "publish $(date +%F)"
git push -q -f "$REMOTE" gh-pages
echo "published gh-pages: $(git ls-files | wc -l | tr -d ' ') files, $n audio (since $CUT; $k kept from the last publish)"
