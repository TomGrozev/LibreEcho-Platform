#!/usr/bin/env python3
"""Lidar audio contract: the shared engine compiled as the Lidar variant.

The Mt8163 suite runs the default engine, which rejects the Lidar chain as an
unknown value.  This suite imports that suite's profile harness and the
session harness by path, compiles both with LIBREECHO_TARGET_LIDAR, and proves
the chain, master curve and profile keys that only the Lidar image ships.
"""
import importlib.util
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
AIRPLAY = HERE.parent / "mt8163-arm32" / "airplay"
sys.path.insert(0, str(AIRPLAY))


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract = load("audio_engine_contract", AIRPLAY / "test_audio_engine_contract.py")
session = load("airplay_session_dsp", AIRPLAY / "test_airplay_session_dsp.py")
renderer = load("lidar_platform_targets", HERE / "libreecho_platform_targets.py")

LIDAR_REQUIRED = (
    "schema=1\ntarget_id=lidar\nspeaker_chain=lidar\ncodec_profile=Flat\n"
    "hp_driver_gain=6\npre_gain_db=0.00\nbass_makeup_db=0.00\nlo_driver_gain=6\n"
    "playback_card=0\nplayback_device=0\nplayback_rate=48000\n"
    "playback_channels=2\nplayback_format=s16_le\n")
# Data-only mixer policy rendered beside the playback layout.  The engine
# validates it so a malformed image fails closed, but its hardcoded AIC32x4
# sequence still owns playback until the controls move to the profile.
LIDAR_LAYOUT = (
    "default_volume=35\nchirp_amplitude=16384.00\n"
    "output_route_control=Output Route\noutput_route_value=Speaker\n"
    "output_route_disabled_value=Line Out\n"
    "playback_switch_control=LO DAC Playback Switch\n"
    "output_mixer_left=LOL Output Mixer L_DAC Switch\n"
    "output_mixer_right=LOR Output Mixer R_DAC Switch\n"
    "capture_adcs=ADC1,ADC2,ADC3,ADC4\n"
    "capture_left_switch_template=%s Left Input DIF_2L_3L Capture Switch\n"
    "capture_right_switch_template=%s Right Input DIF_2R_3R Capture Switch\n"
    "capture_mute_switch_template=%s PGA Capture Switch\n"
    "capture_volume_template=%s PGA Capture Volume\n")
LIDAR_PROFILE = LIDAR_REQUIRED + LIDAR_LAYOUT
LIDAR_DEFAULT = ("chain=0 flat=1 gain=6 pre=1.000 bass=0.00 lidar=1 card=0 dev=0"
                 " rate=48000 fmt=0")
LIDAR_REJECTED = ("chain=0 flat=0 gain=6 pre=1.000 bass=0.00 lidar=0 card=0"
                  " dev=23 rate=48000 fmt=0")
LIDAR_SUMMARY = (
    '"chain=%d flat=%d gain=%d pre=%.3f bass=%.2f"'
    ' " lidar=%d card=%d dev=%d rate=%u fmt=%d",'
    " speaker_profile.biscuit_chain, speaker_profile.codec_flat,"
    " speaker_profile.hp_driver_gain, (double)speaker_profile.pre_gain,"
    " (double)speaker_profile.bass_makeup_db, speaker_profile.lidar_chain,"
    " speaker_profile.playback_card, speaker_profile.playback_device,"
    " speaker_profile.playback_rate, speaker_profile.playback_format")
LIDAR_FLAGS = ("-DLIBREECHO_TARGET_LIDAR",)


def check_lidar_chain(text: str) -> None:
    """Lidar renders mono through lidar_dsp.h into the AIC32x4 PCM."""
    for fragment in (
        '#include "lidar_dsp.h"',
        "y = lidar_dsp_process_f(&lidar_storage, wide);",
        "float y = lidar_dsp_process_f(&lidar_storage, (float)mixed);",
        "lidar_dsp_init(&lidar_storage,",
        'set_enum_control(mixer, "Output Route", "Speaker")',
        'set_enum_control(mixer, "Output Route", "Line Out")',
        'set_stereo_control(mixer, "LO DAC Playback Switch", 0)',
        'set_stereo_control(mixer, "LO DAC Playback Switch", 1)',
        'set_single_control(mixer, "DAC Mono Mix Switch", 1)',
        'set_single_control(mixer, "LOL Output Mixer L_DAC Switch", 1)',
        'set_single_control(mixer, "LOR Output Mixer R_DAC Switch", 1)',
        'set_stereo_control(mixer, "LO Driver Gain Volume"',
        "speaker_profile.lidar_chain && speaker_profile.playback_format == 0",
        "card = (unsigned int)speaker_profile.playback_card;",
        "config.rate = speaker_profile.playback_rate;",
        "static int lidar_hold_output_pcm(",
        "if (profile->lidar_chain)\n\t\treturn 5700;",
    ):
        if fragment not in text:
            raise SystemExit(f"missing Lidar audio contract: {fragment}")
    if text.count("lidar_dsp_set_volume(&lidar_storage,") != 2:
        raise SystemExit("both volume paths must update the Lidar equaliser")
    if "#ifdef LIBREECHO_TARGET_LIDAR" not in text:
        raise SystemExit("Lidar audio code must be guarded by LIBREECHO_TARGET_LIDAR")
    print("audio_engine_lidar: Lidar runs lidar_dsp.h and drives AIC32x4 PASS")


