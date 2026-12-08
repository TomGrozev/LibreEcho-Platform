#!/usr/bin/env bash
set -euo pipefail

NQPTP_ARCHIVE=${1:?NQPTP source archive}
SHAIRPORT_ARCHIVE=${2:?Shairport Sync source archive}
FFMPEG_ARCHIVE=${3:?FFmpeg source archive}
TINYALSA_ARCHIVE=${4:?TinyALSA source archive}
SYSROOT=${5:?pinned ARMHF dependency sysroot}
OUTPUT=${6:?output directory}
ALSA_DATA=${LIBREECHO_AIRPLAY_ALSA_DATA:-/usr/share/alsa}
ALSA_DATA_COPYRIGHT=${LIBREECHO_AIRPLAY_ALSA_DATA_COPYRIGHT:-/usr/share/doc/libasound2-data/copyright}
ALSA_UCM_COPYRIGHT=${LIBREECHO_AIRPLAY_ALSA_UCM_COPYRIGHT:-/usr/share/doc/alsa-ucm-conf/copyright}
CROSS_PREFIX=${CROSS_PREFIX:-/usr/bin/arm-linux-gnueabihf-}
CXX=${CXX:-${CROSS_PREFIX}g++}
JOBS=${JOBS:-$(nproc)}
KERNEL_HEADERS=${LIBREECHO_AIRPLAY_KERNEL_HEADERS:-}
SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd -P)
AIRPLAY_AUDIO_SOURCE=${LIBREECHO_AIRPLAY_AUDIO_SOURCE:-$SCRIPT_DIR/airplay_audio.c}
AUDIO_ENGINE_SOURCE=${LIBREECHO_AUDIO_ENGINE_SOURCE:-$SCRIPT_DIR/audio_engine.c}
# Extra compile flags for the production engine only, so a build can select a
# compile-time target variant.  An unset value leaves the default engine.
AUDIO_ENGINE_CFLAGS=${LIBREECHO_AUDIO_ENGINE_CFLAGS:-}
AUDIO_SINK_SOURCE=${LIBREECHO_AUDIO_SINK_SOURCE:-$SCRIPT_DIR/audio_sink.c}
AUDIO_TIMING_SOURCE=${LIBREECHO_AUDIO_TIMING_SOURCE:-$SCRIPT_DIR/audio_timing.c}
AUDIO_VISUALIZER_SOURCE=${LIBREECHO_AUDIO_VISUALIZER_SOURCE:-$SCRIPT_DIR/audio_visualizer.c}
PLAYBACK_STATUS_SOURCE=${LIBREECHO_PLAYBACK_STATUS_SOURCE:-$SCRIPT_DIR/playback_status.c}
AEC_REFERENCE_SOURCE=${LIBREECHO_AEC_REFERENCE_SOURCE:-$SCRIPT_DIR/aec_reference.c}
RELINK_OUTPUT=${LIBREECHO_AIRPLAY_RELINK_OUTPUT:-}
python3 "$SCRIPT_DIR/test_audio_engine_contract.py"
python3 "$SCRIPT_DIR/test_audio_period_buffer.py"
python3 "$SCRIPT_DIR/test_audio_sink.py"
python3 "$SCRIPT_DIR/test_audio_timing.py"
python3 "$SCRIPT_DIR/test_airplay_engine_build_contract_sendspin.py"
python3 "$SCRIPT_DIR/test_audio_engine_sendspin.py"
python3 "$SCRIPT_DIR/test_airplay_volume_contract.py"
python3 "$SCRIPT_DIR/test_airplay_session_dsp.py"
python3 "$SCRIPT_DIR/test_airplay_generation_fence.py"
python3 "$SCRIPT_DIR/test_airplay_hook_identity.py"
python3 "$SCRIPT_DIR/test_airplay_hook_lock_priority.py"
python3 "$SCRIPT_DIR/test_shairport_hook_patch.py"
python3 "$SCRIPT_DIR/test_shairport_pipe_delay_patch.py"
python3 "$SCRIPT_DIR/test_airplay_bridge_no_drop.py"
python3 "$SCRIPT_DIR/test_airplay_delay_channel.py"
python3 "$SCRIPT_DIR/test_airplay_session_end_drop.py"
"$SCRIPT_DIR/test_speaker_dsp.sh"
"$SCRIPT_DIR/test_speaker_mbcl.sh"
"$SCRIPT_DIR/test_biscuit_speaker_dsp.sh"
python3 "$SCRIPT_DIR/test_radar_speaker_equivalence.py"
python3 "$SCRIPT_DIR/test_wide_output.py"
"$SCRIPT_DIR/test_music_avl.sh"
python3 "$SCRIPT_DIR/test_music_avl_engine.py"
python3 "$SCRIPT_DIR/test_reply_volume_engine.py"
python3 "$SCRIPT_DIR/test_duck_level_engine.py"
python3 "$SCRIPT_DIR/test_owner_settings_engine.py"
python3 "$SCRIPT_DIR/test_owner_eq_flat_equivalence.py"

