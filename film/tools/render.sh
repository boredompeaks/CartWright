#!/usr/bin/env bash
# Render in parallel frame ranges (software WebGL uses about one core per process), then join.
# usage: tools/render.sh <composition> <out.mp4> <frames> [parts]
set -euo pipefail
cd "$(dirname "$0")/.."
comp=$1 out=$2 total=$3 parts=${4:-4}
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
npx remotion bundle --out-dir="$work/site" --log=error >/dev/null
step=$(( (total + parts - 1) / parts )); pids=()
for ((i = 0; i < parts; i++)); do
  a=$((i * step)); b=$((a + step - 1)); [ "$b" -ge "$total" ] && b=$((total - 1))
  npx remotion render "$work/site" "$comp" "$work/p$i.mp4" --frames="$a-$b" --concurrency=1 --muted --log=error \
    ${FILM_BROWSER:+--browser-executable="$FILM_BROWSER"} & pids+=($!)
  echo "file '$work/p$i.mp4'" >> "$work/list.txt"
done
for p in "${pids[@]}"; do wait "$p"; done
mkdir -p "$(dirname "$out")"
if [ "$comp" = CartwrightFilm ] && [ -f public/soundtrack.wav ]; then
  ffmpeg -v error -y -f concat -safe 0 -i "$work/list.txt" -i public/soundtrack.wav -map 0:v -map 1:a -c:v copy -c:a aac -b:a 224k -shortest -movflags +faststart "$out"
else
  ffmpeg -v error -y -f concat -safe 0 -i "$work/list.txt" -c copy -movflags +faststart "$out"
fi