def check_lidar_profile(text: str) -> None:
    harness = contract.build_profile_harness(
        text, summary=LIDAR_SUMMARY,
        extra_functions=("static int parse_uint(", "static int profile_text(",
                         "static int profile_template(", "static int profile_adcs("))
    cases = {
        # A profile built before the data-only keys existed keeps working.
        "lidar": ((LIDAR_PROFILE, None, None, None), LIDAR_DEFAULT),
        # The bytes the image build writes must parse in the engine that
        # ships beside them, not just a hand-written copy of them.
        "lidar_rendered_profile": (
            (renderer.audio_profile_bytes("lidar").decode(), None, None, None),
            LIDAR_DEFAULT),
        "lidar_legacy_profile": ((LIDAR_REQUIRED, None, None, None),
                                 LIDAR_DEFAULT),
        "lidar_template_without_slot": (
            (LIDAR_PROFILE.replace("%s Left Input", "Left Input"),
             None, None, None), LIDAR_REJECTED),
        "lidar_template_two_slots": (
            (LIDAR_PROFILE.replace("%s Left Input", "%s %s Left Input"),
             None, None, None), LIDAR_REJECTED),
        "lidar_template_percent_d": (
            (LIDAR_PROFILE.replace("%s Left Input", "%d Left Input"),
             None, None, None), LIDAR_REJECTED),
        "lidar_mute_template_without_slot": (
            (LIDAR_PROFILE.replace("%s PGA Capture Switch",
                                   "PGA Capture Switch"),
             None, None, None), LIDAR_REJECTED),
        "lidar_template_oversize": (
            (LIDAR_PROFILE.replace(
                "%s Left Input DIF_2L_3L Capture Switch", "x" * 100),
             None, None, None), LIDAR_REJECTED),
        "lidar_adcs_duplicate": (
            (LIDAR_PROFILE.replace("ADC1,ADC2,ADC3,ADC4",
                                   "ADC1,ADC1,ADC2,ADC3"),
             None, None, None), LIDAR_REJECTED),
        "lidar_adcs_unknown": (
            (LIDAR_PROFILE.replace("ADC1,ADC2,ADC3,ADC4", "ADC1,MIC2"),
             None, None, None), LIDAR_REJECTED),
        "lidar_adcs_empty": (
            (LIDAR_PROFILE.replace("capture_adcs=ADC1,ADC2,ADC3,ADC4",
                                   "capture_adcs="),
             None, None, None), LIDAR_REJECTED),
        "lidar_volume_out_of_range": (
            (LIDAR_PROFILE.replace("default_volume=35", "default_volume=101"),
             None, None, None), LIDAR_REJECTED),
        "lidar_volume_negative": (
            (LIDAR_PROFILE.replace("default_volume=35", "default_volume=-1"),
             None, None, None), LIDAR_REJECTED),
        "lidar_chirp_nan": (
            (LIDAR_PROFILE.replace("chirp_amplitude=16384.00",
                                   "chirp_amplitude=nan"),
             None, None, None), LIDAR_REJECTED),
        "lidar_chirp_out_of_range": (
            (LIDAR_PROFILE.replace("chirp_amplitude=16384.00",
                                   "chirp_amplitude=40000"),
             None, None, None), LIDAR_REJECTED),
        "lidar_chirp_not_a_number": (
            (LIDAR_PROFILE.replace("chirp_amplitude=16384.00",
                                   "chirp_amplitude=loud"),
             None, None, None), LIDAR_REJECTED),
        "lidar_control_empty": (
            (LIDAR_PROFILE.replace("output_route_control=Output Route",
                                   "output_route_control="),
             None, None, None), LIDAR_REJECTED),
        "lidar_control_oversize": (
            (LIDAR_PROFILE.replace("output_route_control=Output Route",
                                   "output_route_control=" + "n" * 100),
             None, None, None), LIDAR_REJECTED),
    }
    contract.run_profile_cases(
        harness, cases, cflags=LIDAR_FLAGS, default=LIDAR_REJECTED)
    print("audio_engine_lidar: Lidar profile selects the AIC32x4 layout PASS")