for archive in "$NQPTP_ARCHIVE" "$SHAIRPORT_ARCHIVE" "$FFMPEG_ARCHIVE" "$TINYALSA_ARCHIVE"; do
    [[ -f "$archive" ]] || { echo "ERROR: AirPlay source archive is missing: $archive" >&2; exit 1; }
done
[[ -d "$SYSROOT" && ! -L "$SYSROOT" ]] || { echo "ERROR: ARMHF sysroot is missing or not a real directory: $SYSROOT" >&2; exit 1; }
[[ ! -e "$OUTPUT" ]] || { echo "ERROR: refusing to overwrite AirPlay output: $OUTPUT" >&2; exit 1; }
command -v autoreconf >/dev/null 2>&1 || { echo "ERROR: autoreconf is required" >&2; exit 1; }
command -v make >/dev/null 2>&1 || { echo "ERROR: make is required" >&2; exit 1; }
command -v pkg-config >/dev/null 2>&1 || { echo "ERROR: pkg-config is required" >&2; exit 1; }
command -v plistutil >/dev/null 2>&1 || {
    echo "ERROR: host plistutil is required by the pinned AirPlay 2 build" >&2
    exit 1
}
command -v xxd >/dev/null 2>&1 || { echo "ERROR: xxd is required" >&2; exit 1; }
command -v readelf >/dev/null 2>&1 || { echo "ERROR: readelf is required" >&2; exit 1; }
[[ -x "${CROSS_PREFIX}gcc" ]] || { echo "ERROR: ARMHF C compiler is missing" >&2; exit 1; }
[[ -x "$CXX" ]] || { echo "ERROR: ARMHF C++ compiler is missing: $CXX" >&2; exit 1; }
[[ -x "$SYSROOT/usr/sbin/avahi-daemon" ]] || {
    echo "ERROR: ARMHF Avahi daemon is missing from the dependency sysroot" >&2; exit 1;
}
[[ -x "$SYSROOT/usr/bin/dbus-daemon" ]] || {
    echo "ERROR: ARMHF D-Bus daemon is missing from the dependency sysroot" >&2; exit 1;
}
[[ -f "$SYSROOT/etc/avahi/avahi-daemon.conf" &&
   -f "$SYSROOT/usr/share/dbus-1/system.conf" &&
   -f "$SYSROOT/usr/share/dbus-1/system.d/avahi-dbus.conf" ]] || {
    echo "ERROR: Avahi/D-Bus runtime configuration is missing from the dependency sysroot" >&2
    exit 1
}
[[ -f "$AIRPLAY_AUDIO_SOURCE" ]] || {
    echo "ERROR: AirPlay producer source is missing: $AIRPLAY_AUDIO_SOURCE" >&2
    exit 1
}
[[ -f "$AUDIO_ENGINE_SOURCE" ]] || {
    echo "ERROR: shared audio engine source is missing: $AUDIO_ENGINE_SOURCE" >&2
    exit 1
}
[[ -f "$AUDIO_SINK_SOURCE" ]] || {
    echo "ERROR: Sendspin audio sink source is missing: $AUDIO_SINK_SOURCE" >&2
    exit 1
}
[[ -f "$AUDIO_TIMING_SOURCE" ]] || {
    echo "ERROR: audio timing source is missing: $AUDIO_TIMING_SOURCE" >&2
    exit 1
}
[[ -f "$AUDIO_VISUALIZER_SOURCE" ]] || {
    echo "ERROR: audio visualizer source is missing: $AUDIO_VISUALIZER_SOURCE" >&2
    exit 1
}
[[ -f "$PLAYBACK_STATUS_SOURCE" ]] || {
    echo "ERROR: playback status source is missing: $PLAYBACK_STATUS_SOURCE" >&2
    exit 1
}
[[ -f "$AEC_REFERENCE_SOURCE" ]] || {
    echo "ERROR: AEC reference source is missing: $AEC_REFERENCE_SOURCE" >&2
    exit 1
}

