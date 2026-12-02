#!/usr/bin/env python3
"""Owner media duck level and voice-turn duck hold (LibreEcho-UI #550).

audio_engine.c is compiled in.  The driver writes <root>/duck.volume and
<root>/duck.hold exactly as audiod and esphomed publish them, then drives the
engine's own apply_duck_settings() and mix_sources_frame():

- without duck.volume, media and Sendspin under a priority bus keep the
  compiled MEDIA_DUCK_Q15, bit for bit, and a duck.hold file is ignored;
- with duck.volume N, media, AirPlay and Sendspin under a priority bus take
  N percent (0 mutes, 100 leaves them at unity); the priority bus itself and
  the alarm mute are unchanged;
- malformed or out-of-range duck.volume content means the compiled default;
- a fresh duck.hold ducks media with no priority audio while a level is set;
  a stale hold, one dated in the future, or one that is not a regular file
  does not.
"""
import subprocess, sys, tempfile
from pathlib import Path
AIRPLAY = Path(__file__).resolve().parent
sys.path.insert(0, str(AIRPLAY))
from test_audio_period_buffer import PCM_HEADER  # noqa: E402
from test_radar_speaker_equivalence import MIXER_H, STUBS  # noqa: E402

DRIVER = r'''
#define _GNU_SOURCE
#define main libreecho_audio_engine_main
#include "STUBS.c"
#include "ENGINE"
#undef main
#include <stdlib.h>
#include <stdio.h>
#include <sys/time.h>

static const char *root;
static int fails;
static struct source_bus sources[SOURCE_COUNT];

#define CHECK(cond, what) do { if (!(cond)) { printf("FAIL: %s\n", what); ++fails; } } while (0)

static void path_of(char *path, size_t size, const char *name)
{
    snprintf(path, size, "%s/%s", root, name);
}

static void put(const char *name, const char *text)
{
    char path[512]; FILE *f;
    path_of(path, sizeof(path), name);
    if (!text) { remove(path); rmdir(path); return; }
    f = fopen(path, "w"); fputs(text, f); fclose(f);
}

/* duck.hold with its mtime `age` seconds in the past (negative: future). */
static void hold(long age)
{
    char path[512]; struct timeval tv[2];
    put("duck.hold", "");
    path_of(path, sizeof(path), "duck.hold");
    gettimeofday(&tv[0], NULL);
    tv[0].tv_sec -= age; tv[1] = tv[0];
    utimes(path, tv);
}

/* Constant `value` on `bus` (or no audio with value 0 and ready 0). */
static void load(unsigned int bus, int16_t value, int ready)
{
    size_t pb = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t), i;
    int16_t *s = (int16_t *)sources[bus].samples;
    sources[bus].received = ready ? pb : 0;
    for (i = 0; i < PERIOD_SIZE * INPUT_CHANNELS; ++i) s[i] = value;
}

static void reset(void)
{
    size_t pb = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t), i;
    for (i = 0; i < SOURCE_COUNT; ++i) {
        free(sources[i].samples); memset(&sources[i], 0, sizeof(sources[i]));
        sources[i].fd = -1; sources[i].capacity = pb * 2; sources[i].samples = calloc(1, pb * 2);
        sources[i].gain_q15 = 32768;
    }
    avl_enabled = 0; avl_frame_q15 = 32768; reply_target_q15 = -1;
}

/* Media 10000 alone or under a 2000 system bus; returns the mixed frame. */
static int32_t media_mix(int priority)
{
    reset();
    load(SOURCE_MEDIA, 10000, 1);
    if (priority) load(SOURCE_SYSTEM, 2000, 1);
    apply_duck_settings(root);
    return mix_sources_frame(sources, NULL, 0, 7);
}

static int32_t sendspin_mix(int priority)
{
    static int16_t ss[PERIOD_SIZE * OUTPUT_CHANNELS];
    size_t i;
    reset();
    for (i = 0; i < PERIOD_SIZE * OUTPUT_CHANNELS; ++i) ss[i] = 10000;
    if (priority) load(SOURCE_SYSTEM, 2000, 1);
    apply_duck_settings(root);
    return mix_sources_frame(sources, ss, PERIOD_SIZE, 7);
}

int main(int argc, char **argv)
{
    const int32_t compiled = (int32_t)((10000 * MEDIA_DUCK_Q15) >> 15);
    (void)argc;
    root = argv[1];
    mixlog = fopen("/dev/null", "w");

    /* Engine default: no files, or a hold without a level. */
    put("duck.volume", NULL); put("duck.hold", NULL);
    CHECK(media_mix(0) == 10000, "media alone was changed");
    CHECK(media_mix(1) == compiled + 2000, "default duck is not MEDIA_DUCK_Q15");
    CHECK(sendspin_mix(1) == compiled + 2000, "default Sendspin duck is not MEDIA_DUCK_Q15");
    hold(0);
    CHECK(media_mix(0) == 10000, "a hold without duck.volume ducked media");
    put("duck.hold", NULL);

    /* Owner levels. */
    put("duck.volume", "5\n");
    CHECK(media_mix(1) == (int32_t)((10000LL * 1638) >> 15) + 2000, "duck 5 % not applied to media");
    CHECK(sendspin_mix(1) == (int32_t)((10000LL * 1638) >> 15) + 2000, "duck 5 % not applied to Sendspin");
    CHECK(media_mix(0) == 10000, "duck level applied with no priority audio");
    put("duck.volume", "0\n");
    CHECK(media_mix(1) == 2000, "duck 0 % did not mute media");
    put("duck.volume", "100\n");
    CHECK(media_mix(1) == 12000, "duck 100 % did not leave media at unity");
    put("duck.volume", "25");
    CHECK(media_mix(1) == (int32_t)((10000LL * 8192) >> 15) + 2000, "bare 25 rejected");
    /* AirPlay follows the same level. */
    put("duck.volume", "50\n");
    reset(); load(SOURCE_AIRPLAY, 10000, 1); load(SOURCE_SYSTEM, 2000, 1);
    apply_duck_settings(root);
    CHECK(mix_sources_frame(sources, NULL, 0, 3) == 5000 + 2000, "AirPlay not ducked to 50 %");
    /* The alarm still mutes media whatever the level. */
    reset(); load(SOURCE_MEDIA, 10000, 1); load(SOURCE_ALARM, 2000, 1);
    put("duck.volume", "100\n"); apply_duck_settings(root);
    CHECK(mix_sources_frame(sources, NULL, 0, 3) == 2000, "alarm no longer mutes media");

    /* Malformed content: compiled default. */
    {
        static const char *const bad[] = { "abc\n", "101\n", "-3\n", "50\n\n", " \n", "60x\n", "" };
        size_t k;
        for (k = 0; k < sizeof(bad) / sizeof(bad[0]); ++k) {
            put("duck.volume", bad[k]);
            if (media_mix(1) != compiled + 2000) { printf("FAIL: accepted duck.volume '%s'\n", bad[k]); ++fails; }
        }
    }

    /* Voice-turn hold, only while a level is published. */
    put("duck.volume", "10\n");
    hold(0);
    CHECK(media_mix(0) == (int32_t)((10000LL * 3277) >> 15), "fresh hold did not duck media");
    CHECK(sendspin_mix(0) == (int32_t)((10000LL * 3277) >> 15), "fresh hold did not duck Sendspin");
    hold(2);
    CHECK(media_mix(0) != 10000, "a 2 s old hold was dropped");
    hold(10);
    CHECK(media_mix(0) == 10000, "a stale hold kept media ducked");
    hold(-60);
    CHECK(media_mix(0) == 10000, "a hold dated in the future ducked media");
    put("duck.hold", NULL);
    CHECK(media_mix(0) == 10000, "media stayed ducked after the hold was removed");
    {
        char path[512];
        path_of(path, sizeof(path), "duck.hold");
        mkdir(path, 0755);
        CHECK(media_mix(0) == 10000, "a directory counted as a hold");
        rmdir(path);
    }
    put("duck.volume", NULL);
    return fails != 0;
}
'''

def main() -> None:
    with tempfile.TemporaryDirectory(prefix="duck-level-engine.") as tmp:
        work = Path(tmp)
        (work / "tinyalsa").mkdir()
        (work / "tinyalsa/mixer.h").write_text(MIXER_H)
        (work / "tinyalsa/pcm.h").write_text(PCM_HEADER)
        (work / "STUBS.c").write_text(STUBS)
        (work / "run").mkdir()
        src = work / "duck.c"
        src.write_text(DRIVER.replace("ENGINE", str(AIRPLAY / "audio_engine.c")).replace("STUBS.c", str(work / "STUBS.c")))
        exe = work / "duck"
        subprocess.run(["cc", "-std=c99", "-O2", "-w", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections",
                        "-I", str(work), "-I", str(AIRPLAY), str(src), "-lm", "-o", str(exe)], check=True, timeout=180)
        subprocess.run([str(exe), str(work / "run")], check=True, timeout=120)
    print("duck_level_engine: default, owner levels, AirPlay/Sendspin, alarm, malformed, voice-turn hold PASS")

if __name__ == "__main__":
    main()
