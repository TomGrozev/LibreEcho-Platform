#ifndef LIBREECHO_LIDAR_DSP_H
#define LIBREECHO_LIDAR_DSP_H

/*
 * Lidar (Echo Plus 2nd gen) speaker processing on the mixed mono programme
 * bus: a volume-indexed equaliser followed by a four-band compressor/limiter.
 * The two-way crossover is not here; it runs in the DAC biquads (kernel).
 *
 * The stock chain orders a FIR equaliser (one curve per volume step),
 * parametric EQ, MBCL and OutputTrim (0 dB).  As for Radar (speaker_dsp.h),
 * nothing vendor-authored ships here:
 *
 *   - the equaliser is our own fixed set of RBJ sections whose gains are
 *     chosen per volume step.  The parameters were fitted offline to
 *     measurements of the complete stock chain (FIR, parametric EQ and the
 *     compressor's small-signal gain) on noise at -40 dBFS, so the
 *     equaliser plus lidar_mbcl below reproduces the stock small-signal
 *     response, level included;
 *   - the compressor/limiter is speaker_mbcl.h's independently designed
 *     filter bank and detector, driven by the stock configuration's
 *     parameters for Lidar (crossovers, input gains, ratios, thresholds,
 *     release times).  Its dynamics approximate stock; they are not claimed
 *     to be sample-exact.
 *
 * All coefficients are computed at init on the device.
 */

#include <math.h>
#include <string.h>
#include "speaker_dsp.h"
#include "speaker_mbcl.h"

#define LIDAR_DSP_EQ_SECTIONS 6
#define LIDAR_DSP_STEP_COUNT 3
#define LIDAR_DSP_VOLUME_RAMP_FRAMES 4800

/*
 * Fixed topology: Fc and Q are shared by every step, gains vary per step.
 * The three anchor fits had 0.12-0.13 dB RMS error on the 40 Hz-16 kHz
 * training grid, not across all volume settings. The notch is at 2.5 kHz;
 * the quietest curve adds about 10 dB at 40 Hz over the loudest.
 */
static const struct speaker_dsp_section lidar_eq_topology[LIDAR_DSP_EQ_SECTIONS] = {
	{ SPEAKER_SHAPE_LOWSHELF,    132.0f, 0.90f, 0.0f },
	{ SPEAKER_SHAPE_LOWSHELF,     82.0f, 0.69f, 0.0f },
	{ SPEAKER_SHAPE_PEAK,       2076.0f, 0.60f, 0.0f },
	{ SPEAKER_SHAPE_PEAK,       1670.0f, 0.30f, 0.0f },
	{ SPEAKER_SHAPE_PEAK,       2500.0f, 2.93f, 0.0f },
	{ SPEAKER_SHAPE_HIGHSHELF,  6631.0f, 0.60f, 0.0f }
};

/* Stock drops ~5 dB at 40 Hz at 51 and 91. Fade towards the next
 * curve over the preceding 14 points so a half-dB master increment
 * outweighs the bass cut. Give each plateau a single canonical value. */
#define LIDAR_BLEND_WIDTH 14
static inline int lidar_eq_volume(int v)
{
	if (v < 0)
		return -1;
	if (v <= 51 - LIDAR_BLEND_WIDTH)
		return 51 - LIDAR_BLEND_WIDTH;
	if (v >= 51 && v <= 91 - LIDAR_BLEND_WIDTH)
		return 51;
	return v >= 91 ? 91 : v;
}

static const float lidar_eq_gain_db[LIDAR_DSP_STEP_COUNT][LIDAR_DSP_EQ_SECTIONS] = {
	{ +11.4f, +10.6f, -3.5f, +1.6f, -10.1f, +0.8f }, /* volume  50 */
	{ +7.5f, +10.2f, -3.8f, +2.3f, -10.0f, +0.3f }, /* volume  90 */
	{ +5.2f, +7.5f, -1.6f, +2.0f, -9.8f, -0.1f }  /* volume 100 */
};

/* Broadband gain of each step, dB, applied with the sections. */
static const float lidar_eq_level_db[LIDAR_DSP_STEP_COUNT] = { -1.5f, -2.0f, -2.1f };