work=$(mktemp -d /tmp/libreecho-airplay-build.XXXXXX)
trap 'rm -rf "$work"' EXIT
# Stage a writable, build-local copy of the pinned dependency sysroot.  The
# FFmpeg static-library install writes DESTDIR into that sysroot, but the
# pinned dependency tree must remain immutable and is read-only for the
# unprivileged self-hosted CI user.  Validate above against the pinned input,
# then build and install exclusively against the copy.  `cp -a` preserves the
# read-only mode of the pinned tree, so explicitly restore owner write
# permission on the copy; without that, FFmpeg's install still fails.  A
# symlinked sysroot argument is rejected above: `cp -a` would preserve the
# link and the recursive chmod below would make the pinned tree writable.
work_sysroot="$work/sysroot"
cp -a -- "$SYSROOT" "$work_sysroot" || {
    echo "ERROR: unable to stage a writable AirPlay sysroot copy from: $SYSROOT" >&2
    exit 1
}
[[ -d "$work_sysroot" && ! -L "$work_sysroot" ]] || {
    echo "ERROR: staged sysroot copy is not a real directory" >&2
    exit 1
}
chmod -R u+w -- "$work_sysroot"
SYSROOT="$work_sysroot"
tar -xf "$NQPTP_ARCHIVE" -C "$work"
tar -xf "$SHAIRPORT_ARCHIVE" -C "$work"
tar -xf "$FFMPEG_ARCHIVE" -C "$work"
tar -xf "$TINYALSA_ARCHIVE" -C "$work"
nqptp_source=$(find "$work" -mindepth 1 -maxdepth 1 -type d -name 'nqptp-*' -print -quit)
shairport_source=$(find "$work" -mindepth 1 -maxdepth 1 -type d -name 'shairport-sync-*' -print -quit)
ffmpeg_source=$(find "$work" -mindepth 1 -maxdepth 1 -type d -name 'ffmpeg-*' -print -quit)
tinyalsa_source=$(find "$work" -mindepth 1 -maxdepth 1 -type d -name 'tinyalsa-*' -print -quit)
[[ -n "$nqptp_source" && -n "$shairport_source" && -n "$ffmpeg_source" && -n "$tinyalsa_source" ]] || {
    echo "ERROR: source archive layout is not recognised" >&2
    exit 1
}
# Refuse an upstream drift before applying the exact Shairport 5.6.2 hook patch.
(
    cd "$shairport_source"
    printf '%s\n' \
        '7011bff6f49ddada8ce9b34ea36216611c3bfe1847222ca5b72e7798c922667f  common.c' \
        '66ef34c7bc1a5c4612786b4c8860da6769ae5e1d146800ccb3a5f5537b1eaa3e  common.h' \
        '18b5ee672237592d80d8b62e5a5d9236ae0d5537a6ecf47097dd6c586c360c33  player.c' \
        'df449b1074ec67da077631a26cb9d8ca5433474a60efe47d1b47bd4bb8a165a9  player.h' \
        '27d5ce1a40923c559b2dcc058b5fc74c24b56d25c1babb0b2644c9c461ad4fa1  audio_pipe.c' |
        sha256sum -c -
    patch --batch --fuzz=0 -p1 -i "$SCRIPT_DIR/shairport-5.6.2-session-hooks.patch"
    # Real delay() for the pipe backend (issue #356). The patched audio_pipe.c
    # includes airplay_delay.h, the one definition shared with the bridge and
    # the engine, so it is installed beside it rather than duplicated.
    patch --batch --fuzz=0 -p1 -i "$SCRIPT_DIR/shairport-5.6.2-pipe-delay.patch"
    install -m 0644 "$SCRIPT_DIR/airplay_delay.h" airplay_delay.h
)
reproducible_path_flags="-ffile-prefix-map=$work=/usr/src/libreecho-airplay -fdebug-prefix-map=$work=/usr/src/libreecho-airplay"

