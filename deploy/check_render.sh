#!/usr/bin/env bash
# Run on the NAS from the Compose directory. Uses only local synthetic fixtures.
set -eu
docker compose exec -T backlot bash -s <<'BENCH'
set -eu
cd remotion-composer
dir=$(mktemp -d "$PWD/projects/smoke-XXXXXXXX")
trap 'rm -rf -- "$dir"' EXIT
ffmpeg -nostdin -benchmark -f lavfi -i testsrc2=s=640x360:r=24 -t 4 -c:v libx264 -pix_fmt yuv420p "$dir/pattern.mp4"
cat > "$dir/fixture.tsx" <<'TS'
import React from 'react';
import {registerRoot, Composition, AbsoluteFill} from 'remotion';
const Card = () => <AbsoluteFill style={{backgroundColor:'#215787',color:'white',fontSize:36}}>测试</AbsoluteFill>;
registerRoot(() => <Composition id="Smoke" component={Card} durationInFrames={12} fps={12} width={320} height={180}/>);
TS
time npx remotion render "$dir/fixture.tsx" Smoke "$dir/out.mp4" > "$dir/remotion.log" 2>&1 || { tail -25 "$dir/remotion.log"; exit 1; }
tail -8 "$dir/remotion.log"
mkdir "$dir/hf"
cd "$dir/hf"
cat > index.html <<'HTML'
<!doctype html>
<html><head><meta charset="utf-8"><style>body{margin:0;background:#215787;color:white;font:36px sans-serif}</style></head>
<body><div id="main" data-composition-id="main" data-start="0" data-width="320" data-height="180" data-duration="1">测试</div>
<script>window.__timelines = {main: {duration:()=>1, pause(){}, seek(){}, time(){return 0}}}</script></body></html>
HTML
time npx --yes hyperframes render --fps 12 --quality draft --output "$PWD/out.mp4" > ../hf.log 2>&1 || { tail -25 ../hf.log; exit 1; }
tail -8 ../hf.log
for video in ../out.mp4 out.mp4; do
    test "$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height,nb_frames -of csv=p=0 "$video" | head -1 | cut -d, -f1-3)" = "320,180,12"
done
BENCH