struct lidar_dsp {
	struct speaker_dsp_biquad eq[LIDAR_DSP_EQ_SECTIONS];
	struct speaker_dsp_biquad next[LIDAR_DSP_EQ_SECTIONS];
	float level, next_level;
	int active, next_active;
	int volume_percent;
	int queued_volume_percent;
	int volume_ramp_remaining;
	struct speaker_mbcl mbcl;
};

static inline void lidar_dsp_design(struct speaker_dsp_biquad *eq, float *level,
				    int *active, int volume_percent)
{
	int i, step, end;
	float mix;

	for (i = 0; i < LIDAR_DSP_EQ_SECTIONS; ++i) {
		memset(&eq[i], 0, sizeof(eq[i]));
		eq[i].b0 = 1.0f;
	}
	*level = 1.0f;
	*active = 0;
	/* Unknown volume bypasses the equaliser, never the protection. */
	if (volume_percent < 0)
		return;
	step = volume_percent <= 51 ? 0 : 1;
	end = step == 0 ? 51 : 91;
	mix = 1.0f - (float)(end - volume_percent) / LIDAR_BLEND_WIDTH;
	for (i = 0; i < LIDAR_DSP_EQ_SECTIONS; ++i) {
		struct speaker_dsp_section s = lidar_eq_topology[i];

		s.gain_db = (1.0f - mix) * lidar_eq_gain_db[step][i] +
			    mix * lidar_eq_gain_db[step + 1][i];
		speaker_biquad_design(&eq[i], &s);
	}
	*level = powf(10.0f, ((1.0f - mix) * lidar_eq_level_db[step] +
			       mix * lidar_eq_level_db[step + 1]) / 20.0f);
	*active = 1;
}

/* Lidar MBCL: speaker_mbcl.h's filter bank at the Lidar crossovers. */
static inline void lidar_mbcl_init(struct speaker_mbcl *m)
{
	static const double fc[3] = { 100.0, 220.0, 5000.0 };
	static const float release[4] = { 20.0f, 150.0f, 20.0f, 20.0f };
	int i;

	memset(m, 0, sizeof(*m));
	for (i = 0; i < 3; ++i)
		speaker_mbcl_design_pair(&m->split[i], fc[i]);
	speaker_mbcl_design_pair(&m->phase_low1, fc[1]);
	speaker_mbcl_design_pair(&m->phase_low2, fc[2]);
	speaker_mbcl_design_pair(&m->phase_mid2, fc[2]);
	for (i = 0; i < SPEAKER_MBCL_BANDS; ++i) {
		m->band[i].lim_gain = 1.0f;
		m->band[i].lim_release = speaker_mbcl_release(release[i]);
		m->band[i].detector_release = m->band[i].lim_release;
	}
	m->full_gain = 1.0f;
	m->full_release = speaker_mbcl_release(20.0f);
}

static inline float lidar_mbcl_process(struct speaker_mbcl *m, float sample)
{
	/* Stock Lidar MBCL settings, transcribed as parameters. */
	static const float comp_in[4] = {
		1.778279410f, /* +5 dB */
		1.258925412f, /* +2 dB */
		1.258925412f,
		1.258925412f
	};
	static const float ratio[4] = { 15.0f, 3.0f, 3.0f, 3.0f };
	static const float comp_threshold[4] = {
		SPEAKER_MBCL_PCM * 0.251188643f, /* -12 dB */
		SPEAKER_MBCL_PCM * 0.707945784f, /* -3 dB */
		SPEAKER_MBCL_PCM * 0.707945784f, /* -3 dB */
		SPEAKER_MBCL_PCM * 0.501187234f  /* -6 dB */
	};
	/* Every band limiter and the full-band limiter sit at 0 dBFS. */
	const float ceiling = SPEAKER_MBCL_PCM;
	float bands[4], sum = 0.0f;
	int i;

	if (!isfinite(sample))
		return 0.0f;
	if (sample > SPEAKER_MBCL_PCM * 32.0f)
		sample = SPEAKER_MBCL_PCM * 32.0f;
	else if (sample < -SPEAKER_MBCL_PCM * 32.0f)
		sample = -SPEAKER_MBCL_PCM * 32.0f;

	speaker_mbcl_split(m, sample * 1.995262315f, bands); /* +6 dB input */
	for (i = 0; i < SPEAKER_MBCL_BANDS; ++i) {
		struct speaker_mbcl_band *b = &m->band[i];
		float x = bands[i] * comp_in[i];
		float level = fabsf(x);
		float gain = 1.0f;

		if (level > b->detector)
			b->detector = level;
		else
			b->detector *= b->detector_release;
		if (b->detector > comp_threshold[i]) {
			gain = powf(comp_threshold[i] / b->detector,
				    1.0f - 1.0f / ratio[i]);
			if (gain < 0.01f)
				gain = 0.01f; /* -40 dB max reduction */
		}
		sum += speaker_mbcl_limit(x * gain, ceiling, &b->lim_gain,
					  b->lim_release);
	}
	return speaker_mbcl_limit(sum, ceiling, &m->full_gain, m->full_release);
}