export CC="${CROSS_PREFIX}gcc"
export AR="${CROSS_PREFIX}ar"
export RANLIB="${CROSS_PREFIX}ranlib"
export STRIP="${CROSS_PREFIX}strip"
export PKG_CONFIG_SYSROOT_DIR="$SYSROOT"
export PKG_CONFIG_PATH="$SYSROOT/usr/lib/arm-linux-gnueabihf/pkgconfig:$SYSROOT/usr/share/pkgconfig"
unset PKG_CONFIG_LIBDIR
export CPPFLAGS="${CPPFLAGS:--I$SYSROOT/usr/include -I$SYSROOT/usr/include/arm-linux-gnueabihf}"
export CFLAGS="${CFLAGS:---sysroot=$SYSROOT -O2 $CPPFLAGS} $reproducible_path_flags"
export CXXFLAGS="${CXXFLAGS:---sysroot=$SYSROOT -O2 $CPPFLAGS} $reproducible_path_flags"
export LDFLAGS="${LDFLAGS:---sysroot=$SYSROOT -L$SYSROOT/usr/lib/arm-linux-gnueabihf -Wl,-rpath-link,$SYSROOT/usr/lib/arm-linux-gnueabihf -L$SYSROOT/usr/lib -Wl,-rpath-link,$SYSROOT/usr/lib -Wl,--allow-shlib-undefined}"

build_ffmpeg() {
    pushd "$ffmpeg_source" >/dev/null
    ./configure \
        --prefix=/usr --libdir=/usr/lib/arm-linux-gnueabihf \
        --shlibdir=/usr/lib/arm-linux-gnueabihf --cross-prefix="$CROSS_PREFIX" \
        --arch=arm --target-os=linux --enable-cross-compile --cpu=cortex-a7 \
        --disable-programs --disable-doc --disable-debug --disable-network \
        --disable-autodetect --disable-everything \
        --disable-avdevice --disable-avfilter --disable-postproc --disable-swscale \
        --enable-avcodec --enable-avformat --enable-avutil --enable-swresample \
        --enable-decoder=aac --enable-decoder=alac --enable-parser=aac \
        --enable-demuxer=aac --enable-demuxer=mov --enable-protocol=file \
        --enable-pic --enable-static --disable-shared --sysroot="$SYSROOT" \
        --extra-cflags="-O2 $reproducible_path_flags"
    python3 - "$ffmpeg_source/config.h" "$work" <<'PY'
from pathlib import Path
import sys

config = Path(sys.argv[1])
work = sys.argv[2]
before = config.read_text()
if work not in before:
    raise SystemExit("ERROR: FFmpeg configuration did not record its build root")
after = before.replace(work, "/usr/src/libreecho-airplay")
config.write_text(after)
if work in config.read_text():
    raise SystemExit("ERROR: FFmpeg configuration still contains its build root")
PY
    make -j"$JOBS"
    # Install only the four libraries enabled above.  FFmpeg's aggregate
    # install-libs target expands across disabled/partially generated library
    # targets on the persistent self-hosted runner and can fail in unrelated
    # install-lib*-static rules.
    for library in avcodec avformat avutil swresample; do
        make DESTDIR="$SYSROOT" \
            "install-lib${library}-static" \
            "install-lib${library}-headers" \
            "install-lib${library}-pkgconfig"
    done
    popd >/dev/null
}

