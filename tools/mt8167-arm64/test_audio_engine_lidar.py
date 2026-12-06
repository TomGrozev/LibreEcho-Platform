#!/usr/bin/env python3
"""Lidar audio contract: the shared engine compiled as the Lidar variant.

The Mt8163 suite runs the default engine, which rejects the Lidar chain as an
unknown value.  This suite imports that suite's profile harness and the
session harness by path, compiles both with LIBREECHO_TARGET_LIDAR, and proves
the chain, master curve and profile keys that only the Lidar image ships.
"""
import importlib.util
import os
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
    """Lidar renders mono into the AIC32x4 PCM through the machine driver."""
    for fragment in (
        "if (speaker_profile.lidar_chain)\n\t\t\t\ty = wide;",
        "if (speaker_profile.lidar_chain) {\n\t\t\tif (mixed > 32767)",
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
        "if (profile->lidar_chain)\n\t\treturn -1;",
    ):
        if fragment not in text:
            raise SystemExit(f"missing Lidar audio contract: {fragment}")
    if "#ifdef LIBREECHO_TARGET_LIDAR" not in text:
        raise SystemExit("Lidar audio code must be guarded by LIBREECHO_TARGET_LIDAR")
    print("audio_engine_lidar: Lidar bypasses userspace DSP and drives AIC32x4 PASS")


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
    lidar_assertions = """    /* Lidar has no limiter behind the master: same -60 dB floor, -3 dB
     * ceiling.  The MT8163 curve above must not move with it. */
    speaker_profile.lidar_chain = 1;
    assert(logical_master_raw(1) == 7);           /* -60 dB */
    assert(logical_master_raw(100) == 121);       /* -3 dB ceiling */
    for (i = 2; i <= 100; ++i)
        assert(logical_master_raw(i) >= logical_master_raw(i - 1));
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


def main() -> None:
    text = contract.SOURCE.read_text(encoding="utf-8")
    check_lidar_chain(text)
    check_lidar_profile(text)
    check_lidar_master_curve()


if __name__ == "__main__":
    main()
