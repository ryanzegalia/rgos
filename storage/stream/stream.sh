#!/bin/sh
# RGDS dual-screen stream -> mediamtx (WebRTC). SW x264, downscaled, low-latency.
# top=CRTC70  bottom=CRTC69(+audio)
export XDG_RUNTIME_DIR=/var/run/0-runtime-dir
FF=/storage/stream/bin/ffmpeg
MON=alsa_output._sys_devices_platform_sound_sound_card0.pro-output-0.monitor
FPS=${FPS:-20}; VBR=${VBR:-1200k}; W=${W:-480}; H=${H:-360}
X="-preset ultrafast -tune zerolatency -bf 0 -g $FPS -x264-params nal-hrd=cbr:keyint=$FPS:min-keyint=$FPS:scenecut=0"
LL="-fflags +nobuffer -flags +low_delay -max_delay 0 -muxdelay 0 -muxpreload 0"
VF="hwdownload,format=rgb0,scale=$W:$H,format=nv12"
mkdir -p /storage/stream/run
# deprioritize the headless-ES busy-loop while streaming (reversible; restored on stop)
ESPID=$(pgrep -f 'emulationstation --headless' | head -1)
[ -n "$ESPID" ] && renice 15 -p $ESPID >/dev/null 2>&1 && echo $ESPID > /storage/stream/run/es.renice
setsid $FF -loglevel warning -nostdin -device /dev/dri/card0 -f kmsgrab -framerate $FPS -crtc_id 70 -i -   -vf "$VF" -c:v libx264 $X -b:v $VBR $LL -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/top < /dev/null > /storage/stream/run/top.log 2>&1 &
echo $! > /storage/stream/run/top.pid
FIFO=/storage/stream/run/aud.raw; rm -f $FIFO; mkfifo $FIFO
setsid parecord --raw --format=s16le --rate=48000 --channels=2 -d $MON $FIFO < /dev/null > /storage/stream/run/audrec.log 2>&1 &
echo $! > /storage/stream/run/audrec.pid
setsid $FF -loglevel warning -nostdin -thread_queue_size 1024 -device /dev/dri/card0 -f kmsgrab -framerate $FPS -crtc_id 69 -i -   -thread_queue_size 1024 -f s16le -ar 48000 -ac 2 -i $FIFO   -map 0:v -vf "$VF" -c:v libx264 $X -b:v $VBR -map 1:a -c:a libopus -b:a 64k -ar 48000 $LL   -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/bottom < /dev/null > /storage/stream/run/bottom.log 2>&1 &
echo $! > /storage/stream/run/bottom.pid
echo 'stream started'