make_ffmpeg_pkgconfig() {
    # -L/-l form, not an absolute archive path: ld resolves a bare /usr/lib
    # archive against the host root, never the sysroot, so an absolute member
    # only links when the sysroot is /.
    local pc="$work/ffmpeg-pkgconfig"
    mkdir -p "$pc"
    cat > "$pc/libavutil.pc" <<EOF
Name: libavutil
Description: LibreEcho minimal libavutil
Version: 58
Libs: -L/usr/lib/arm-linux-gnueabihf -l:libavutil.a -lm -lz
Cflags: -I/usr/include
EOF
    cat > "$pc/libavcodec.pc" <<EOF
Name: libavcodec
Description: LibreEcho minimal libavcodec
Version: 60
Libs: -L/usr/lib/arm-linux-gnueabihf -l:libavcodec.a
Cflags: -I/usr/include
EOF
    cat > "$pc/libavformat.pc" <<EOF
Name: libavformat
Description: LibreEcho minimal libavformat
Version: 60
Libs: -L/usr/lib/arm-linux-gnueabihf -l:libavformat.a
Cflags: -I/usr/include
EOF
    cat > "$pc/libswresample.pc" <<EOF
Name: libswresample
Description: LibreEcho minimal libswresample
Version: 4
Libs: -L/usr/lib/arm-linux-gnueabihf -l:libswresample.a
Cflags: -I/usr/include
EOF
    export PKG_CONFIG_PATH="$pc:$SYSROOT/usr/lib/arm-linux-gnueabihf/pkgconfig:$SYSROOT/usr/share/pkgconfig"
}

build_nqptp() {
    pushd "$nqptp_source" >/dev/null
    autoreconf -fi
    LDFLAGS="--sysroot=$SYSROOT -static -L$SYSROOT/usr/lib/arm-linux-gnueabihf" \
        ./configure --host=arm-linux-gnueabihf --disable-systemd-startup
    make -j"$JOBS"
    popd >/dev/null
}

build_tinyalsa() {
    # TinyALSA includes this kernel tree's legacy UAPI headers.  Linux emits
    # an informational user-space-header warning from linux/types.h; the
    # upstream TinyALSA Makefile promotes warnings to errors, so suppress only
    # that known diagnostic rather than weakening the rest of the build.
    local tiny_cflags="--sysroot=$SYSROOT -O2 -Wno-cpp $reproducible_path_flags"
    if [[ -n "$KERNEL_HEADERS" ]]; then
        tiny_cflags+=" -I$KERNEL_HEADERS/include/uapi -I$KERNEL_HEADERS/include"
    fi
    tiny_cflags+=" -I$SYSROOT/usr/include/arm-linux-gnueabihf -I$SYSROOT/usr/include"
    pushd "$tinyalsa_source/src" >/dev/null
    make -j"$JOBS" libtinyalsa.a CROSS_COMPILE="$CROSS_PREFIX" \
        CFLAGS="$tiny_cflags"
    popd >/dev/null
}

build_audio_components() {
    local bridge_cflags="--sysroot=$SYSROOT -O2 -std=c99 -Wall -Wextra -Wpedantic $reproducible_path_flags"
    local objects="$work/libreecho-objects"
    bridge_cflags+=" -I$SCRIPT_DIR -I$tinyalsa_source/include"
    if [[ -n "$KERNEL_HEADERS" ]]; then
        bridge_cflags+=" -I$KERNEL_HEADERS/include/uapi -I$KERNEL_HEADERS/include"
    fi
    bridge_cflags+=" -I$SYSROOT/usr/include/arm-linux-gnueabihf -I$SYSROOT/usr/include"
    # The link needs the sysroot's own library dir named: a cross driver also
    # searches its own lib dir, which holds the toolchain's libc.so script
    # with absolute paths that do not resolve under this sysroot.
    local bridge_ldflags="--sysroot=$SYSROOT -L$SYSROOT/usr/lib/arm-linux-gnueabihf -Wl,-rpath-link,$SYSROOT/usr/lib/arm-linux-gnueabihf"
    mkdir -p "$OUTPUT" "$objects"
    "$CC" $bridge_cflags -c "$AIRPLAY_AUDIO_SOURCE" \
        -o "$objects/airplay_audio.o"
    "$CC" $bridge_cflags "$objects/airplay_audio.o" -lm \
        $bridge_ldflags -o "$OUTPUT/libreecho-airplay-audio"
    "$CC" $bridge_cflags $AUDIO_ENGINE_CFLAGS -c "$AUDIO_ENGINE_SOURCE" \
        -o "$objects/audio_engine.o"
    "$CC" $bridge_cflags -c "$AUDIO_SINK_SOURCE" \
        -o "$objects/audio_sink.o"
    "$CC" $bridge_cflags -c "$AUDIO_TIMING_SOURCE" \
        -o "$objects/audio_timing.o"
    "$CC" $bridge_cflags -c "$AUDIO_VISUALIZER_SOURCE" \
        -o "$objects/audio_visualizer.o"
    "$CC" $bridge_cflags -c "$PLAYBACK_STATUS_SOURCE" \
        -o "$objects/playback_status.o"
    "$CC" $bridge_cflags -c "$AEC_REFERENCE_SOURCE" \
        -o "$objects/aec_reference.o"
    "$CC" $bridge_cflags "$objects/audio_engine.o" \
        "$objects/audio_sink.o" "$objects/audio_timing.o" \
        "$objects/audio_visualizer.o" "$objects/playback_status.o" \
        "$objects/aec_reference.o" "$tinyalsa_source/src/libtinyalsa.a" \
        -ldl -lm $bridge_ldflags -o "$OUTPUT/libreecho-audio-engine"
}