def check_lidar_master_curve() -> None:
    marker = "    /* Logical 51: raw 65 (-31 dB), effective percent 51, preset 60. */"
    lidar_assertions = """    /* Lidar: same -60 dB floor, -3 dB ceiling (3 dB under stock maximum).
     * The MT8163 curve above must not move with it. */
    speaker_profile.lidar_chain = 1;
    assert(logical_master_raw(1) == 7);           /* -60 dB */
    assert(logical_master_raw(100) == 121);       /* -3 dB ceiling */
    for (i = 2; i <= 100; ++i)
        assert(logical_master_raw(i) >= logical_master_raw(i - 1));
    /* Measure settled bass with the engine's actual master and EQ mapping. */
    double last_power = 0.0;
    for (i = 1; i <= 100; ++i) {
        struct lidar_dsp chain;
        int effective = speaker_volume_percent_for_mix(i, 32768, 1, 0);
        double power = 0.0;
        float amplitude = 128.0f * logical_master_gain(i) / 32768.0f;
        lidar_dsp_init(&chain, effective);
        for (int n = 0; n < 24000; ++n) {
            float y = lidar_dsp_process_f(&chain,
                amplitude * sinf(6.28318530718f * n / 1200.0f));
            if (n >= 12000)
                power += (double)y * y;
        }
        assert(power > 0.0 && power >= last_power * 0.999);
        last_power = power;
    }
    speaker_profile.lidar_chain = 0;
    assert(logical_master_raw(100) == 103);
"""
    if marker not in session.ENGINE_TEST:
        raise SystemExit("session harness marker missing; update the Lidar suite")
    source = session.ENGINE_TEST.replace(marker, lidar_assertions + marker, 1)
    with tempfile.TemporaryDirectory(prefix="le-lidar-audio-") as tmp:
        root = Path(tmp)
        include = root / "tinyalsa"
        include.mkdir()
        (include / "mixer.h").write_text(session.MIXER_HEADER)
        (include / "pcm.h").write_text(session.PCM_HEADER)
        src = root / "test.c"
        src.write_text(source)
        binary = root / "test"
        fixture_env = {**os.environ, "TMPDIR": str(root)}
        subprocess.run(
            [os.getenv("CC", "cc"), "-std=c99", "-Wall", "-Wextra", "-Werror",
             "-ffunction-sections", "-fdata-sections", *LIDAR_FLAGS,
             "-I", str(root), "-I", str(AIRPLAY),
             str(AIRPLAY / "audio_sink.c"), str(AIRPLAY / "audio_timing.c"),
             str(src), "-Wl,--gc-sections", "-lm", "-o", str(binary)],
            check=True, timeout=60, env=fixture_env)
        subprocess.run([str(binary)], check=True, timeout=30, env=fixture_env)
    print("audio_engine_lidar: master curve tops at -3 dB for Lidar PASS")