static inline void lidar_dsp_init(struct lidar_dsp *dsp, int volume_percent)
{
	volume_percent = lidar_eq_volume(volume_percent);
	memset(dsp, 0, sizeof(*dsp));
	lidar_dsp_design(dsp->eq, &dsp->level, &dsp->active, volume_percent);
	dsp->volume_percent = volume_percent;
	dsp->queued_volume_percent = -2; /* -1 is a valid unknown level */
	lidar_mbcl_init(&dsp->mbcl);
}

/* Blend the old and new equaliser over LIDAR_DSP_VOLUME_RAMP_FRAMES, keeping
 * both filter histories and the shared dynamics (as speaker_dsp_set_volume). */
static inline void lidar_dsp_set_volume(struct lidar_dsp *dsp, int volume_percent)
{
	volume_percent = lidar_eq_volume(volume_percent);
	if (dsp->volume_ramp_remaining > 0) {
		dsp->queued_volume_percent =
			volume_percent == dsp->volume_percent ? -2 : volume_percent;
		return;
	}
	if (dsp->volume_percent == volume_percent)
		return;
	lidar_dsp_design(dsp->next, &dsp->next_level, &dsp->next_active,
			 volume_percent);
	dsp->volume_percent = volume_percent;
	dsp->queued_volume_percent = -2;
	dsp->volume_ramp_remaining = LIDAR_DSP_VOLUME_RAMP_FRAMES;
}

static inline float lidar_dsp_equalize(struct speaker_dsp_biquad *eq, float level,
				       int active, float x)
{
	int i;

	if (!active)
		return x;
	for (i = 0; i < LIDAR_DSP_EQ_SECTIONS; ++i)
		x = speaker_dsp_step(&eq[i], x);
	return x * level;
}

/* Wide PCM units in and out (32768 = 0 dBFS); the caller clamps to S16. */
static inline float lidar_dsp_process_f(struct lidar_dsp *dsp, float sample)
{
	float x;

	/* Do not let an invalid sample enter either recursive filter bank. */
	if (!isfinite(sample))
		return 0.0f;
	x = lidar_dsp_equalize(dsp->eq, dsp->level, dsp->active, sample);

	if (dsp->volume_ramp_remaining > 0) {
		float next = lidar_dsp_equalize(dsp->next, dsp->next_level,
						dsp->next_active, sample);
		float fraction = 1.0f - (float)dsp->volume_ramp_remaining /
			(float)LIDAR_DSP_VOLUME_RAMP_FRAMES;

		x += (next - x) * fraction;
		if (--dsp->volume_ramp_remaining == 0) {
			int queued = dsp->queued_volume_percent;

			memcpy(dsp->eq, dsp->next, sizeof(dsp->eq));
			dsp->level = dsp->next_level;
			dsp->active = dsp->next_active;
			dsp->queued_volume_percent = -2;
			if (queued != -2 && queued != dsp->volume_percent)
				lidar_dsp_set_volume(dsp, queued);
		}
	}
	return lidar_mbcl_process(&dsp->mbcl, x);
}

#endif /* LIBREECHO_LIDAR_DSP_H */