build_shairport() {
    pushd "$shairport_source" >/dev/null
    autoreconf -fi
    ./configure --host=arm-linux-gnueabihf --prefix=/usr/local \
        --sysconfdir=/etc --without-alsa --with-pipe --with-ssl=openssl \
        --with-metadata-pipe --with-avahi --with-airplay-2
    make -j"$JOBS"
    popd >/dev/null
}

copy_runtime_closure() {
    local runtime="$OUTPUT/runtime"
    local libdir="$runtime/usr/lib"
    local syslib="$SYSROOT/usr/lib/arm-linux-gnueabihf"
    local pending="$work/runtime-pending"
    local seen="$work/runtime-seen"
    mkdir -p "$libdir" "$runtime/lib" "$pending" "$seen"

    for executable in "$shairport_source/shairport-sync" "$OUTPUT/libreecho-airplay-audio" \
        "$OUTPUT/libreecho-audio-engine" \
        "$OUTPUT/avahi-daemon" "$OUTPUT/dbus-daemon"; do
        interpreter=$(readelf -l "$executable" |
            awk '/Requesting program interpreter:/{gsub(/[\[\]]/, "", $NF); print $NF}')
        [[ "$interpreter" == /lib/ld-linux-armhf.so.3 ]] || {
            echo "ERROR: unexpected AirPlay interpreter in $executable: $interpreter" >&2; exit 1;
        }
    done
    {
        for executable in "$shairport_source/shairport-sync" "$OUTPUT/libreecho-airplay-audio" \
            "$OUTPUT/libreecho-audio-engine" \
            "$OUTPUT/avahi-daemon" "$OUTPUT/dbus-daemon"; do
            readelf -d "$executable" |
                sed -n 's/.*Shared library: \[\([^]]*\)\].*/\1/p'
        done
    } > "$pending/initial"
    cp -L "$syslib/ld-linux-armhf.so.3" "$runtime/lib/ld-linux-armhf.so.3"

    while read -r soname; do
        [[ -n "$soname" ]] || continue
        [[ "$soname" != "ld-linux-armhf.so.3" ]] || continue
        [[ ! -e "$seen/$soname" ]] || continue
        : > "$seen/$soname"
        local source="$syslib/$soname"
        [[ -f "$source" || -L "$source" ]] || {
            echo "ERROR: runtime library is absent from ARMHF sysroot: $soname" >&2; exit 1;
        }
        cp -L "$source" "$libdir/$soname"
        readelf -d "$source" |
            sed -n 's/.*Shared library: \[\([^]]*\)\].*/\1/p' >> "$pending/next"
    done < "$pending/initial"
    while [[ -s "$pending/next" ]]; do
        mv "$pending/next" "$pending/current"
        : > "$pending/next"
        while read -r soname; do
            [[ -n "$soname" ]] || continue
            [[ "$soname" != "ld-linux-armhf.so.3" ]] || continue
            [[ ! -e "$seen/$soname" ]] || continue
            : > "$seen/$soname"
            local source="$syslib/$soname"
            [[ -f "$source" || -L "$source" ]] || {
                echo "ERROR: transitive runtime library is absent: $soname" >&2; exit 1;
            }
            cp -L "$source" "$libdir/$soname"
            readelf -d "$source" |
                sed -n 's/.*Shared library: \[\([^]]*\)\].*/\1/p' >> "$pending/next"
        done < "$pending/current"
    done
}