LIDAR_DSP = AIRPLAY / "lidar_dsp.h"
LIDAR_DSP_TEST = r"""
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include "lidar_dsp.h"

static double tone_gain_db(int volume, double hz)
{
    static struct lidar_dsp d;
    double in = 0.0, out = 0.0;
    int n;

    lidar_dsp_init(&d, volume);
    for (n = 0; n < 48000; ++n) {
        float x = (float)(32.0 * sin(2.0 * M_PI * hz * n / 48000.0));
        float y = lidar_dsp_process_f(&d, x);

        if (n >= 24000) {
            in += (double)x * x;
            out += (double)y * y;
        }
    }
    return 10.0 * log10(out / in);
}

int main(void)
{
    static struct lidar_dsp d;
    unsigned int seed = 1;
    float peak = 0.0f, prev = 0.0f, jump = 0.0f;
    int n, i;

    /* Small signal: the stock shape, bass lift grows as volume falls, the
     * 2.5 kHz notch at the crossover, and the +6 dB broadband gain. */
    assert(fabs(tone_gain_db(100, 1000.0) - 6.5) < 1.0);
    assert(tone_gain_db(100, 2500.0) < tone_gain_db(100, 1000.0) - 8.0);
    assert(tone_gain_db(35, 40.0) > tone_gain_db(100, 40.0) + 8.0);
    assert(fabs(tone_gain_db(60, 40.0) - 26.1) < 1.0);
    assert(tone_gain_db(50, 40.0) > tone_gain_db(51, 40.0));
    assert(tone_gain_db(100, 40.0) > tone_gain_db(100, 1000.0) + 12.0);
    /* Unknown volume bypasses the equaliser; only the compressor's band
     * input gains (+3 dB more below 100 Hz) shape the response. */
    assert(fabs(tone_gain_db(-1, 40.0) - tone_gain_db(-1, 1000.0)) < 4.0);
    assert(tone_gain_db(-1, 40.0) < tone_gain_db(100, 40.0) - 6.0);

    /* Protection: full-scale noise with the most bass lift never leaves
     * the PCM range by more than the limiter's attack overshoot. */
    lidar_dsp_init(&d, 35);
    for (n = 0; n < 96000; ++n) {
        float x, y;

        seed = seed * 1103515245u + 12345u;
        x = (float)((int)(seed >> 16 & 0xffff) - 32768);
        y = lidar_dsp_process_f(&d, x);
        assert(isfinite(y));
        if (n > 4800 && fabsf(y) > peak)
            peak = fabsf(y);
    }
    assert(peak < 32768.0f * 1.12f);

    /* Non-finite input is dropped, not propagated. */
    assert(lidar_dsp_process_f(&d, NAN) == 0.0f);
    assert(lidar_dsp_process_f(&d, INFINITY) == 0.0f);
    peak = 0.0f;
    for (n = 0; n < 4800; ++n) {
        float y = lidar_dsp_process_f(&d, 128.0f * sinf(0.13f * n));
        assert(isfinite(y));
        if (n > 2400 && fabsf(y) > peak)
            peak = fabsf(y);
    }
    assert(peak > 1.0f);

    lidar_dsp_init(&d, 35);
    lidar_dsp_set_volume(&d, 36);
    assert(!d.volume_ramp_remaining);
    lidar_dsp_set_volume(&d, 100);
    lidar_dsp_set_volume(&d, 35);
    lidar_dsp_set_volume(&d, 100);
    for (n = 0; n < LIDAR_DSP_VOLUME_RAMP_FRAMES; ++n)
        lidar_dsp_process_f(&d, 0.0f);
    assert(!d.volume_ramp_remaining);

    /* A volume step crossfades instead of switching: on a steady low tone
     * no sample-to-sample jump exceeds a sine's own slope by much. */
    lidar_dsp_init(&d, 100);
    for (n = 0, i = 0; n < 48000; ++n) {
        float x = (float)(64.0 * sin(2.0 * M_PI * 60.0 * n / 48000.0));
        float y = lidar_dsp_process_f(&d, x);

        if (n == 24000)
            lidar_dsp_set_volume(&d, 35);
        if (n > 12000 && fabsf(y - prev) > jump)
            jump = fabsf(y - prev);
        prev = y;
        i += d.volume_ramp_remaining > 0;
    }
    assert(i == LIDAR_DSP_VOLUME_RAMP_FRAMES);
    assert(jump < 32.0f);
    printf("ok\n");
    return 0;
}
"""


def check_lidar_dsp() -> None:
    """lidar_dsp.h: parameters only, stock-shaped, protected, click-free."""
    dsp = re.sub(r"/\*.*?\*/", "", LIDAR_DSP.read_text(encoding="utf-8"), flags=re.S)
    if len(re.findall(r"[-+]?\d+\.\d*f?|[-+]?\d+f", dsp)) > 120:
        raise SystemExit("lidar_dsp.h must not embed a vendor coefficient table")
    for vendor in ("EQ_50", "EQ_90", "EQ_100", ".cfg", "ParametricEQ", "libasp"):
        if vendor in dsp:
            raise SystemExit(f"lidar_dsp.h must not reference vendor tuning: {vendor}")
    with tempfile.TemporaryDirectory(prefix="le-lidar-dsp-") as tmp:
        src = Path(tmp) / "t.c"
        src.write_text(LIDAR_DSP_TEST)
        binary = Path(tmp) / "t"
        subprocess.run(
            [os.getenv("CC", "cc"), "-std=c99", "-D_POSIX_C_SOURCE=200809L",
             "-D_DEFAULT_SOURCE", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
             "-I", str(AIRPLAY), str(src), "-lm", "-o", str(binary)],
            check=True, timeout=60)
        subprocess.run([str(binary)], check=True, timeout=60)
    print("audio_engine_lidar: lidar_dsp.h shape, protection and volume ramp PASS")


def main() -> None:
    text = contract.SOURCE.read_text(encoding="utf-8")
    check_lidar_chain(text)
    check_lidar_dsp()
    check_lidar_profile(text)
    check_lidar_master_curve()


if __name__ == "__main__":
    main()