copy_release_notices() {
    local runtime="$OUTPUT/runtime"
    local license_root="$runtime/usr/local/share/licenses/libreecho-airplay"
    local debian_root="$license_root/debian"
    local source_root="$license_root/source"
    local copyright package copied=0

    mkdir -p "$debian_root" "$source_root/nqptp" "$source_root/shairport-sync" \
        "$source_root/ffmpeg" "$source_root/tinyalsa" "$source_root/alsa-data"

    # Every shared object copied from the pinned Debian sysroot must retain the
    # binary package's exact Debian copyright record.
    while IFS= read -r -d '' copyright; do
        package=$(basename "$(dirname "$copyright")")
        mkdir -p "$debian_root/$package"
        install -m 0644 "$copyright" "$debian_root/$package/copyright"
        copied=$((copied + 1))
    done < <(find "$SYSROOT/usr/share/doc" -mindepth 2 -maxdepth 2 \
        -type f -name copyright -print0 | sort -z)
    [[ "$copied" -gt 0 ]] || {
        echo "ERROR: dependency sysroot contains no Debian copyright records" >&2
        exit 1
    }

    for input in "$ALSA_DATA_COPYRIGHT" "$ALSA_UCM_COPYRIGHT"; do
        [[ -f "$input" ]] || {
            echo "ERROR: ALSA data copyright record is missing: $input" >&2
            exit 1
        }
        package=$(basename "$(dirname "$input")")
        mkdir -p "$source_root/alsa-data/$package"
        install -m 0644 "$input" "$source_root/alsa-data/$package/copyright"
    done

    for input in "$nqptp_source"/LICENSE*; do
        [[ -f "$input" ]] && install -m 0644 "$input" "$source_root/nqptp/$(basename "$input")"
    done
    for input in "$shairport_source"/LICENSE*; do
        [[ -f "$input" ]] && install -m 0644 "$input" "$source_root/shairport-sync/$(basename "$input")"
    done
    for input in "$ffmpeg_source"/COPYING* "$ffmpeg_source"/LICENSE*; do
        [[ -f "$input" ]] && install -m 0644 "$input" "$source_root/ffmpeg/$(basename "$input")"
    done
    for input in "$tinyalsa_source"/NOTICE* "$tinyalsa_source"/LICENSE*; do
        [[ -f "$input" ]] && install -m 0644 "$input" "$source_root/tinyalsa/$(basename "$input")"
    done

    for required in nqptp shairport-sync ffmpeg tinyalsa; do
        find "$source_root/$required" -type f -maxdepth 1 -print -quit | grep -q . || {
            echo "ERROR: source license files missing for $required" >&2
            exit 1
        }
    done

    {
        printf 'component\tversion-or-source\tsha256\n'
        printf 'nqptp\t%s\t%s\n' "$(basename "$nqptp_source")" "$(sha256sum "$NQPTP_ARCHIVE" | awk '{print $1}')"
        printf 'shairport-sync\t%s\t%s\n' "$(basename "$shairport_source")" "$(sha256sum "$SHAIRPORT_ARCHIVE" | awk '{print $1}')"
        printf 'ffmpeg\t%s\t%s\n' "$(basename "$ffmpeg_source")" "$(sha256sum "$FFMPEG_ARCHIVE" | awk '{print $1}')"
        printf 'tinyalsa\t%s\t%s\n' "$(basename "$tinyalsa_source")" "$(sha256sum "$TINYALSA_ARCHIVE" | awk '{print $1}')"
    } > "$license_root/COMPONENTS.tsv"
}

preserve_relink_objects() {
    [[ -n "$RELINK_OUTPUT" ]] || return 0
    [[ ! -e "$RELINK_OUTPUT" && ! -L "$RELINK_OUTPUT" ]] || {
        echo "ERROR: refusing to overwrite AirPlay relink output: $RELINK_OUTPUT" >&2
        exit 1
    }
    mkdir -p "$RELINK_OUTPUT"
    local root label object relative destination count=0
    while IFS='|' read -r root label; do
        while IFS= read -r -d '' object; do
            relative=${object#"$root"/}
            destination="$RELINK_OUTPUT/$label/$relative"
            mkdir -p "$(dirname -- "$destination")"
            install -m 0644 "$object" "$destination"
            count=$((count + 1))
        done < <(find "$root" -type f -name '*.o' -print0 | sort -z)
    done <<EOF
$nqptp_source|nqptp
$shairport_source|shairport-sync
$ffmpeg_source|ffmpeg
$tinyalsa_source|tinyalsa
$work/libreecho-objects|libreecho
EOF
    [[ "$count" -gt 0 ]] || {
        echo "ERROR: AirPlay build produced no relinkable objects" >&2
        exit 1
    }
    printf 'airplay_relink_object_count=%s\n' "$count"
}

build_ffmpeg
make_ffmpeg_pkgconfig
build_nqptp
build_tinyalsa
build_audio_components
build_shairport
preserve_relink_objects
mkdir -p "$OUTPUT"
install -m 0755 "$nqptp_source/nqptp" "$OUTPUT/nqptp"
install -m 0755 "$shairport_source/shairport-sync" "$OUTPUT/shairport-sync"
install -m 0755 "$SYSROOT/usr/sbin/avahi-daemon" "$OUTPUT/avahi-daemon"
install -m 0755 "$SYSROOT/usr/bin/dbus-daemon" "$OUTPUT/dbus-daemon"
"$STRIP" --strip-unneeded "$OUTPUT/nqptp" "$OUTPUT/shairport-sync" \
    "$OUTPUT/libreecho-airplay-audio" "$OUTPUT/libreecho-audio-engine" \
    "$OUTPUT/avahi-daemon" "$OUTPUT/dbus-daemon"
copy_runtime_closure
find "$OUTPUT/runtime/usr/lib" -type f -name '*.so.*' -exec "$STRIP" --strip-unneeded {} +
mkdir -p "$OUTPUT/runtime/etc/avahi" "$OUTPUT/runtime/etc/dbus-1"
install -m 0644 "$SYSROOT/etc/avahi/avahi-daemon.conf" \
    "$OUTPUT/runtime/etc/avahi/avahi-daemon.conf"
install -m 0644 "$SYSROOT/usr/share/dbus-1/system.conf" \
    "$OUTPUT/runtime/etc/dbus-1/system.conf"
mkdir -p "$OUTPUT/runtime/etc/dbus-1/system.d"
install -m 0644 "$SYSROOT/usr/share/dbus-1/system.d/avahi-dbus.conf" \
    "$OUTPUT/runtime/etc/dbus-1/system.d/avahi-dbus.conf"
# The feature root is an isolated development runtime, not a full distro
# userspace.  Keep D-Bus in the root process namespace and do not require a
# messagebus account or a host init system to be present.
sed -i 's#<user>messagebus</user>#<user>root</user>#' \
    "$OUTPUT/runtime/etc/dbus-1/system.conf"
sed -i \
    -e 's#  <include ignore_missing="yes">/etc/dbus-1/system.conf</include>##' \
    -e 's#  <includedir>system.d</includedir>##' \
    "$OUTPUT/runtime/etc/dbus-1/system.conf"
if [[ -d "$ALSA_DATA" && -f "$ALSA_DATA/alsa.conf" ]]; then
    mkdir -p "$OUTPUT/runtime/usr/share"
    # The feature payload is intentionally symlink-free so it can be hashed
    # and atomically staged on userdata.  ALSA's architecture-independent data
    # contains a few compatibility links; dereference them at package time.
    cp -aL "$ALSA_DATA" "$OUTPUT/runtime/usr/share/alsa"
else
    echo "ERROR: ALSA runtime data is absent: $ALSA_DATA" >&2
    exit 1
fi
copy_release_notices
file "$OUTPUT/nqptp" "$OUTPUT/shairport-sync"
readelf -d "$OUTPUT/shairport-sync" | sed -n 's/.*Shared library: \[\([^]]*\)\].*/needed=\1/p'
