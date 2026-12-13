/* LibreEcho shared PCM engine.
 *
 * This is the sole owner of the MT8163 playback PCM and board amplifier.  All
 * producers write S16_LE/48 kHz/stereo to one of four named buses.  The engine
 * mixes those buses into the mono programme feed expected by Puffin's
 * calibrated tweeter/woofer codec profile, duplicates that feed into the
 * two-channel PCM container required by the left/right DAC paths, ducks media
 * under higher-priority audio, applies the stock +3 dB trim with linked
 * limiting, and performs the validated mute/amplifier sequence exactly once.
 */
#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include <tinyalsa/mixer.h>
#include <tinyalsa/pcm.h>

#include "aec_reference.h"
#include "airplay_delay.h"
#include "audio_period_buffer.h"
#include "audio_sink.h"
#include "audio_timing.h"
#include "audio_visualizer.h"
#include "music_session_id.h"
#include "playback_status.h"
#include "puffin_downmix.h"
#include "speaker_dsp.h"
#include "biscuit_speaker_dsp.h"
#include "speaker_tone.h"
#include "speaker_boost.h"
#include "music_avl.h"
#ifdef LIBREECHO_TARGET_LIDAR
#include "lidar_dsp.h"
#endif

#define DEFAULT_ROOT "/run/libreecho-audio"
#define AIRPLAY_ACTIVE_FILE "airplay.active"
/* The bridge's --start hook writes one 32-hex session token into the marker. */
#define AIRPLAY_TOKEN_LENGTH 32
#define AIRPLAY_VOLUME_FILE "airplay.volume"
#define AIRPLAY_MASTER_FILE "airplay.master"
#define AIRPLAY_RESET_FILE "airplay.reset"
#define AIRPLAY_RESET_ACK_FILE "airplay.reset-ack"
#define AIRPLAY_ENGINE_DELAY_FILE "airplay.engine-delay"
#define MASTER_VOLUME_FILE "master.volume"
#define TONE_SETTINGS_FILE "tone.conf"
#define BOOST_SETTINGS_FILE "boost.conf"
#define IMAGE_TARGET_FILE "/etc/libreecho/target"
/* airplayd chroots the engine into the feature root, which does not carry
 * the image identity; the host /proc is mounted there, so PID 1's root is. */
#define IMAGE_TARGET_FILE_HOST "/proc/1/root/etc/libreecho/target"
/* Per-target speaker policy rendered by the image build from the Platform
 * target table (libreecho_platform_targets.py); same chroot rule applies. */
#define AUDIO_PROFILE_FILE "/etc/libreecho/audio-profile"
#define AUDIO_PROFILE_FILE_HOST "/proc/1/root/etc/libreecho/audio-profile"
#define LED_SOCKET "/run/libreecho/led.sock"
#define DEFAULT_CARD 0U
#define DEFAULT_DEVICE 23U
#define DEFAULT_RATE 48000U
#define INPUT_CHANNELS 2U
#define OUTPUT_CHANNELS 2U
#define PERIOD_SIZE 2048U
#define PERIOD_COUNT 2U
/* 24-bit output: S32_LE (24 bits MSB-aligned) at 8 bytes per frame.  The
 * MT8163 DL1 SRAM holds 3072 such frames, so ALSA gets 3 x 1024-frame periods
 * (64 ms) while the engine still renders and writes 2048-frame periods. */
#define WIDE_PERIOD_SIZE 1024U
#define WIDE_PERIOD_COUNT 3U
#define AMP_SETTLE_US 30000U
#ifdef LIBREECHO_TARGET_LIDAR
/* How long a drained Lidar session keeps its settled output: covers the gap to
 * the next reply (esphomed's wake-time silence starts the session) without
 * holding amplifier power and PCM 0,0 through a quiet room. */
#define LIDAR_OUTPUT_HOLD_US 30000000LL
#endif
/* Poll slice of the bounded end-of-session drain; see drain_output_pcm(). */
#define OUTPUT_DRAIN_SLICE_US 5000U
/*
 * Silent lead-in queued ahead of the first period when an output starts for
 * local audio (a cue from idle).  The DMA starts with the first write, but the
 * DAC mute is released only after the codec verify and the unmute ioctl, and
 * the loop then spends about 35 ms (visualizer, FIFO tick) before it can queue
 * a cue's sub-period remainder.  A cue of one period plus a short tail lost
 * its last ~15 ms because that remainder reached a ring that had already run
 * dry (pcm_writei failed, the DAC was muted), and the cut-off left a stale
 * burst of the cue's end that replayed at the next start.  The lead gives the
 * ring 21 ms of runway and has the DAC unmuted before the cue's first sample.
 */
#define OUTPUT_CUE_LEAD_FRAMES 1024U
#define SOURCE_COUNT 5U
#define SOURCE_IDLE_PERIODS 8U
#define AIRPLAY_ACK_GRACE_READS 24U
#define MEDIA_DUCK_Q15 8231
/*
 * One visualizer frame per 2048-frame period (~23.4 frames/s, ~42.7 ms).  The
 * LED daemon re-renders every 33 ms from the latest frame, so a slower cadence
 * left beat phase and onsets visibly stepped.  The send is a zero-wait,
 * best-effort AF_UNIX request (send_led_request); events stay latched for
 * MF_EVENT_HOLD periods in music_features.h, so a send that ledd drops does not
 * lose a one-period event.
 */
#define VISUALIZER_FRAME_PERIODS 1U
#define VISUALIZER_SILENT_PERIODS 24U
#define VISUALIZER_BRIGHTNESS 70U

/*
 * Sendspin (LE_AUDIO_SINK/1) integration state.  The engine remains the sole
 * PCM owner: this only adds a framed, generation-scoped source alongside the
 * legacy FIFO buses, plus the bounded hardware-timing ledger.  The block is
 * file-scope so the render/timing step is reachable by the host fixture, but
 * the engine is single-threaded and single-instance.
 */
#define SENDPIN_SOCKET_NAME "sendspin.sock"
#define SENDPIN_WRITE_ZERO_RETRIES 3U
#define SENDPIN_PRIME_LIMIT 32U
/*
 * Keep the output running (silence) this long after a Sendspin generation was
 * last live.  A seek or pause ends one generation and opens the next; without
 * the hold the PCM closes after SOURCE_IDLE_PERIODS and the next generation
 * pays the full output start (~1.4 s on the Dot).  sendspind assumes the same
 * hold (kEngineOutputHoldMs) when it asks the server for a short lead.
 */
#define SENDPIN_OUTPUT_HOLD_US 5000000LL
static long long g_sendspin_hold_us = SENDPIN_OUTPUT_HOLD_US;

struct sendspin_state {
    struct le_audio_sink *sink;
    struct le_audio_timing *timing;
    uint32_t epoch;
    uint32_t generation;
    int have_generation;
    int source_started;            /* a source frame of this generation rendered */
    unsigned int starve_periods;   /* bounded priming/underrun silence */
    int64_t played_high_water;     /* last source-relative playhead fed */
    size_t stage_frames;           /* frames peeked for the current period */
    uint64_t first_frame;          /* cumulative first source frame peeked */
    int16_t stage[PERIOD_SIZE * OUTPUT_CHANNELS];
    long long hold_until_us;       /* output kept warm until (CLOCK_MONOTONIC) */
};

static struct sendspin_state g_sendspin;

static long long sendspin_now_us(void)
{
    struct timespec now;

    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0)
        return 0;
    return (long long)now.tv_sec * 1000000LL + now.tv_nsec / 1000;
}

/* One bounded, non-blocking socket service per poll cycle. */
static void sendspin_service(struct sendspin_state *sp)
{
    if (sp->sink)
        (void)le_audio_sink_service(sp->sink);
}

/*
 * Bound for sendspin_service_until_writable(): each slice either services a
 * readable peer datagram or waits out the remaining PCM fill time, so this
 * caps a flooding peer at a fixed amount of work per period.
 */
#define SENDSPIN_WAIT_SLICES 64

/*
 * Keep servicing the Sendspin sink until the PCM has room for one period.
 *
 * The companion is stop-and-wait: it sends one DATA and waits for its CREDIT
 * before the next.  Serviced once per period, the sink therefore admits at
 * most one SDK write (256-960 frames in practice, never more than one
 * period) per 2048-frame period -- below real time, so the SDK starves
 * and drops late chunks.  Servicing while the hardware drains turns each
 * DATA round trip into socket latency instead of a period.  pcm_writei()
 * then finds room and does not block; the PCM still paces the loop.
 * Called between staging and the write: a DATA serviced here only queues
 * for the next period, and a generation change here is fenced by the
 * sink's stale-generation commit rejection.
 *
 * Only with a timing model: that is what established that the PCM's
 * hardware pointer is trustworthy.  Without one -- or with no peer, or a
 * failed query -- pacing is left to pcm_writei() exactly as before.  The
 * total wait is bounded by one period of wall time regardless of what the
 * PCM reports, so a ring that never drains cannot stall the loop.
 */
static void sendspin_service_until_writable(struct sendspin_state *sp,
                                            struct pcm *pcm)
{
	struct timespec start, now;
	const long budget_ms = (long)((PERIOD_SIZE * 1000U + DEFAULT_RATE - 1U) /
				      DEFAULT_RATE);
	int slice;

	if (!sp->sink || !sp->timing || !pcm ||
	    clock_gettime(CLOCK_MONOTONIC, &start) != 0)
		return;
	for (slice = 0; slice < SENDSPIN_WAIT_SLICES; ++slice) {
		struct pollfd peer;
		struct timespec stamp;
		unsigned int avail = 0;
		int fd = le_audio_sink_peer_fd(sp->sink);
		long elapsed_ms, wait_ms;

		if (fd < 0 || pcm_get_htimestamp(pcm, &avail, &stamp) != 0 ||
		    avail >= PERIOD_SIZE || clock_gettime(CLOCK_MONOTONIC, &now) != 0)
			return;
		elapsed_ms = (long)(now.tv_sec - start.tv_sec) * 1000L +
			     (now.tv_nsec - start.tv_nsec) / 1000000L;
		if (elapsed_ms >= budget_ms)
			return;
		wait_ms = (long)(((PERIOD_SIZE - avail) * 1000U + DEFAULT_RATE - 1U) /
				 DEFAULT_RATE);
		if (wait_ms > budget_ms - elapsed_ms)
			wait_ms = budget_ms - elapsed_ms;
		peer.fd = fd;
		peer.events = POLLIN;
		peer.revents = 0;
		if (poll(&peer, 1, (int)wait_ms) > 0)
			sendspin_service(sp);
	}
}

#ifdef LE_ENGINE_SENDSPIN_TRACE
/* Development-only per-period Sendspin state log (never in release builds). */
static void sendspin_trace(const struct sendspin_state *sp, const char *where)
{
	struct le_audio_sink_progress sink;
	struct le_audio_timing_progress timing;
	struct timespec now;
	FILE *log;
	int have_sink, have_timing;

	if (!sp->sink)
		return;
	size_t nonzero = 0, i;

	for (i = 0; i < sp->stage_frames * OUTPUT_CHANNELS; ++i)
		nonzero += sp->stage[i] != 0;
	have_sink = le_audio_sink_get_progress(sp->sink, &sink) == LE_AUDIO_SINK_OK;
	have_timing = sp->timing &&
		      le_audio_timing_progress(sp->timing, &timing) == LE_AUDIO_TIMING_OK;
	clock_gettime(CLOCK_MONOTONIC, &now);
	log = fopen(DEFAULT_ROOT "/sendspin-trace.log", "a");
	if (!log)
		return;
	fprintf(log, "%lld.%06ld %s gen=%u have=%d stage=%zu nz=%zu starve=%u "
		"active=%d fin=%d done=%d acc=%llu queued=%u tvalid=%d tstat=%d tsrc=%d tfin=%d played=%lld\n",
		(long long)now.tv_sec, now.tv_nsec / 1000, where, sp->generation,
		sp->have_generation, sp->stage_frames, nonzero, sp->starve_periods,
		have_sink ? sink.active : -1, have_sink ? sink.finished : -1,
		have_sink ? sink.completed : -1,
		have_sink ? (unsigned long long)sink.accepted_frames : 0ULL,
		have_sink ? sink.queued_frames : 0u,
		have_timing ? timing.valid : -1, have_timing ? timing.status : -1, have_timing ? timing.source_valid : -1,
		have_timing ? timing.source_finish_valid : -1,
		(long long)sp->played_high_water);
	fclose(log);
}
#define SENDSPIN_TRACE(where) sendspin_trace(&g_sendspin, where)
#define SENDSPIN_TRACE_SP(sp, where) sendspin_trace(sp, where)
#else
#define SENDSPIN_TRACE(where) ((void)0)
#define SENDSPIN_TRACE_SP(sp, where) ((void)0)
#endif

/*
 * Refresh the live (epoch, generation) identity from the sink.  A fresh
 * generation (or engine epoch) fences the timing model, so no predecessor
 * progress can be re-attributed and timing stays invalid until re-verified.
 */
static void sendspin_sync_identity(struct sendspin_state *sp)
{
    struct le_audio_sink_progress progress;

    if (!sp->sink)
        return;
    if (le_audio_sink_get_progress(sp->sink, &progress) != LE_AUDIO_SINK_OK)
        return;
    if (!progress.active) {
        if (sp->have_generation) {
            sp->have_generation = 0;
            sp->source_started = 0;
            sp->starve_periods = 0;
            sp->stage_frames = 0;
        }
        return;
    }
    if (!sp->have_generation || progress.generation != sp->generation ||
        progress.epoch != sp->epoch) {
        sp->have_generation = 1;
        sp->source_started = 0;
        sp->epoch = progress.epoch;
        sp->generation = progress.generation;
        sp->starve_periods = 0;
        sp->played_high_water = 0;
        sp->stage_frames = 0;
        if (sp->timing)
            le_audio_timing_invalidate(sp->timing, LE_AUDIO_TIMING_ERR_OPEN);
        SENDSPIN_TRACE_SP(sp, "open");
    }
}

/*
 * Is a Sendspin generation driving paced hardware periods right now?  A live
 * session is paced even with no source frames (SDK priming / bounded
 * underrun), and a FINISHed generation is paced until the physical cursor
 * passes its exact tail.  Priming is bounded so an idle session cannot spin
 * forever.
 */
static int sendspin_live(struct sendspin_state *sp)
{
    struct le_audio_sink_progress progress;

    if (!sp->sink || !sp->have_generation)
        return 0;
    if (le_audio_sink_get_progress(sp->sink, &progress) != LE_AUDIO_SINK_OK)
        return 0;
    if (!progress.active)
        return 0;
    if (progress.finished && progress.completed)
        return 0;
    if (!progress.finished && progress.queued_frames == 0u &&
        sp->starve_periods >= SENDPIN_PRIME_LIMIT)
        return 0;
    sp->hold_until_us = g_sendspin_hold_us > 0 ? sendspin_now_us() + g_sendspin_hold_us : 0;
    return 1;
}

/* Output still held warm after the last live Sendspin generation. */
static int sendspin_held(const struct sendspin_state *sp)
{
    return sp->sink && sp->hold_until_us != 0 &&
           sendspin_now_us() < sp->hold_until_us;
}

/*
 * Sendspin is a media-class source that skips the producer FIFOs: its frames
 * are staged straight from the framed sink into render_period().  Everything
 * that observes "media" through a source bus (the published playback status
 * and the music analysis tap) therefore has to ask the sink as well, or a
 * Sendspin-only stream reports idle and never animates the LEDs.
 */
static int sendspin_media_active(void)
{
    return sendspin_live(&g_sendspin);
}

/*
 * Peek the queued source frames for the current period (non-consuming).
 *
 * A generation's first source frame waits until a whole period is queued (or
 * the generation is FINISHed).  Otherwise a partial first period is padded to
 * PERIOD_SIZE with generated silence, and the SDK -- which aligns its stream
 * to the first played-frame report and then assumes its queued frames play
 * back to back -- never sees that padding: the start of the stream plays late
 * by it (60 ms measured on the Dot) until feedback forces a resync.  Padding
 * before the first source frame is already in that first report, so it is
 * harmless.  (A two-period cushion was tried: the SDK never queues that much,
 * so it only delayed the start.)  Once started, a short queue is a real
 * underrun and is rendered as before.
 */
static size_t sendspin_stage(struct sendspin_state *sp)
{
    if (!sp->sink || !sp->have_generation) {
        sp->stage_frames = 0;
        return 0;
    }
    if (!sp->source_started) {
        struct le_audio_sink_progress progress;

        if (le_audio_sink_get_progress(sp->sink, &progress) != LE_AUDIO_SINK_OK ||
            (!progress.finished && progress.queued_frames < PERIOD_SIZE)) {
            sp->stage_frames = 0;
            return 0;
        }
    }
    sp->stage_frames = le_audio_sink_render(sp->sink, sp->stage, PERIOD_SIZE,
                                            &sp->first_frame);
    if (sp->stage_frames)
        sp->source_started = 1;
    return sp->stage_frames;
}

static void sendspin_close_timing(struct sendspin_state *sp)
{
    if (sp->timing) {
        le_audio_timing_destroy(sp->timing);
        sp->timing = NULL;
    }
}

/*
 * Reap the verified playhead and publish source-relative progress + the
 * timing horizon to the sink.  Completed events are drained with a bounded
 * loop so the event ring cannot overflow.  Only the live generation is fed:
 * BOTH the sample's epoch and generation must name the live generation before
 * either the source cursor or the source finish is attributed to it, so a
 * predecessor tail still draining after a successor OPEN can never be
 * published as the successor's valid horizon.  A query that cannot be
 * produced re-asserts explicit INVALID rather than leaving an earlier
 * calibrated VALID observation standing.  A chain whose output latency is
 * unmeasured publishes its anchored finish as UNCALIBRATED, never as VALID.
 */
static void sendspin_publish_progress(struct sendspin_state *sp)
{
    struct le_audio_timing_progress progress;
    struct le_audio_timing_completed completed;
    unsigned int guard = 0;
    int live_identity;

    if (!sp->timing || !sp->have_generation)
        return;
    if (le_audio_timing_progress(sp->timing, &progress) != LE_AUDIO_TIMING_OK) {
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_INVALID,
                                        0u);
        return;
    }

    live_identity = progress.valid && progress.epoch == sp->epoch &&
                    progress.generation == sp->generation;

    if (live_identity && progress.source_valid) {
        if ((int64_t)progress.source_frame > sp->played_high_water)
            sp->played_high_water = (int64_t)progress.source_frame;
        (void)le_audio_sink_note_playhead(sp->sink, sp->epoch, sp->generation,
                                          (uint64_t)sp->played_high_water);
    }

    if (live_identity && progress.source_finish_valid)
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_VALID,
                                        progress.source_finish_us);
    else if (live_identity && progress.source_finish_uncalibrated)
        /* Same anchor, unmeasured chain latency treated as zero: a real
         * finish the companion can report instead of stamping its own clock
         * at poll time.  Deliberately not VALID. */
        (void)le_audio_sink_note_timing(
            sp->sink, sp->epoch, sp->generation,
            LE_AUDIO_SINK_PROGRESS_TIMING_UNCALIBRATED,
            progress.source_finish_us);
    else if (progress.status == LE_AUDIO_TIMING_ERR_XRUN ||
             progress.status == LE_AUDIO_TIMING_ERR_RECONCILE)
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_ERROR,
                                        0u);
    else
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_INVALID,
                                        0u);

    while (guard++ <= LE_AUDIO_LEDGER_CAPACITY &&
           le_audio_timing_take_completed(sp->timing, &completed) ==
               LE_AUDIO_TIMING_OK &&
           completed.valid) {
        /* Drained exactly once, oldest first.  The source high-water survives
         * reaping, so draining a completed event never loses the exact tail;
         * a predecessor event is dropped without touching the successor. */
    }
}

/*
 * Record a fully- or partially-accepted hardware range: submit the exact
 * source/generated split of the accepted prefix to the timing ledger, then
 * consume exactly the accepted source frames from the sink queue.  The
 * rendered buffer is preserved by the caller, so only the unwritten suffix is
 * ever retried.  A non-zero return means the accepted frames cannot be
 * accounted; the caller must contain that as an irreversible discontinuity
 * rather than leaving an accepted, unaccounted write live.
 */
static int sendspin_account_range(struct sendspin_state *sp,
                                  size_t accepted_frames,
                                  size_t source_frames,
                                  uint64_t first_frame)
{
    size_t source_accepted = accepted_frames < source_frames
                                 ? accepted_frames : source_frames;
    size_t generated_accepted = accepted_frames - source_accepted;
    int status = LE_AUDIO_TIMING_OK;

    if (sp->timing) {
        if (source_accepted > 0u) {
            struct le_audio_timing_submission submission;

            memset(&submission, 0, sizeof(submission));
            submission.epoch = sp->epoch;
            submission.generation = sp->generation;
            submission.source_first_frame = first_frame;
            submission.frames = (uint32_t)source_accepted;
            submission.generated = 0;
            status = le_audio_timing_submit(sp->timing, &submission);
        }
        if (status == LE_AUDIO_TIMING_OK && generated_accepted > 0u) {
            struct le_audio_timing_submission submission;

            memset(&submission, 0, sizeof(submission));
            submission.epoch = sp->epoch;
            submission.generation = sp->generation;
            submission.frames = (uint32_t)generated_accepted;
            submission.generated = 1;
            status = le_audio_timing_submit(sp->timing, &submission);
        }
    }
    if (status != LE_AUDIO_TIMING_OK)
        return -1;

    /* Commit exactly the real source frames the hardware accepted; the queue
     * head advances so those frames are never rendered a second time. */
    if (source_accepted > 0u &&
        le_audio_sink_commit(sp->sink, sp->epoch, sp->generation,
                             source_accepted) != LE_AUDIO_SINK_OK)
        return -1;
    return 0;
}

/*
 * Fence and drop the live generation after a write error or an unaccountable
 * accepted write.  The sink session is CANCELLED so the next poll cannot
 * re-adopt the same still-active generation and its unread queue is
 * discarded; because no retransmit-from-cursor exists, the SDK must open a
 * fresh, strictly higher generation.  The identity is captured first, so a
 * successor that opened between the failure and this call is never touched
 * (its own (epoch, generation) does not match the failed pair).
 */
static void sendspin_drop_generation(struct sendspin_state *sp)
{
    uint32_t epoch = sp->epoch;
    uint32_t generation = sp->generation;

    if (sp->sink && sp->have_generation)
        (void)le_audio_sink_cancel(sp->sink, epoch, generation);
    sp->have_generation = 0;
    sp->source_started = 0;
    sp->starve_periods = 0;
    sp->stage_frames = 0;
}

/*
 * Fail closed a FINISHed generation the engine cannot complete because the
 * timing model is unavailable (le_audio_timing_create() returned NULL after
 * the PCM started).  Without a DAC timeline there is no physical playhead to
 * observe, so the exact tail can never be confirmed: rather than fabricate a
 * completion or guess DAC timing, publish an explicit timing error for the
 * live (epoch, generation) and CANCEL exactly that generation.  The identity
 * is captured before the cancel, so a successor that opened in the meantime
 * is never touched, and recovery requires a fresh, strictly higher OPEN.  Any
 * uncommitted frames are discarded with the cancelled generation; the ring is
 * left to drain on the normal teardown.
 */
static void sendspin_fail_closed_no_timing(struct sendspin_state *sp)
{
    if (!sp->sink || !sp->have_generation)
        return;
    (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                    LE_AUDIO_SINK_PROGRESS_TIMING_ERROR, 0u);
    sendspin_drop_generation(sp);
}

/*
 * Wide (S32_LE) output state, defined with the renderer below.  When the PCM
 * is open wide the hardware takes wide_samples; the int16 period remains the
 * AEC reference.  Frame accounting is format-independent.
 */
static int wide_output;
static int32_t wide_samples[PERIOD_SIZE * OUTPUT_CHANNELS];

/*
 * Write one fully-rendered hardware period for a Sendspin-driven generation
 * and account it.  Handles full, positive-short (retry ONLY the unwritten
 * suffix -- the rendered buffer is preserved and DSP never advances twice)
 * and -1/errno==EPIPE/ESTRPIPE outcomes.  A backend that claims to accept
 * more frames than it was asked for is refused, never trusted.  The exact
 * source/padding split of whatever the hardware accepted is recorded before
 * any error tears the session down, so accepted samples are never rewound and
 * no error leaves an accepted, unaccounted write live.  Returns 0 on full
 * acceptance, -1 on a fatal or XRUN error (the caller tears the PCM down and
 * reopens).
 */
#ifdef LE_ENGINE_LATENCY_TRACE
static void latency_trace(struct pcm *pcm);
#endif

static int sendspin_write_and_account(struct sendspin_state *sp,
                                      struct pcm *pcm, const int16_t *samples,
                                      size_t period_frames,
                                      size_t source_frames,
                                      uint64_t first_frame,
                                      struct le_aec_reference_sender *reference,
                                      unsigned int activity_mask)
{
    size_t done = 0;
    unsigned int zero_retries = 0;
    int write_errno = 0;

    if (source_frames > period_frames)
        source_frames = period_frames;
    while (done < period_frames) {
        unsigned int remaining = (unsigned int)(period_frames - done);
        int rc = wide_output ?
            pcm_writei(pcm, wide_samples + done * OUTPUT_CHANNELS, remaining) :
            pcm_writei(pcm, samples + done * OUTPUT_CHANNELS, remaining);

        if (rc > 0) {
            if ((unsigned int)rc > remaining) {
                /* A backend that accepts more than it was asked for cannot be
                 * accounted against the rendered buffer: a fatal error. */
                write_errno = EIO;
                break;
            }
            done += (size_t)rc;
            zero_retries = 0;
            continue;
        }
        if (rc == 0) {
            if (++zero_retries > SENDPIN_WRITE_ZERO_RETRIES) {
                write_errno = EPIPE;   /* bounded zero progress -> fence */
                break;
            }
            continue;
        }
        write_errno = errno;           /* rc < 0: errno preserved */
        break;
    }

    if (done < period_frames) {
        /* Not fully accepted.  Account the accepted prefix first (it is in the
         * ring and will play), then fence: an XRUN explicitly resets the ring
         * and drops the unplayed backlog, a fatal error quarantines the
         * timeline.  Either way the affected generation is cancelled so the
         * next poll cannot re-adopt it. */
        if (done > 0u)
            (void)sendspin_account_range(sp, done, source_frames, first_frame);
        if (sp->timing) {
            if (write_errno == EPIPE || write_errno == ESTRPIPE) {
                le_audio_timing_fence(sp->timing, LE_AUDIO_TIMING_ERR_XRUN);
                (void)le_audio_timing_reset(sp->timing);
                (void)pcm_prepare(pcm);
            } else {
                le_audio_timing_fence(sp->timing, LE_AUDIO_TIMING_ERR_INVALID);
            }
        }
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_ERROR,
                                        0u);
        sendspin_drop_generation(sp);
        return -1;
    }

    /* AEC reference is derived from the final mix, once per accepted period. */
    (void)le_aec_reference_publish(reference, samples, period_frames,
                                   OUTPUT_CHANNELS, activity_mask);
#ifdef LE_ENGINE_LATENCY_TRACE
    if (period_frames == PERIOD_SIZE)
        latency_trace(pcm);
#endif

    if (sendspin_account_range(sp, period_frames, source_frames,
                               first_frame) != 0) {
        /* An accepted write that cannot be accounted is a fenced
         * discontinuity, not a silent success: contain it so it is never left
         * live to be replayed from the cursor. */
        if (sp->timing)
            le_audio_timing_fence(sp->timing, LE_AUDIO_TIMING_ERR_RANGE);
        (void)le_audio_sink_note_timing(sp->sink, sp->epoch, sp->generation,
                                        LE_AUDIO_SINK_PROGRESS_TIMING_ERROR,
                                        0u);
        sendspin_drop_generation(sp);
        return -1;
    }

    sendspin_publish_progress(sp);
    return 0;
}

enum source_role {
	SOURCE_MEDIA,
	SOURCE_SYSTEM,
	SOURCE_ANNOUNCEMENT,
	SOURCE_ALARM,
	SOURCE_AIRPLAY
};

/* Identity of the AirPlay session marker.  A replaced marker is a new session
 * even when ext4 hands the freed inode back within the same timestamp tick, so
 * the token the bridge wrote is the identity; an empty or foreign-content
 * marker falls back to the stat fields. */
struct airplay_marker {
	struct stat st;
	char token[AIRPLAY_TOKEN_LENGTH + 1];
};

struct source_bus {
	const char *name;
	enum source_role role;
	char path[256];
	int fd;
	unsigned int idle_periods;
	int32_t gain_q15;
	int airplay_volume_missing;
	int airplay_session_seen;
	int airplay_idle_drained;
	int airplay_reset_ready;
	int airplay_reset_pending;
	char airplay_reset_token[33];
	struct airplay_marker airplay_marker;
	int airplay_admitted;
	int32_t airplay_last_gain;
	unsigned int airplay_invalid_reads;
	int16_t *samples;
	size_t capacity;
	size_t received;
};

struct music_visualizer {
	struct audio_visualizer analyzer;
	uint8_t levels[AUDIO_VISUALIZER_BANDS];
	struct music_features features;
	struct music_feature_transport transport;
	unsigned int feature_version;
	unsigned int frame_periods;
	unsigned int silent_periods;
	int active;
	int16_t analysis[PERIOD_SIZE * INPUT_CHANNELS];
};

static volatile sig_atomic_t stopping;

static void on_signal(int signo)
{
    if (signo == SIGTERM || signo == SIGINT)
        stopping = 1;
}

static int set_enum_control(struct mixer *mixer, const char *name,
                            const char *value)
{
    struct mixer_ctl *control = mixer_get_ctl_by_name(mixer, name);

    if (!control)
        return -1;
    return mixer_ctl_set_enum_by_string(control, value);
}

static int set_stereo_control(struct mixer *mixer, const char *name, int value)
{
    struct mixer_ctl *control = mixer_get_ctl_by_name(mixer, name);

    if (!control || mixer_ctl_get_num_values(control) < 2)
        return -1;
    if (mixer_ctl_set_value(control, 0, value) < 0)
        return -1;
    return mixer_ctl_set_value(control, 1, value);
}


static int set_single_control(struct mixer *mixer, const char *name, int value)
{
    struct mixer_ctl *control = mixer_get_ctl_by_name(mixer, name);

    if (!control || mixer_ctl_get_num_values(control) < 1)
        return -1;
    return mixer_ctl_set_value(control, 0, value);
}

/*
 * Per-target speaker policy.  The zero-argument defaults are Radar's, so a
 * missing or rejected profile never changes Radar behaviour.
 */
struct speaker_profile {
	int biscuit_chain;      /* 0 = radar_puffin chain, 1 = biscuit chain */
#ifdef LIBREECHO_TARGET_LIDAR
	int lidar_chain;        /* AIC32x4: crossover lives in the DAC biquads */
#endif
	int codec_flat;         /* kernel "Speaker Codec Profile": 0 Radar, 1 Flat */
	int hp_driver_gain;     /* codec "HP Driver Gain Volume" index */
#ifdef LIBREECHO_TARGET_LIDAR
	int lo_driver_gain;     /* codec "LO Driver Gain Volume" index */
#endif
	float pre_gain;         /* linear, biscuit chain only */
	float bass_makeup_db;   /* biscuit chain only */
#ifdef LIBREECHO_TARGET_LIDAR
	int playback_card;
	int playback_device;
	unsigned int playback_rate;
	unsigned int playback_channels;
	int playback_format;    /* 0 S16_LE, 1 S24_3LE, 2 S32_LE */
#endif
};

static struct speaker_profile speaker_profile = {
#ifdef LIBREECHO_TARGET_LIDAR
	.biscuit_chain = 0, .lidar_chain = 0, .codec_flat = 0,
	.hp_driver_gain = 6, .lo_driver_gain = 6,
	.pre_gain = 1.0f, .bass_makeup_db = 0.0f,
	.playback_card = 0, .playback_device = 23,
	.playback_rate = 48000U, .playback_channels = 2U, .playback_format = 0,
#else
	.biscuit_chain = 0, .codec_flat = 0, .hp_driver_gain = 6,
	.pre_gain = 1.0f, .bass_makeup_db = 0.0f,
#endif
};

/*
 * Output latency of a SOURCE frame past the ALSA hardware pointer, per speaker
 * chain, for the Sendspin timing model: speaker-chain DSP delay (the Dot
 * limiter's 2 * BISCUIT_LA look-ahead and filter group delay) plus the codec
 * and amplifier path.  The timing model maps source frames to hardware
 * frames 1:1, so any DSP delay must be in this constant.  Measured with an
 * LE_ENGINE_LATENCY_TRACE engine, which stamps the pre-DSP mix at the
 * pointer, against the mic array's electrical reference channels on the same
 * CLOCK_MONOTONIC (sendspin/hotstage/latency-measure.sh), two runs of five
 * clicks each: biscuit (Echo Dot) 5.58-5.66 ms, radar_puffin (Echo 2nd gen,
 * 0.14.5 kernel) 2.97-3.11 ms.  A new chain must be measured before it gets
 * a value; until then a negative latency keeps Sendspin timing uncalibrated,
 * so its finish is published anchored to the hardware sample with this delay
 * omitted, never as a calibrated horizon.
 */
#define BISCUIT_OUTPUT_LATENCY_US 5620
#define RADAR_PUFFIN_OUTPUT_LATENCY_US 3040

static int chain_output_latency_us(const struct speaker_profile *profile)
{
#ifdef LIBREECHO_TARGET_LIDAR
	/* The Lidar chain (lidar_dsp.h, IIR only, no lookahead) adds no
	 * buffering, but the amplifier/BQ delay has not been measured yet; -1
	 * keeps Sendspin timing uncalibrated. */
	if (profile->lidar_chain)
		return -1;
#endif
	return profile->biscuit_chain ? BISCUIT_OUTPUT_LATENCY_US
				      : RADAR_PUFFIN_OUTPUT_LATENCY_US;
}

/* Arm the output while keeping the codec muted.  This is used before a
 * stream exists, so enabling the physical amplifier cannot produce a pop. */
static int arm_output_controls(unsigned int card)
{
    struct mixer *mixer;
    int result = 0;

    mixer = mixer_open(card);
    if (!mixer) {
        fprintf(stderr, "audio-engine: mixer %u unavailable\n", card);
        return -1;
    }
#ifdef LIBREECHO_TARGET_LIDAR
    if (speaker_profile.lidar_chain) {
        /* Selecting Speaker runs the machine driver's crossover, mono mix
         * and amplifier enable.  Keep the DAC muted until the first period
         * is queued, so enabling the amplifier cannot pop. */
        if (set_enum_control(mixer, "Output Route", "Speaker") < 0)
            result = -1;
        if (set_single_control(mixer, "DAC Mono Mix Switch", 1) < 0)
            result = -1;
        if (set_stereo_control(mixer, "LO DAC Playback Switch", 0) < 0)
            result = -1;
        if (set_single_control(mixer, "LOL Output Mixer L_DAC Switch", 1) < 0)
            result = -1;
        if (set_single_control(mixer, "LOR Output Mixer R_DAC Switch", 1) < 0)
            result = -1;
        if (set_stereo_control(mixer, "LO Driver Gain Volume",
                               speaker_profile.lo_driver_gain) < 0)
            result = -1;
        mixer_close(mixer);
        return result;
    }
#endif
    if (set_enum_control(mixer, "MFP Gpio Mute", "On") < 0)
        result = -1;
    if (set_enum_control(mixer, "Ext_Speaker_Amp_Switch", "Off") < 0)
        result = -1;
    if (set_enum_control(mixer, "Audio_DacMux_Setting", "Off") < 0)
        result = -1;
    if (set_enum_control(mixer, "Board Channel Config", "Stereo") < 0)
        result = -1;
    if (set_enum_control(mixer, "Right Channel Only", "Off") < 0)
        result = -1;
    if (set_stereo_control(mixer, "HP DAC Playback Switch", 1) < 0)
        result = -1;
    if (set_single_control(mixer, "HPL Output Mixer L_DAC Switch", 1) < 0)
        result = -1;
    if (set_single_control(mixer, "HPR Output Mixer R_DAC Switch", 1) < 0)
        result = -1;
    if (set_single_control(mixer, "HPR Output Mixer IN1_R Switch", 0) < 0)
        result = -1;
    if (set_stereo_control(mixer, "HP Driver Gain Volume",
                           speaker_profile.hp_driver_gain) < 0)
        result = -1;
    /* Radar is the kernel default, so kernels without the control keep
     * working; a Flat request on such a kernel is reported, not fatal. */
    if (set_enum_control(mixer, "Speaker Codec Profile",
                         speaker_profile.codec_flat ? "Flat" : "Radar") < 0 &&
        speaker_profile.codec_flat)
        fprintf(stderr, "audio-engine: Speaker Codec Profile Flat unavailable\n");
    mixer_close(mixer);
    return result;
}

/* Audiod alone writes PCM Playback Volume. Never compensate for a missing or
 * mismatched reference by changing the codec from this PCM owner. */
static int verify_codec_reference(unsigned int card)
{
	struct mixer *mixer = mixer_open(card);
	struct mixer_ctl *control;
	int result = -1;
	if (!mixer)
		return -1;
	control = mixer_get_ctl_by_name(mixer, "PCM Playback Volume");
	/* MT8163 PCM Playback Volume uses -127..48; raw index 127 = 0 dB. */
	if (control && mixer_ctl_get_num_values(control) >= 2 &&
	    mixer_ctl_get_value(control, 0) == 127 &&
	    mixer_ctl_get_value(control, 1) == 127)
		result = 0;
	mixer_close(mixer);
	return result;
}

/* Enable the physical amplifier while keeping the codec muted, then let its
 * power rail settle before queuing the first PCM period. */
static int power_output_controls(unsigned int card)
{
    struct mixer *mixer;
    int result = 0;

#ifdef LIBREECHO_TARGET_LIDAR
    if (speaker_profile.lidar_chain)
        return 0; /* Output Route at arm already enabled the amplifier */
#endif
    mixer = mixer_open(card);
    if (!mixer) {
        fprintf(stderr, "audio-engine: mixer %u unavailable\n", card);
        return -1;
    }
    if (set_enum_control(mixer, "MFP Gpio Mute", "On") < 0)
        result = -1;
    if (set_enum_control(mixer, "Ext_Speaker_Amp_Switch", "On") < 0)
        result = -1;
    mixer_close(mixer);
    usleep(AMP_SETTLE_US);
    if (result < 0)
        fprintf(stderr, "audio-engine: output power controls unavailable\n");
    return result;
}

static int unmute_output_controls(unsigned int card)
{
    struct mixer *mixer;
    int result = 0;

    mixer = mixer_open(card);
    if (!mixer) {
        fprintf(stderr, "audio-engine: mixer %u unavailable\n", card);
        return -1;
    }
#ifdef LIBREECHO_TARGET_LIDAR
    if (speaker_profile.lidar_chain) {
        /* AIC32x4 line-out switch, not the Radar MFP mute. */
        if (set_stereo_control(mixer, "LO DAC Playback Switch", 1) < 0)
            result = -1;
        mixer_close(mixer);
        if (result < 0)
            fprintf(stderr, "audio-engine: output unmute control unavailable\n");
        return result;
    }
#endif
    if (set_enum_control(mixer, "MFP Gpio Mute", "Off") < 0)
        result = -1;
    mixer_close(mixer);
    if (result < 0)
        fprintf(stderr, "audio-engine: output unmute control unavailable\n");
    return result;
}

static int disable_output_controls(unsigned int card)
{
    struct mixer *mixer;
    int result = 0;

    mixer = mixer_open(card);
    if (!mixer) {
        fprintf(stderr, "audio-engine: mixer %u unavailable\n", card);
        return -1;
    }
#ifdef LIBREECHO_TARGET_LIDAR
    if (speaker_profile.lidar_chain) {
        /* Mute the DAC, then move the machine driver off Speaker, which
         * powers the amplifier down before the mux changes. */
        if (set_stereo_control(mixer, "LO DAC Playback Switch", 0) < 0)
            result = -1;
        if (set_enum_control(mixer, "Output Route", "Line Out") < 0)
            result = -1;
        mixer_close(mixer);
        if (result < 0)
            fprintf(stderr, "audio-engine: output disable controls unavailable\n");
        return result;
    }
#endif
    /* Mute before removing amplifier power to avoid a shutdown pop. */
    if (set_enum_control(mixer, "MFP Gpio Mute", "On") < 0)
        result = -1;
    if (set_enum_control(mixer, "Ext_Speaker_Amp_Switch", "Off") < 0)
        result = -1;
    mixer_close(mixer);
    if (result < 0)
        fprintf(stderr, "audio-engine: output disable controls unavailable\n");
    return result;
}

static int ensure_fifo(const char *path)
{
    struct stat st;

    if (mkfifo(path, 0666) == 0)
        return 0;
    if (errno != EEXIST)
        return -1;
    if (stat(path, &st) < 0 || !S_ISFIFO(st.st_mode)) {
        errno = EEXIST;
        return -1;
    }
    return 0;
}

/*
 * One zero-wait attempt is the entire LED transport budget.  AF_UNIX connect
 * and send are both nonblocking; poll(2) only samples readiness and can never
 * delay the PCM owner.  A missing, full or restarting LED daemon drops a
 * visual frame rather than perturbing audio.
 */
static int send_led_request(const char *request)
{
	struct sockaddr_un address;
	struct pollfd pollfd;
	size_t length = strlen(request);
	socklen_t error_length;
	int socket_error = 0;
	int fd;
	int result;

	fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
	if (fd < 0)
		return -1;
	memset(&address, 0, sizeof(address));
	address.sun_family = AF_UNIX;
	if (strlen(LED_SOCKET) >= sizeof(address.sun_path)) {
		close(fd);
		return -1;
	}
	strcpy(address.sun_path, LED_SOCKET);
	result = connect(fd, (struct sockaddr *)&address, sizeof(address));
	if (result < 0 && errno != EINPROGRESS && errno != EAGAIN) {
		close(fd);
		return -1;
	}
	if (result < 0) {
		pollfd.fd = fd;
		pollfd.events = POLLOUT;
		pollfd.revents = 0;
		do {
			result = poll(&pollfd, 1, 0);
		} while (result < 0 && errno == EINTR);
		error_length = sizeof(socket_error);
		if (result <= 0 ||
		    getsockopt(fd, SOL_SOCKET, SO_ERROR, &socket_error,
			       &error_length) < 0 ||
		    socket_error != 0) {
			close(fd);
			return -1;
		}
	}
	result = send(fd, request, length, MSG_DONTWAIT | MSG_NOSIGNAL);
	close(fd);
	return result == (int)length ? 0 : -1;
}

/* Announcement indication retains the existing owner-scoped green pulse. */
static void set_announcement_led(int active)
{
	const char *request_on =
		"{\"v\":1,\"id\":1,\"cmd\":\"pattern\",\"args\":"
		"{\"name\":\"pulse\",\"r\":0,\"g\":255,\"b\":0,"
		"\"brightness\":55,\"repeats\":0,"
		"\"owner\":\"announcement\"}}\n";
	const char *request_off =
		"{\"v\":1,\"id\":1,\"cmd\":\"pattern\",\"args\":"
		"{\"name\":\"stop\",\"owner\":\"announcement\"}}\n";

	(void)send_led_request(active ? request_on : request_off);
}

/*
 * The producer session id is nonzero and stable for one engine lifetime.  It
 * is reseeded only when the engine process starts (or is restarted by the
 * supervisor), which is the producer reset boundary.  music_session_id.h makes
 * the value collision-resistant across two rapid restarts (full monotonic ns,
 * pid and kernel entropy) while keeping the frozen uint32 wire field.
 */
static uint32_t music_visualizer_seed(void)
{
	return music_session_id_seed();
}

/*
 * Compatibility switch.  Version 2 (the frozen perceptual contract) is the
 * default; LIBREECHO_AUDIO_VISUALIZER_VERSION=1 keeps the legacy twelve-level
 * frame for a consumer that has not migrated yet.
 */
static unsigned int music_visualizer_feature_version(void)
{
	const char *value = getenv("LIBREECHO_AUDIO_VISUALIZER_VERSION");

	if (value && value[0] == '1' && value[1] == '\0')
		return 1U;
	return MUSIC_FEATURES_VERSION;
}

static void release_music_visualizer(struct music_visualizer *visualizer)
{
	const char *request =
		"{\"v\":1,\"id\":2,\"cmd\":\"visualizer\",\"args\":"
		"{\"action\":\"stop\",\"owner\":\"music\"}}\n";

	if (visualizer->active)
		(void)send_led_request(request);
	visualizer->active = 0;
	visualizer->frame_periods = 0;
}

static void stop_music_visualizer(struct music_visualizer *visualizer)
{
	release_music_visualizer(visualizer);
	visualizer->silent_periods = 0;
	memset(visualizer->levels, 0, sizeof(visualizer->levels));
	audio_visualizer_reset(&visualizer->analyzer);
}

static int send_music_visualizer_frame(struct music_visualizer *visualizer)
{
	char request[MUSIC_FEATURES_FRAME_MAX];
	uint32_t seq = music_feature_transport_next_seq(&visualizer->transport);
	uint32_t timestamp =
		music_feature_transport_timestamp_ms(&visualizer->transport);
	int length;

	length = music_features_format_frame(request, sizeof(request),
		&visualizer->features, visualizer->levels,
		VISUALIZER_BRIGHTNESS, visualizer->feature_version,
		visualizer->transport.session, seq, timestamp);
	if (length < 0)
		return -1;
	return send_led_request(request);
}

static int higher_priority_active(const struct source_bus *sources)
{
	const size_t period_bytes = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t);

	return sources[SOURCE_SYSTEM].received >= period_bytes ||
		sources[SOURCE_ANNOUNCEMENT].received >= period_bytes ||
		sources[SOURCE_ALARM].received >= period_bytes;
}

static int source_period_ready(const struct source_bus *source);

/*
 * Music analysis tap (#44): the media and AirPlay buses summed in stereo at
 * unity gain, ahead of sender volume, master volume, speaker EQ and limiting,
 * so the features describe the programme rather than the playback level.  A
 * bus at zero gain is left out so a muted sender does not animate the LEDs.
 */
static void music_analysis_period(const struct source_bus *sources,
				  const int16_t *sendspin,
				  size_t sendspin_frames, int16_t *analysis)
{
	static const unsigned int music_sources[] = {
		SOURCE_MEDIA, SOURCE_AIRPLAY
	};
	size_t sample;
	unsigned int i;

	memset(analysis, 0, PERIOD_SIZE * INPUT_CHANNELS * sizeof(*analysis));
	for (i = 0; i < sizeof(music_sources) / sizeof(music_sources[0]); ++i) {
		const struct source_bus *source = &sources[music_sources[i]];

		if (!source_period_ready(source) || source->gain_q15 <= 0 ||
		    (music_sources[i] == SOURCE_AIRPLAY &&
		     source->airplay_volume_missing))
			continue;
		for (sample = 0; sample < PERIOD_SIZE * INPUT_CHANNELS; ++sample) {
			int32_t sum = (int32_t)analysis[sample] +
				source->samples[sample];

			analysis[sample] = (int16_t)(sum > 32767 ? 32767 :
						     sum < -32768 ? -32768 : sum);
		}
	}
	/* Sendspin never reaches a producer FIFO: render_period() mixes the
	 * staged frames directly.  Analyse that same stage at unity so a
	 * Sendspin-only programme drives the LED visualizer instead of being
	 * measured as silence. */
	if (sendspin && sendspin_frames > 0) {
		size_t samples = sendspin_frames * OUTPUT_CHANNELS;

		if (samples > PERIOD_SIZE * INPUT_CHANNELS)
			samples = PERIOD_SIZE * INPUT_CHANNELS;
		for (sample = 0; sample < samples; ++sample) {
			int32_t sum = (int32_t)analysis[sample] +
				sendspin[sample];

			analysis[sample] = (int16_t)(sum > 32767 ? 32767 :
						     sum < -32768 ? -32768 : sum);
		}
	}
}

static void process_music_visualizer(struct music_visualizer *visualizer,
				     const struct source_bus *sources,
				     const int16_t *sendspin,
				     size_t sendspin_frames)
{
	unsigned int band;
	int audible = 0;

	if (higher_priority_active(sources) ||
	    (sources[SOURCE_MEDIA].received == 0 &&
	     sources[SOURCE_AIRPLAY].received == 0 &&
	     sendspin_frames == 0 && !sendspin_media_active())) {
		stop_music_visualizer(visualizer);
		return;
	}

	/*
	 * Advance the producer clock.  begin_tick rotates to a fresh session
	 * (from music_visualizer_seed) when the cumulative analysed-music clock
	 * would wrap the frozen 32-bit timestamp_ms, so a consumer never sees a
	 * backward timestamp inside one session; seq and the clock restart with
	 * the new id.  The seed is only taken at that multi-week boundary.
	 */
	(void)music_feature_transport_begin_tick(&visualizer->transport,
						 music_visualizer_seed);
	music_analysis_period(sources, sendspin, sendspin_frames,
			      visualizer->analysis);
	audio_visualizer_process_features(&visualizer->analyzer,
					  visualizer->analysis,
					  PERIOD_SIZE, INPUT_CHANNELS,
					  visualizer->levels,
					  &visualizer->features);
	for (band = 0; band < AUDIO_VISUALIZER_BANDS; ++band)
		if (visualizer->levels[band] != 0) {
			audible = 1;
			break;
		}
	if (audible) {
		visualizer->silent_periods = 0;
	} else if (visualizer->silent_periods < VISUALIZER_SILENT_PERIODS) {
		++visualizer->silent_periods;
	}
	if (visualizer->silent_periods >= VISUALIZER_SILENT_PERIODS) {
		release_music_visualizer(visualizer);
		return;
	}

	if (++visualizer->frame_periods < VISUALIZER_FRAME_PERIODS)
		return;
	visualizer->frame_periods = 0;
	if (send_music_visualizer_frame(visualizer) == 0)
		visualizer->active = 1;
}

static void sync_announcement_led(const struct source_bus *sources,
				  int *active)
{
	int wanted = sources[SOURCE_ANNOUNCEMENT].idle_periods > 0;

	if (wanted == *active)
		return;
	set_announcement_led(wanted);
	*active = wanted;
}

static unsigned int source_activity_mask(const struct source_bus *sources)
{
	unsigned int mask = 0;

	if (sources[SOURCE_MEDIA].idle_periods > 0 ||
	    (sources[SOURCE_AIRPLAY].idle_periods > 0 &&
	     !sources[SOURCE_AIRPLAY].airplay_volume_missing) ||
	    sendspin_media_active())
		mask |= PLAYBACK_BUS_MEDIA;
	if (sources[SOURCE_SYSTEM].idle_periods > 0)
		mask |= PLAYBACK_BUS_SYSTEM;
	if (sources[SOURCE_ANNOUNCEMENT].idle_periods > 0)
		mask |= PLAYBACK_BUS_ANNOUNCEMENT;
	if (sources[SOURCE_ALARM].idle_periods > 0)
		mask |= PLAYBACK_BUS_ALARM;
	return mask;
}

static void sync_playback_status(const struct source_bus *sources,
				 struct playback_status *status)
{
	unsigned int mask = source_activity_mask(sources);

	(void)playback_status_publish(status, mask);
}

static void clear_source_activity(struct source_bus *sources,
				  int *announcement_led_active,
				  struct music_visualizer *visualizer,
				  struct playback_status *status)
{
	unsigned int i;

	for (i = 0; i < SOURCE_COUNT; ++i) {
		sources[i].idle_periods = 0;
		sources[i].received = 0;
	}
	sync_announcement_led(sources, announcement_led_active);
	stop_music_visualizer(visualizer);
	sync_playback_status(sources, status);
}

static int32_t db_to_q15(double db)
{
	double gain;

	if (db <= -144.0)
		return 0;
	if (db > 0.0)
		db = 0.0;
	gain = pow(10.0, db / 20.0) * 32768.0;
	if (gain <= 0.0)
		return 0;
	if (gain >= 32768.0)
		return 32768;
	return (int32_t)lround(gain);
}

static int airplay_is_active(const char *root)
{
	char path[256];

	if (snprintf(path, sizeof(path), "%s/%s", root,
		     AIRPLAY_ACTIVE_FILE) < 0)
		return 0;
	{
		struct stat st;
		return lstat(path, &st) == 0 && S_ISREG(st.st_mode);
	}
}

static int airplay_volume_to_mixer(const char *root)
{
	char path[256], marker[256], ack_path[256];
	char buffer[64], ack_text[160];
	char *end;
	double db;
	int fd;
	ssize_t n;
	struct stat active, callback, current, ack_stat;
	unsigned long long md, mi, vd, vi;
	long long ms, vs;
	long mn, vn;

	if (snprintf(marker, sizeof(marker), "%s/%s", root,
		     AIRPLAY_ACTIVE_FILE) >= (int)sizeof(marker) ||
	    snprintf(path, sizeof(path), "%s/%s", root,
		     AIRPLAY_VOLUME_FILE) >= (int)sizeof(path) ||
	    snprintf(ack_path, sizeof(ack_path), "%s/%s", root,
		     AIRPLAY_MASTER_FILE) >= (int)sizeof(ack_path) ||
	    lstat(marker, &active) < 0 || !S_ISREG(active.st_mode))
		return -1;
	fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return -1;
	if (fstat(fd, &callback) < 0 || !S_ISREG(callback.st_mode) ||
	    callback.st_size <= 0 || callback.st_size >= (off_t)sizeof(buffer)) {
		close(fd);
		return -1;
	}
	n = read(fd, buffer, sizeof(buffer) - 1);
	close(fd);
	if (n <= 0 || stat(path, &current) < 0 ||
	    current.st_dev != callback.st_dev || current.st_ino != callback.st_ino)
		return -1;
	buffer[n] = '\0';
	errno = 0;
	db = strtod(buffer, &end);
	if (end == buffer || errno == ERANGE || !isfinite(db) ||
	    (db != -144.0 && (db < -30.0 || db > 0.0)))
		return -1;
	while (*end == ' ' || *end == '	' || *end == '\n' || *end == '\r')
		end++;
	if (*end != '\0')
		return -1;
	/* Open without following links or waiting for a FIFO writer. Only bounded
	 * regular ack files can enter the PCM loop's parser. */
	fd = open(ack_path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return -1;
	if (fstat(fd, &ack_stat) < 0 || !S_ISREG(ack_stat.st_mode) ||
	    ack_stat.st_size <= 0 || ack_stat.st_size >= (off_t)sizeof(ack_text)) {
		close(fd);
		return -1;
	}
	n = read(fd, ack_text, (size_t)ack_stat.st_size);
	close(fd);
	if (n != ack_stat.st_size)
		return -1;
	ack_text[n] = '\0';
	n = sscanf(ack_text, "%llu %llu %lld %ld %llu %llu %lld %ld",
		   &md, &mi, &ms, &mn, &vd, &vi, &vs, &vn);
	if (n != 8 || md != (unsigned long long)active.st_dev ||
	    mi != (unsigned long long)active.st_ino ||
	    ms != (long long)active.st_ctim.tv_sec || mn != active.st_ctim.tv_nsec ||
	    vd != (unsigned long long)callback.st_dev ||
	    vi != (unsigned long long)callback.st_ino ||
	    vs != (long long)callback.st_ctim.tv_sec || vn != callback.st_ctim.tv_nsec ||
	    stat(marker, &current) < 0 || current.st_dev != active.st_dev ||
	    current.st_ino != active.st_ino ||
	    current.st_ctim.tv_sec != active.st_ctim.tv_sec ||
	    current.st_ctim.tv_nsec != active.st_ctim.tv_nsec ||
	    stat(path, &current) < 0 || current.st_dev != callback.st_dev ||
	    current.st_ino != callback.st_ino ||
	    current.st_ctim.tv_sec != callback.st_ctim.tv_sec ||
	    current.st_ctim.tv_nsec != callback.st_ctim.tv_nsec)
		return -1;
	return db <= -144.0 ? 0 : 127;
}

static int32_t airplay_media_gain(int raw)
{
	/* Only explicit sender mute affects media; audiod owns the level. */
	return raw <= 0 ? 0 : 32768;
}

static int32_t read_media_gain(const char *root)
{
	char path[256];
	char buffer[64];
	char *end;
	double db;
	int fd;
	ssize_t n;

	if (snprintf(path, sizeof(path), "%s/media.volume", root) < 0)
		return 32768;
	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return 32768;
	n = read(fd, buffer, sizeof(buffer) - 1);
	close(fd);
	if (n <= 0)
		return 32768;
	buffer[n] = '\0';
	db = strtod(buffer, &end);
	if (end == buffer || !isfinite(db))
		return 32768;
	return db_to_q15(db);
}

/*
 * Separate reply volume (LibreEcho-UI #409).  audiod publishes the owner's
 * assistant-reply level beside master.volume as reply.volume, in the same
 * logical 0..100 form; the file is absent while replies follow the master.
 * When present, the system bus (Home Assistant and live-voice replies,
 * chimes) and the announcement bus (local speech) are mixed apart from the
 * master-scaled buses and take the logical gain of the reply level instead,
 * on the same taper, so a reply at level R sounds as loud as everything does
 * at master R.  Both sums then meet the shared speaker chain.  The reply gain
 * ramps across a period like the master does, so moving either level never
 * steps.  Media, AirPlay, Sendspin and the alarm bus keep the master level;
 * a master of zero (mute) still silences everything.
 */
#define REPLY_VOLUME_FILE "reply.volume"
static int reply_volume_percent = -1;   /* -1: replies follow the master */
static int32_t reply_target_q15 = -1;
static int32_t reply_current_q15 = -1;
static int32_t logical_master_gain(int percent);
static int logical_master_volume(const char *root);

/* A logical 0..100 level file as audiod publishes it ("N" or "N\n");
 * -1 when absent, not a regular file, or malformed. */
static int read_percent_file(const char *root, const char *name)
{
	char path[256], text[16], *end;
	struct stat st;
	int fd, n;
	long value;

	n = snprintf(path, sizeof(path), "%s/%s", root, name);
	if (n < 0 || n >= (int)sizeof(path))
		return -1;
	fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return -1;
	if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) ||
	    st.st_size <= 0 || st.st_size >= (off_t)sizeof(text)) {
		close(fd);
		return -1;
	}
	n = (int)read(fd, text, (size_t)st.st_size);
	close(fd);
	if (n != st.st_size)
		return -1;
	text[n] = '\0';
	errno = 0;
	value = strtol(text, &end, 10);
	if (errno || end == text || (*end != '\n' && *end != '\0') ||
	    (*end == '\n' && end[1] != '\0') || value < 0 || value > 100)
		return -1;
	return (int)value;
}

static int read_reply_volume(const char *root)
{
	return read_percent_file(root, REPLY_VOLUME_FILE);
}

/*
 * Owner media duck level (LibreEcho-UI #550).  audiod publishes the residual
 * media level under higher-priority audio as duck.volume, a logical 0..100
 * amplitude percent beside reply.volume; it is absent while the compiled
 * MEDIA_DUCK_Q15 (~25 %) applies.  While a level is published, esphomed may
 * also hold the duck for a whole voice turn (wake to reply) with duck.hold:
 * an empty regular file it re-touches about once a second while the turn is
 * listening or thinking, and removes at playback start or turn end.  A hold
 * older than DUCK_HOLD_FRESH_S (or dated in the future, after a clock step)
 * is ignored, so a crashed writer cannot keep music ducked.  Both files are
 * re-read once per period beside reply.volume; anything malformed means the
 * compiled default and no hold.
 */
#define DUCK_VOLUME_FILE "duck.volume"
#define DUCK_HOLD_FILE "duck.hold"
#define DUCK_HOLD_FRESH_S 3
static int32_t media_duck_q15 = MEDIA_DUCK_Q15;
static int media_duck_hold;

static int32_t duck_percent_q15(int percent)
{
	if (percent < 0)
		return MEDIA_DUCK_Q15;
	if (percent > 100)
		percent = 100;
	return (int32_t)((percent * 32768 + 50) / 100);
}

static int duck_hold_fresh(const char *root, time_t now)
{
	char path[256];
	struct stat st;
	int n = snprintf(path, sizeof(path), "%s/%s", root, DUCK_HOLD_FILE);

	if (n < 0 || n >= (int)sizeof(path) || lstat(path, &st) < 0 ||
	    !S_ISREG(st.st_mode))
		return 0;
	return st.st_mtime <= now + 1 && now - st.st_mtime <= DUCK_HOLD_FRESH_S;
}

static void apply_duck_settings(const char *root)
{
	int percent = read_percent_file(root, DUCK_VOLUME_FILE);

	media_duck_q15 = duck_percent_q15(percent);
	media_duck_hold = percent >= 0 && duck_hold_fresh(root, time(NULL));
}

static int32_t media_duck_gain(int32_t gain)
{
	return (int32_t)(((int64_t)gain * media_duck_q15) >> 15);
}

/* Refresh the reply level once per period, beside the master read. */
static void apply_reply_volume(const char *root)
{
	reply_volume_percent = read_reply_volume(root);
	if (reply_volume_percent < 0)
		reply_target_q15 = -1;
	else if (logical_master_volume(root) <= 0)
		reply_target_q15 = 0;
	else
		reply_target_q15 = logical_master_gain(reply_volume_percent);
}

static int reply_bus(unsigned int source)
{
	return source == SOURCE_SYSTEM || source == SOURCE_ANNOUNCEMENT;
}

static int setup_sources(struct source_bus *sources, const char *root)
{
	static const char *const names[SOURCE_COUNT] = {
		"media", "system", "announcement", "alarm", "airplay-media"
	};
	unsigned int i;
	const size_t period_bytes = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t);
	const size_t bytes = period_bytes * LE_AUDIO_PERIOD_BUFFER_PERIODS;

	if (mkdir(root, 0770) < 0 && errno != EEXIST)
		return -1;
	for (i = 0; i < SOURCE_COUNT; ++i) {
		memset(&sources[i], 0, sizeof(sources[i]));
		sources[i].name = names[i];
		sources[i].role = (enum source_role)i;
		sources[i].fd = -1;
		sources[i].gain_q15 = 32768;
		if (snprintf(sources[i].path, sizeof(sources[i].path),
			     "%s/%s.pcm", root, names[i]) < 0 ||
		    ensure_fifo(sources[i].path) < 0)
			return -1;
		sources[i].fd = open(sources[i].path,
				     O_RDWR | O_NONBLOCK | O_CLOEXEC);
		if (sources[i].fd < 0)
			return -1;
		sources[i].samples = calloc(1, bytes);
		if (!sources[i].samples)
			return -1;
		sources[i].capacity = bytes;
	}
	return 0;
}

static void close_sources(struct source_bus *sources)
{
	unsigned int i;

	for (i = 0; i < SOURCE_COUNT; ++i) {
		if (sources[i].fd >= 0)
			close(sources[i].fd);
		free(sources[i].samples);
		sources[i].samples = NULL;
		sources[i].fd = -1;
	}
}

/*
 * Wait for source input.  With wake_sink, also wake on Sendspin socket
 * activity (a new connection or a control/DATA datagram) so an idle engine
 * answers the companion within milliseconds instead of the next 20 ms poll
 * tick; the companion's control ops are bounded at a few tens of ms.  Only
 * the idle wait uses it: inside playback a datagram must not cut the FIFO
 * wait short, because a missing period there ends the session.
 */
static int poll_sources_ex(struct source_bus *sources, int timeout_ms,
			   int wake_sink)
{
	struct pollfd pollfds[SOURCE_COUNT + 2];
	unsigned int i;
	nfds_t count = SOURCE_COUNT;
	int result;

	for (i = 0; i < SOURCE_COUNT; ++i) {
		pollfds[i].fd = sources[i].fd;
		pollfds[i].events = POLLIN;
		pollfds[i].revents = 0;
	}
	if (wake_sink && g_sendspin.sink) {
		int fds[2];

		fds[0] = le_audio_sink_listen_fd(g_sendspin.sink);
		fds[1] = le_audio_sink_peer_fd(g_sendspin.sink);
		for (i = 0; i < 2; ++i) {
			if (fds[i] < 0)
				continue;
			pollfds[count].fd = fds[i];
			pollfds[count].events = POLLIN;
			pollfds[count].revents = 0;
			count += 1;
		}
	}
	do {
		result = poll(pollfds, count, timeout_ms);
	} while (result < 0 && errno == EINTR && !stopping);
	return result;
}

static int poll_sources(struct source_bus *sources, int timeout_ms)
{
	return poll_sources_ex(sources, timeout_ms, 0);
}

/*
 * Output-delay channel for Shairport (see airplay_delay.h).  The engine is the
 * only place that knows how much AirPlay audio is queued past the media FIFO
 * and how deep the ALSA ring is, so it publishes that, with a monotonic
 * timestamp and a cumulative count of the bytes it has read from the FIFO, in
 * a fixed-size seqlock page under the RAM bus root.  The bridge adds its own
 * part and Shairport's delay() reads the total.  Single-threaded: published
 * after every read_sources() batch and every period write, so a snapshot is
 * never older than one 20 ms poll tick (idle) or one 2048-frame period.
 */
static uint64_t g_airplay_media_read_bytes;
static struct le_ad_engine_pub g_airplay_delay;

/*
 * Output start time (issue #356).  Starting the output (arm, open, prepare,
 * verify, power, first write) blocks this single thread for about a second
 * (mostly one codec-driver prepare), so no snapshot can be published meanwhile
 * and the AirPlay delay would otherwise go stale and ignore the wait.  While
 * g_output_start_due_ns is set, "starting" snapshots carry it: the monotonic
 * time at which the PCM is expected to start draining.  The expectation is the
 * duration measured on the previous successful start (RAM only), initially a
 * default for the first start after the engine starts.  A short promise is not
 * harmless: on the Radar a 1.2 s default against a 1.45 s start made Shairport
 * drop ~37 late packets on that first session.  Radar and Dot both measure
 * 1.43-1.51 s, so the default sits at the top of that range.
 */
#define OUTPUT_START_DEFAULT_NS 1500000000ULL
#define OUTPUT_START_MIN_NS 50000000ULL
#define OUTPUT_START_MAX_NS 3000000000ULL
static uint64_t g_output_start_est_ns = OUTPUT_START_DEFAULT_NS;
static uint64_t g_output_start_due_ns;
/* The last publish that had a PCM: when its ALSA level was true, the level and
 * whether it is a real measurement. */
static uint64_t g_pcm_publish_at;
static uint32_t g_pcm_publish_alsa;
static int g_pcm_publish_valid;

static void airplay_delay_publish(struct pcm *pcm,
				  const struct source_bus *sources)
{
	const struct source_bus *ap = &sources[SOURCE_AIRPLAY];
	unsigned int avail = 0;
	struct timespec stamp;
	uint64_t now = le_ad_now_ns();
	uint64_t at = now;
	uint32_t alsa = 0;
	int alsa_valid = 1;
	int playing = pcm != NULL && !ap->airplay_volume_missing;

	if (!g_airplay_delay.page)
		return;
	if (pcm) {
		unsigned int buffer = pcm_get_buffer_size(pcm);

		if (pcm_get_htimestamp(pcm, &avail, &stamp) == 0 &&
		    buffer >= avail) {
			uint64_t ts = (uint64_t)stamp.tv_sec * 1000000000ULL +
				      (uint64_t)stamp.tv_nsec;

			alsa = buffer - avail;
			/* The ALSA timestamp is the moment the level was true. */
			if (ts != 0 && ts <= now)
				at = ts;
		} else {
			alsa_valid = 0;
		}
	}
	if (pcm) {
		g_pcm_publish_at = at;
		g_pcm_publish_alsa = alsa;
		g_pcm_publish_valid = alsa_valid;
	}
	le_ad_engine_publish(&g_airplay_delay, at, g_airplay_media_read_bytes,
			     (uint32_t)(ap->received / (INPUT_CHANNELS * sizeof(int16_t))),
			     alsa, alsa_valid, playing,
			     pcm ? 0 : g_output_start_due_ns);
}

/*
 * Called right after the first publish with the started PCM; start_ns is when
 * the start began.  Learns how long a start takes, defined as the time until
 * the PCM actually began consuming frames, so the delay reported before and
 * after that instant is the same figure:
 *
 * - Before it, a "starting" snapshot reports the queued frames plus the wait
 *   (due - now), so it falls with time down to the queued frames at the due
 *   time.
 * - After it, the snapshot reports queued + ALSA frames and falls at the DAC
 *   rate from the moment draining began.
 *
 * The PCM is opened with start_threshold 1, so draining begins with the first
 * write; write_period() writes whole periods (silence_size 0: no prefill by the
 * library), and the ALSA ring holds whole periods minus what has drained since.
 * The drain of the first publish therefore is  periods * PERIOD_SIZE - alsa
 * frames (periods = ceil(alsa / PERIOD_SIZE)), always less than one period
 * because the publish follows the write by a few milliseconds.  The drain began
 * that many frames before the level's timestamp, which gives the start instant.
 * An unmeasured ALSA level keeps the previous estimate.
 */
static void output_start_measured(uint64_t start_ns)
{
	uint64_t periods, drained, drained_ns, at, begin, est;

	if (!g_airplay_delay.page || !g_pcm_publish_valid || start_ns == 0)
		return;
	at = g_pcm_publish_at;
	if (at <= start_ns)
		return;
	periods = (g_pcm_publish_alsa + PERIOD_SIZE - 1U) / PERIOD_SIZE;
	drained = periods * PERIOD_SIZE - g_pcm_publish_alsa;
	drained_ns = drained * 1000000000ULL / DEFAULT_RATE;
	begin = at - start_ns > drained_ns ? at - drained_ns : start_ns;
	est = begin - start_ns;
	if (est < OUTPUT_START_MIN_NS)
		est = OUTPUT_START_MIN_NS;
	if (est > OUTPUT_START_MAX_NS)
		est = OUTPUT_START_MAX_NS;
	g_output_start_est_ns = est;
}

/* The dedicated AirPlay FIFO is never reclassified as generic media. */
static int discard_disconnected_media(struct source_bus *media)
{
	unsigned char input[4096];
	size_t drained = 0;

	media->received = 0;
	media->idle_periods = 0;
	for (;;) {
		ssize_t n = read(media->fd, input, sizeof(input));
		if (n > 0) {
			drained += (size_t)n;
			g_airplay_media_read_bytes += (uint64_t)n;
			if (drained > media->capacity * 4)
				return -1; /* fail closed if a producer never quiesces */
			continue;
		}
		if (n < 0 && errno == EINTR)
			continue;
		if (n == 0 || (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)))
			return 0;
		return -1;
	}
}

static int marker_token_valid(const char *text, size_t length)
{
	size_t i;

	if (length != AIRPLAY_TOKEN_LENGTH + 1 ||
	    text[AIRPLAY_TOKEN_LENGTH] != '\n')
		return 0;
	for (i = 0; i < AIRPLAY_TOKEN_LENGTH; ++i)
		if (!((text[i] >= '0' && text[i] <= '9') ||
		      (text[i] >= 'a' && text[i] <= 'f')))
			return 0;
	return 1;
}

static int same_marker(const struct airplay_marker *a,
		       const struct airplay_marker *b)
{
	/* The writer bumps the token for every new session, so it identifies a
	 * marker independently of the inode. */
	if (a->token[0] && b->token[0])
		return strcmp(a->token, b->token) == 0;
	return a->st.st_dev == b->st.st_dev && a->st.st_ino == b->st.st_ino &&
	       a->st.st_size == b->st.st_size &&
	       a->st.st_mtim.tv_sec == b->st.st_mtim.tv_sec &&
	       a->st.st_mtim.tv_nsec == b->st.st_mtim.tv_nsec &&
	       a->st.st_ctim.tv_sec == b->st.st_ctim.tv_sec &&
	       a->st.st_ctim.tv_nsec == b->st.st_ctim.tv_nsec;
}

static int airplay_marker_read(const char *root, struct airplay_marker *marker)
{
	char text[AIRPLAY_TOKEN_LENGTH + 1];
	char path[256];
	struct stat st;
	int fd, n;

	n = snprintf(path, sizeof(path), "%s/%s", root, AIRPLAY_ACTIVE_FILE);
	if (n <= 0 || n >= (int)sizeof(path))
		return 0;
	fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
	if (fd < 0)
		return 0;
	if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode)) {
		close(fd);
		return 0;
	}
	marker->st = st;
	marker->token[0] = '\0';
	if (st.st_size == (off_t)sizeof(text) &&
	    read(fd, text, sizeof(text)) == (ssize_t)sizeof(text) &&
	    marker_token_valid(text, sizeof(text))) {
		memcpy(marker->token, text, AIRPLAY_TOKEN_LENGTH);
		marker->token[AIRPLAY_TOKEN_LENGTH] = '\0';
	}
	close(fd);
	return 1;
}

/*
 * AirPlay session boundary (issue #356).  When the session marker disappears
 * or is replaced, audio the engine already committed for the ended session
 * (the ALSA ring, ~3000 frames) must not play after the boundary, or Stop ->
 * new song and Pause -> resume play a ~0.1 s tail of the old audio.  The
 * bridge's held bytes, the media FIFO and the engine's own AirPlay queue are
 * dropped by the reset/discard paths above; this is the remaining downstream
 * part: read_sources() notes the boundary and the playback loop, which owns
 * the PCM, stops (drops) and re-prepares it before the next period.
 *
 * Fencing: the drop runs between read_sources() and the next write, so it can
 * only remove periods written before the boundary was observed; a new
 * session's audio is read into the AirPlay queue by that same read_sources()
 * call and written afterwards.  A flush with an unchanged marker (skip, seek)
 * is not a boundary and keeps playing the ring out as before.  The drop is
 * skipped while any other bus or a Sendspin generation shares the ring, so
 * TTS, alarms and Sendspin are never cut.
 */
static int g_airplay_marker_valid;
static struct airplay_marker g_airplay_live_marker;
static int g_airplay_drop_pending;
static unsigned int g_airplay_drops, g_airplay_drops_shared;

static void note_airplay_boundary(int airplay,
				  const struct airplay_marker *marker)
{
	if (g_airplay_marker_valid &&
	    (!airplay || !same_marker(marker, &g_airplay_live_marker))) {
		g_airplay_marker_valid = 0;
		g_airplay_drop_pending = 1;
	}
	if (airplay && !g_airplay_marker_valid) {
		g_airplay_live_marker = *marker;
		g_airplay_marker_valid = 1;
	}
}

/* Drop what the ALSA ring still holds for an ended AirPlay session.  Called
 * by the playback loop right after read_sources().  No PCM (nothing queued),
 * or a ring shared with another bus, means there is nothing safe to drop. */
static void drop_airplay_downstream(struct pcm *pcm,
				    const struct source_bus *sources)
{
	unsigned int i;

	if (!g_airplay_drop_pending)
		return;
	g_airplay_drop_pending = 0;
	if (!pcm)
		return;
	for (i = 0; i < SOURCE_COUNT; ++i)
		if (i != SOURCE_AIRPLAY &&
		    (sources[i].idle_periods > 0 || sources[i].received > 0))
			goto shared;
	if (sendspin_live(&g_sendspin) || sendspin_held(&g_sendspin) ||
	    g_sendspin.have_generation)
		goto shared;
	if (pcm_stop(pcm) < 0 || pcm_prepare(pcm) < 0) {
		fprintf(stderr, "audio-engine: airplay session end: PCM drop failed: %s\n",
			pcm_get_error(pcm));
		return;
	}
	++g_airplay_drops;
	fprintf(stderr, "audio-engine: airplay session ended or replaced: "
		"ALSA ring dropped (%u drops)\n", g_airplay_drops);
	airplay_delay_publish(pcm, sources);
	return;
shared:
	++g_airplay_drops_shared;
}

/* Hooks hold the forwarding lock until this exact-token acknowledgement.
 * Drain queued periods and the dedicated FIFO before releasing the hook. */
static int service_airplay_reset(struct source_bus *ap, const char *root)
{
	char request[256], ack[256], temporary[256], token[33];
	struct stat st;
	int fd, n, i;
	if (snprintf(request, sizeof(request), "%s/%s", root, AIRPLAY_RESET_FILE) >= (int)sizeof(request) ||
	    snprintf(ack, sizeof(ack), "%s/%s", root, AIRPLAY_RESET_ACK_FILE) >= (int)sizeof(ack))
		return -1;
	fd = open(request, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return errno == ENOENT ? 0 : -1;
	if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_size != 33) {
		close(fd); return -1;
	}
	n = (int)read(fd, token, 33);
	close(fd);
	if (n != 33 || token[32] != '\n') return -1;
	for (i = 0; i < 32; ++i)
		if (!((token[i] >= '0' && token[i] <= '9') ||
		      (token[i] >= 'a' && token[i] <= 'f'))) return -1;
	/* An ack surviving an engine restart does not prove this process has
	 * drained its inherited FIFO. Only this process's completed reset does. */
	if (ap->airplay_reset_ready &&
	    !memcmp(ap->airplay_reset_token, token, sizeof(token))) return 0;
	ap->airplay_reset_ready = 0;
	ap->airplay_session_seen = 0;
	ap->airplay_admitted = 0;
	ap->airplay_last_gain = 0;
	ap->airplay_invalid_reads = 0;
	if (discard_disconnected_media(ap) < 0) return -1;
	ap->airplay_idle_drained = 1;
	if (snprintf(temporary, sizeof(temporary), "%s.tmp.XXXXXX", ack) >= (int)sizeof(temporary)) return -1;
	fd = mkstemp(temporary);
	if (fd < 0) return -1;
	if (fchmod(fd, 0640) < 0 || write(fd, token, 33) != 33) {
		close(fd); unlink(temporary); return -1;
	}
	if (close(fd) < 0) { unlink(temporary); return -1; }
	if (rename(temporary, ack) < 0) { unlink(temporary); return -1; }
	memcpy(ap->airplay_reset_token, token, sizeof(token));
	ap->airplay_reset_ready = 1;
	ap->airplay_reset_pending = 1;
	return 0;
}

static int read_sources(struct source_bus *sources, const char *root)
{
	const size_t period_bytes = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t);
	struct source_bus *ap = &sources[SOURCE_AIRPLAY];
	struct airplay_marker marker;
	int airplay;
	int phone;
	unsigned int i;
	int received_any = 0;

	/* Bounded cadence: service the non-blocking framed sink and refresh the
	 * live generation identity before reading the legacy FIFOs. */
	sendspin_service(&g_sendspin);
	sendspin_sync_identity(&g_sendspin);

	if (service_airplay_reset(ap, root) < 0)
		ap->airplay_reset_ready = 0; /* fail only AirPlay, not priority buses */
	airplay = ap->airplay_reset_ready && airplay_marker_read(root, &marker);
	if (airplay && (!ap->airplay_session_seen ||
	                !same_marker(&marker, &ap->airplay_marker)) &&
	    !ap->airplay_reset_pending)
		airplay = 0; /* replacement without a reset is not a generation */
	note_airplay_boundary(airplay, &marker);

	if (!airplay || !ap->airplay_session_seen ||
	    !same_marker(&marker, &ap->airplay_marker)) {
		/* A completed reset is the authority to retain first PCM. */
		int discard = !airplay || !ap->airplay_reset_ready;
		/* Reset already drained queued predecessor bytes before ack. A
		 * replacement without an ack is refused above; do not drop B's
		 * first queued period merely because idle was never observed. */
		ap->airplay_session_seen = airplay;
		ap->airplay_admitted = 0;
		ap->airplay_last_gain = 0;
		ap->airplay_invalid_reads = 0;
		if (airplay) {
			ap->airplay_marker = marker;
			ap->airplay_reset_pending = 0;
		}
		if (discard && discard_disconnected_media(ap) < 0)
			return -1;
		ap->airplay_idle_drained = !airplay;
	}
	phone = airplay ? airplay_volume_to_mixer(root) : -1;
	if (phone >= 0) {
		ap->airplay_admitted = 1;
		ap->airplay_last_gain = airplay_media_gain(phone);
		ap->airplay_invalid_reads = 0;
	} else if (ap->airplay_admitted &&
		   ++ap->airplay_invalid_reads > AIRPLAY_ACK_GRACE_READS) {
		/* A stalled/rejected replacement cannot keep playing at a stale gain. */
		ap->airplay_last_gain = 0;
	}

	for (i = 0; i < SOURCE_COUNT; ++i) {
		unsigned char *cursor = (unsigned char *)sources[i].samples;
		size_t new_bytes = 0;
		if (i == SOURCE_AIRPLAY && !airplay)
			continue;

		while (sources[i].received < sources[i].capacity) {
			size_t read_bytes = sources[i].capacity - sources[i].received;
			unsigned char input[4096];
			ssize_t n;
			size_t appended;

			if (read_bytes > sizeof(input))
				read_bytes = sizeof(input);
			n = read(sources[i].fd, input, read_bytes);

			if (n > 0) {
				if (i == SOURCE_AIRPLAY)
					g_airplay_media_read_bytes += (uint64_t)n;
				appended = le_audio_period_buffer_append(
					cursor, &sources[i].received, sources[i].capacity,
					input, (size_t)n);
				if (appended != (size_t)n)
					return -1;
				new_bytes += appended;
				received_any = 1;
				continue;
			}
			if (n < 0 && errno == EINTR)
				continue;
			if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
				break;
			if (n == 0)
				break;
			return -1;
		}
		if (new_bytes > 0)
			sources[i].idle_periods = SOURCE_IDLE_PERIODS;
		else if (sources[i].idle_periods > 0)
			--sources[i].idle_periods;

		/* A producer that stopped below one complete period cannot leave a
		 * stale partial frame prefix to be joined to the next stream. */
		if (sources[i].idle_periods == 0 &&
		    sources[i].received < period_bytes)
			sources[i].received = 0;
	}
	/* Admit once: only the first matching callback/ack holds AirPlay PCM.
	 * Replacement callbacks keep the previous gain until their ack arrives. */
	ap->airplay_volume_missing = airplay && !ap->airplay_admitted;
	ap->gain_q15 = ap->airplay_last_gain;
	sources[SOURCE_MEDIA].gain_q15 = read_media_gain(root);
	apply_reply_volume(root);
	apply_duck_settings(root);
	return received_any;
}

static int sources_active(const struct source_bus *sources)
{
	unsigned int i;

	if (sendspin_live(&g_sendspin) || sendspin_held(&g_sendspin))
		return 1;
	for (i = 0; i < SOURCE_COUNT; ++i)
		if (sources[i].idle_periods > 0 ||
		    sources[i].received >= PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t))
			return 1;
	return 0;
}

static int source_period_ready(const struct source_bus *source)
{
	const size_t period_bytes = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t);

	return le_audio_period_buffer_ready(source->received, period_bytes);
}

static int period_ready(const struct source_bus *sources)
{
	unsigned int i;

	/* A live Sendspin generation paces PCM periods even when no legacy FIFO
	 * has a complete period, so priming/underrun silence reaches the SDK;
	 * the post-generation hold keeps pacing silence so a seek or resume
	 * reuses the running output. */
	if (sendspin_live(&g_sendspin) || sendspin_held(&g_sendspin))
		return 1;
	for (i = 0; i < SOURCE_COUNT; ++i)
		if (source_period_ready(&sources[i]))
			return 1;
	return 0;
}

static int read_or_retain_sources(struct source_bus *sources,
				       const char *root)
{
	int received = read_sources(sources, root);

	if (received < 0)
		return -1;
	return received > 0 || period_ready(sources) ? 1 : 0;
}

static int wait_for_period(struct source_bus *sources, const char *root)
{
	if (read_sources(sources, root) < 0)
		return -1;
	while (!stopping && !period_ready(sources)) {
		if (!sources_active(sources))
			return 0;
		airplay_delay_publish(NULL, sources);
		if (poll_sources(sources, 20) < 0)
			return -1;
		if (read_sources(sources, root) < 0)
			return -1;
	}
	return period_ready(sources) ? 1 : 0;
}

static void consume_period(struct source_bus *sources)
{
	const size_t period_bytes = PERIOD_SIZE * INPUT_CHANNELS * sizeof(int16_t);
	unsigned int i;

	for (i = 0; i < SOURCE_COUNT; ++i) {
		if (i == SOURCE_AIRPLAY && sources[i].airplay_volume_missing)
			continue;
		le_audio_period_buffer_consume(
			(unsigned char *)sources[i].samples, &sources[i].received,
			period_bytes);
	}
}

static unsigned int ready_activity_mask(const struct source_bus *sources)
{
	unsigned int mask = 0;

	if (source_period_ready(&sources[SOURCE_MEDIA]))
		mask |= PLAYBACK_BUS_MEDIA;
	if (source_period_ready(&sources[SOURCE_AIRPLAY]) &&
	    !sources[SOURCE_AIRPLAY].airplay_volume_missing)
		mask |= PLAYBACK_BUS_MEDIA;
	if (sendspin_media_active())
		mask |= PLAYBACK_BUS_MEDIA;
	if (source_period_ready(&sources[SOURCE_SYSTEM]))
		mask |= PLAYBACK_BUS_SYSTEM;
	if (source_period_ready(&sources[SOURCE_ANNOUNCEMENT]))
		mask |= PLAYBACK_BUS_ANNOUNCEMENT;
	if (source_period_ready(&sources[SOURCE_ALARM]))
		mask |= PLAYBACK_BUS_ALARM;
	return mask;
}

/*
 * Music AVL state (music_avl.h).  The boost is measured and smoothed once per
 * period, then ramped across the period's frames and applied to the media
 * buses only; system, announcement and alarm audio are never levelled.
 * avl_enabled is a build/test switch; the runtime file
 * <bus-root>/avl.disabled turns the leveler off live (RAM, for A/B listening).
 */
static int logical_master_raw(int percent);
static struct music_avl music_avl_state;
static int avl_enabled = 1;
static int avl_runtime_off;
static int avl_master_percent;
static char avl_disable_path[256];
static float avl_gain = 1.0f;
static int32_t avl_frame_q15 = 32768;

static int media_bus_audible(const struct source_bus *sources, unsigned int source)
{
	return source_period_ready(&sources[source]) &&
	       !(source == SOURCE_AIRPLAY &&
		 sources[source].airplay_volume_missing);
}

/* Returns the linear AVL gain for the end of this period. */
static float music_avl_period_gain(const struct source_bus *sources)
{
	double sum = 0.0;
	unsigned int frames = 0;
	size_t frame;
	int off;

	off = !avl_enabled ||
	      (avl_disable_path[0] && access(avl_disable_path, F_OK) == 0);
	if (off != avl_runtime_off) {
		avl_runtime_off = off;
		fprintf(stderr, "audio-engine: music AVL %s\n", off ? "off" : "on");
	}
	if (off) {
		music_avl_init(&music_avl_state);
		return 1.0f;
	}
	if (!media_bus_audible(sources, SOURCE_MEDIA) &&
	    !media_bus_audible(sources, SOURCE_AIRPLAY))
		return powf(10.0f, music_avl_state.gain_db / 20.0f); /* hold */
	for (frame = 0; frame < PERIOD_SIZE; ++frame) {
		int64_t mono = 0;
		unsigned int source;

		for (source = 0; source < SOURCE_COUNT; ++source) {
			int32_t sample;

			if ((source != SOURCE_MEDIA && source != SOURCE_AIRPLAY) ||
			    !media_bus_audible(sources, source))
				continue;
			sample = ((int32_t)sources[source].samples[frame * INPUT_CHANNELS] +
				  (int32_t)sources[source].samples[frame * INPUT_CHANNELS + 1]) / 2;
			mono += ((int64_t)sample * sources[source].gain_q15) >> 15;
		}
		sum += (double)mono * (double)mono;
		++frames;
	}
	{
		/* Measure after the master volume, as the stock AVL does; cap the
		 * boost at the headroom up to the volume-100 level. */
		float master_db = avl_master_percent > 0 ?
			((float)logical_master_raw(avl_master_percent) - 127.0f) / 2.0f :
			MUSIC_AVL_SILENCE_DB;
		float top_db = ((float)logical_master_raw(100) - 127.0f) / 2.0f;
		float cap = music_avl_max_gain_db(avl_master_percent);

		if (cap > top_db - master_db)
			cap = top_db - master_db;
		if (cap < 0.0f)
			cap = 0.0f;
		return music_avl_update(&music_avl_state,
			music_avl_level_db(sum, frames) + master_db, cap,
			(float)PERIOD_SIZE / (float)DEFAULT_RATE);
	}
}

static int32_t mix_sources_frame(const struct source_bus *sources,
				 const int16_t *sendspin,
				 size_t sendspin_frames, size_t frame)
{
    int higher_priority =
        source_period_ready(&sources[SOURCE_SYSTEM]) ||
        source_period_ready(&sources[SOURCE_ANNOUNCEMENT]) ||
        source_period_ready(&sources[SOURCE_ALARM]) ||
        media_duck_hold;
    int alarm_active = source_period_ready(&sources[SOURCE_ALARM]);
    int32_t mixed = 0;
    unsigned int source;

    for (source = 0; source < SOURCE_COUNT; ++source) {
        int32_t mono;
        int32_t gain;

		if (!source_period_ready(&sources[source]) ||
		    (source == SOURCE_AIRPLAY &&
		     sources[source].airplay_volume_missing) ||
		    (reply_target_q15 >= 0 && reply_bus(source)))
			continue;
		mono = (int32_t)sources[source].samples[
			frame * INPUT_CHANNELS] +
		       (int32_t)sources[source].samples[
				frame * INPUT_CHANNELS + 1];
		mono /= 2;
		gain = sources[source].gain_q15;
		if (source == SOURCE_MEDIA || source == SOURCE_AIRPLAY)
			gain = (int32_t)(((int64_t)gain * avl_frame_q15) >> 15);
		if ((source == SOURCE_MEDIA || source == SOURCE_AIRPLAY) && alarm_active)
			gain = 0;
		else if ((source == SOURCE_MEDIA || source == SOURCE_AIRPLAY) &&
			 higher_priority)
			gain = media_duck_gain(gain);
		mixed += (int32_t)(((int64_t)mono * gain) >> 15);
	}
	/*
	 * Sendspin is a media-class source: ducked under, and muted for, a
	 * higher-priority bus, but still consumed.  The SDK owns its own level;
	 * only the shared master/DSP/duck apply here.  It is deliberately not
	 * music-AVL levelled or measured: per-device levelling would change the
	 * relative loudness of grouped rooms that the server keeps in step.
	 */
	if (sendspin && frame < sendspin_frames) {
		int32_t mono = ((int32_t)sendspin[frame * OUTPUT_CHANNELS] +
				(int32_t)sendspin[frame * OUTPUT_CHANNELS + 1]) / 2;
		int32_t gain = 32768;

		if (alarm_active)
			gain = 0;
		else if (higher_priority)
			gain = media_duck_gain(gain);
		mixed += (int32_t)(((int64_t)mono * gain) >> 15);
	}
	return mixed;
}

/* The reply buses alone, at unity, while a separate reply level is set. */
static int32_t mix_reply_frame(const struct source_bus *sources, size_t frame)
{
	int32_t mixed = 0;
	unsigned int source;

	for (source = 0; source < SOURCE_COUNT; ++source) {
		int32_t mono;

		if (!reply_bus(source) || !source_period_ready(&sources[source]))
			continue;
		mono = ((int32_t)sources[source].samples[frame * INPUT_CHANNELS] +
			(int32_t)sources[source].samples[frame * INPUT_CHANNELS + 1]) / 2;
		mixed += (int32_t)(((int64_t)mono * sources[source].gain_q15) >> 15);
	}
	return mixed;
}

/*
 * Speaker chain selection.  The Radar EQ/MBCL tuning is for Radar's woofer
 * and codec crossover; the Echo Dot (biscuit) has one small driver and its own
 * stock loudness EQ and MBCL, reproduced in biscuit_speaker_dsp.h.  The policy
 * comes from /etc/libreecho/audio-profile, read once (the first existing file
 * wins).  The profile must be complete and valid or it is rejected whole and
 * Radar defaults stay.  Images that predate the profile fall back to the
 * exact target_id=biscuit identity for the chain and flat codec only.
 */
static struct biscuit_dsp biscuit_storage;
static struct biscuit_dsp *biscuit_chain;
#ifdef LIBREECHO_TARGET_LIDAR
/* Lidar speaker EQ + MBCL; used whenever speaker_profile.lidar_chain is set. */
static struct lidar_dsp lidar_storage;
#endif

static int read_small_file(const char *path, char *text, size_t size)
{
	int fd, n;

	fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return errno == ENOENT || errno == ENOTDIR ? -1 : 0;
	n = (int)read(fd, text, size - 1);
	close(fd);
	if (n <= 0 || (size_t)n >= size - 1)
		return 0;
	text[n] = '\0';
	return 1;
}

static int image_target_is_biscuit(const char *path)
{
	char text[512], *line, *save = NULL;
	int matches = 0, biscuit = 0, rc = read_small_file(path, text, sizeof(text));

	if (rc <= 0)
		return rc;
	for (line = strtok_r(text, "\n", &save); line;
	     line = strtok_r(NULL, "\n", &save)) {
		if (strncmp(line, "target_id=", 10) != 0)
			continue;
		++matches;
		biscuit = strcmp(line + 10, "biscuit") == 0;
	}
	return matches == 1 && biscuit;
}

static int parse_db(const char *text, float low, float high, float *out)
{
	char *end;
	double value;

	errno = 0;
	value = strtod(text, &end);
	if (errno || end == text || *end || !(value >= low && value <= high))
		return -1;
	*out = (float)value;
	return 0;
}

#ifdef LIBREECHO_TARGET_LIDAR
static int parse_uint(const char *text, unsigned long max, unsigned long *out)
{
	char *end;
	unsigned long value;

	errno = 0;
	value = strtoul(text, &end, 10);
	if (errno || end == text || *end || value > max)
		return -1;
	*out = value;
	return 0;
}

/* Control names, route values and templates are data from the image build,
 * not free text.  Bound them so a malformed profile cannot fill the fixed
 * line buffer or smuggle a second record into one line. */
static int profile_text(const char *text, size_t max)
{
	size_t length = 0;

	for (; text[length]; ++length) {
		unsigned char character = (unsigned char)text[length];

		if (character < 0x20 || character > 0x7e || length >= max)
			return 0;
	}
	return length != 0;
}

/* A capture control template substitutes one ADC name for exactly one %s;
 * any other '%' would make the consumer's formatting ambiguous. */
static int profile_template(const char *text)
{
	const char *placeholder = strstr(text, "%s");

	if (!placeholder || strchr(text, '%') != placeholder ||
	    strstr(placeholder + 2, "%"))
		return 0;
	return profile_text(text, 96);
}

static int profile_adcs(const char *text)
{
	char copy[97], *tokens[16], *token, *save = NULL;
	size_t length = strlen(text);
	int count = 0, first, second;

	if (!length || length >= sizeof(copy))
		return 0;
	memcpy(copy, text, length + 1);
	for (token = strtok_r(copy, ",", &save); token;
	     token = strtok_r(NULL, ",", &save)) {
		const char *digits = token + 3;

		if (strncmp(token, "ADC", 3) || !*digits || count >= 16)
			return 0;
		for (; *digits; ++digits)
			if (*digits < '0' || *digits > '9')
				return 0;
		tokens[count++] = token;
	}
	if (!count)
		return 0;
	for (first = 0; first < count; ++first)
		for (second = first + 1; second < count; ++second)
			if (!strcmp(tokens[first], tokens[second]))
				return 0;
	return 1;
}
#endif

/* Returns 1 parsed, -1 missing, 0 present but rejected. */
static int load_audio_profile(const char *path, struct speaker_profile *out)
{
#ifdef LIBREECHO_TARGET_LIDAR
	enum {
		K_SCHEMA, K_TARGET, K_CHAIN, K_CODEC, K_GAIN, K_PRE, K_BASS,
		K_LO_GAIN, K_PLAY_CARD, K_PLAY_DEV, K_PLAY_RATE, K_PLAY_CH,
		K_PLAY_FMT, K_CAP_CARD, K_CAP_DEV, K_CAP_RATE, K_CAP_CH,
		K_CAP_FMT, K_CAP_ROLES, K_CAP_CHAIN, K_AEC_SOURCE, K_AEC_CARD,
		K_AEC_DEV, K_AEC_RATE, K_AEC_CH, K_AEC_FMT, K_AEC_ROLES,
		K_DEFAULT_VOLUME, K_CHIRP_AMPLITUDE,
		K_OUTPUT_ROUTE_CONTROL, K_OUTPUT_ROUTE_VALUE,
		K_OUTPUT_ROUTE_DISABLED_VALUE, K_PLAYBACK_SWITCH_CONTROL,
		K_OUTPUT_MIXER_LEFT, K_OUTPUT_MIXER_RIGHT,
		K_CAPTURE_ADCS, K_CAPTURE_LEFT_SWITCH_TEMPLATE,
		K_CAPTURE_RIGHT_SWITCH_TEMPLATE, K_CAPTURE_MUTE_SWITCH_TEMPLATE,
		K_CAPTURE_VOLUME_TEMPLATE,
		K_N
	};
	/* The original seven keys are required; the layout keys are optional
	 * and default to the MT8163 PCM. Capture keys are validated here so a
	 * renderer bug is caught once, even though playback ignores them.
	 * The newer data-only keys are optional too: a profile built before
	 * they existed keeps the engine's current Lidar behaviour. */
	static const char *const keys[K_N] = {
		"schema", "target_id", "speaker_chain", "codec_profile",
		"hp_driver_gain", "pre_gain_db", "bass_makeup_db",
		"lo_driver_gain",
		"playback_card", "playback_device", "playback_rate",
		"playback_channels", "playback_format",
		"capture_card", "capture_device", "capture_rate",
		"capture_channels", "capture_format", "capture_roles",
		"capture_chain", "aec_source", "aec_card", "aec_device",
		"aec_rate", "aec_channels", "aec_format", "aec_roles",
		"default_volume", "chirp_amplitude",
		"output_route_control", "output_route_value",
		"output_route_disabled_value", "playback_switch_control",
		"output_mixer_left", "output_mixer_right",
		"capture_adcs", "capture_left_switch_template",
		"capture_right_switch_template", "capture_mute_switch_template",
		"capture_volume_template",
	};
	enum { K_REQUIRED = K_LO_GAIN };
	char text[2048], *line, *save = NULL;
#else
	enum { K_SCHEMA, K_TARGET, K_CHAIN, K_CODEC, K_GAIN, K_PRE, K_BASS, K_N };
	static const char *const keys[K_N] = {
		"schema", "target_id", "speaker_chain", "codec_profile",
		"hp_driver_gain", "pre_gain_db", "bass_makeup_db",
	};
	char text[1024], *line, *save = NULL;
#endif
	int seen[K_N] = { 0 }, k, rc = read_small_file(path, text, sizeof(text));
	struct speaker_profile p = speaker_profile;
	float pre_db = 0.0f;

	if (rc <= 0)
		return rc;
	for (line = strtok_r(text, "\n", &save); line;
	     line = strtok_r(NULL, "\n", &save)) {
		char *value = strchr(line, '=');
		char *end;
		long gain;

		if (!value)
			return 0;
		*value++ = '\0';
		for (k = 0; k < K_N && strcmp(line, keys[k]); ++k)
			;
		if (k == K_N || seen[k]++)
			return 0;
		switch (k) {
		case K_SCHEMA:
			if (strcmp(value, "1"))
				return 0;
			break;
		case K_TARGET:
			if (!*value)
				return 0;
			break;
		case K_CHAIN:
#ifdef LIBREECHO_TARGET_LIDAR
			if (!strcmp(value, "biscuit")) {
				p.biscuit_chain = 1;
				p.lidar_chain = 0;
			} else if (!strcmp(value, "radar_puffin")) {
				p.biscuit_chain = 0;
				p.lidar_chain = 0;
			} else if (!strcmp(value, "lidar")) {
				p.biscuit_chain = 0;
				p.lidar_chain = 1;
				p.codec_flat = 1;
			} else {
				return 0;
			}
#else
			if (!strcmp(value, "biscuit"))
				p.biscuit_chain = 1;
			else if (!strcmp(value, "radar_puffin"))
				p.biscuit_chain = 0;
			else
				return 0;
#endif
			break;
		case K_CODEC:
			if (!strcmp(value, "Flat"))
				p.codec_flat = 1;
			else if (!strcmp(value, "Radar"))
				p.codec_flat = 0;
			else
				return 0;
			break;
		case K_GAIN:
			errno = 0;
			gain = strtol(value, &end, 10);
			if (errno || end == value || *end || gain < 0 || gain > 35)
				return 0;
			p.hp_driver_gain = (int)gain;
			break;
		case K_PRE:
			if (parse_db(value, 0.0f, 12.0f, &pre_db))
				return 0;
			break;
		case K_BASS:
			if (parse_db(value, 0.0f, 6.0f, &p.bass_makeup_db))
				return 0;
			break;
#ifdef LIBREECHO_TARGET_LIDAR
		case K_LO_GAIN:
			errno = 0;
			gain = strtol(value, &end, 10);
			if (errno || end == value || *end || gain < 0 || gain > 35)
				return 0;
			p.lo_driver_gain = (int)gain;
			break;
		case K_PLAY_CARD:
		case K_PLAY_DEV:
		case K_CAP_CARD:
		case K_CAP_DEV:
		case K_AEC_CARD:
		case K_AEC_DEV: {
			unsigned long number;

			if (parse_uint(value, 31, &number))
				return 0;
			if (k == K_PLAY_CARD)
				p.playback_card = (int)number;
			else if (k == K_PLAY_DEV)
				p.playback_device = (int)number;
			break;
		}
		case K_PLAY_RATE:
		case K_CAP_RATE:
		case K_AEC_RATE: {
			unsigned long number;

			if (parse_uint(value, 192000, &number) ||
			    (number != 8000 && number != 16000 && number != 44100 &&
			     number != 48000 && number != 96000 && number != 192000))
				return 0;
			if (k == K_PLAY_RATE)
				p.playback_rate = (unsigned int)number;
			break;
		}
		case K_PLAY_CH:
		case K_CAP_CH:
		case K_AEC_CH: {
			unsigned long number;

			if (parse_uint(value, 8, &number) || number < 1)
				return 0;
			if (k == K_PLAY_CH)
				p.playback_channels = (unsigned int)number;
			break;
		}
		case K_PLAY_FMT:
		case K_CAP_FMT:
		case K_AEC_FMT: {
			int format;

			if (!strcmp(value, "s16_le"))
				format = 0;
			else if (!strcmp(value, "s24_3le"))
				format = 1;
			else if (!strcmp(value, "s32_le"))
				format = 2;
			else
				return 0;
			if (k == K_PLAY_FMT)
				p.playback_format = format;
			break;
		}
		case K_CAP_ROLES:
		case K_CAP_CHAIN:
		case K_AEC_SOURCE:
		case K_AEC_ROLES:
			/* Mic-side policy; micd consumes it, the engine only checks
			 * that the renderer emitted a value. */
			if (!*value)
				return 0;
			break;
		case K_DEFAULT_VOLUME: {
			unsigned long volume;

			if (parse_uint(value, 100, &volume))
				return 0;
			break;
		}
		case K_CHIRP_AMPLITUDE: {
			float amplitude;

			/* A linear peak sample value, not dB; parse_db is the
			 * bounded strtod shared with the gain keys. */
			if (parse_db(value, 0.0f, 32768.0f, &amplitude))
				return 0;
			break;
		}
		case K_OUTPUT_ROUTE_CONTROL:
		case K_OUTPUT_ROUTE_VALUE:
		case K_OUTPUT_ROUTE_DISABLED_VALUE:
		case K_PLAYBACK_SWITCH_CONTROL:
		case K_OUTPUT_MIXER_LEFT:
		case K_OUTPUT_MIXER_RIGHT:
			/* Data-only policy for the UI: validated, not applied here. */
			if (!profile_text(value, 96))
				return 0;
			break;
		case K_CAPTURE_ADCS:
			if (!profile_adcs(value))
				return 0;
			break;
		case K_CAPTURE_LEFT_SWITCH_TEMPLATE:
		case K_CAPTURE_RIGHT_SWITCH_TEMPLATE:
		case K_CAPTURE_MUTE_SWITCH_TEMPLATE:
		case K_CAPTURE_VOLUME_TEMPLATE:
			if (!profile_template(value))
				return 0;
			break;
#endif
		}
	}
#ifdef LIBREECHO_TARGET_LIDAR
	for (k = 0; k < K_REQUIRED; ++k)
#else
	for (k = 0; k < K_N; ++k)
#endif
		if (!seen[k])
			return 0;
	/* Digital gains belong to the biscuit chain; Radar's chain is fixed. */
	if (!p.biscuit_chain && (pre_db != 0.0f || p.bass_makeup_db != 0.0f))
		return 0;
	p.pre_gain = powf(10.0f, pre_db / 20.0f);
	*out = p;
	return 1;
}

static void select_speaker_profile(void)
{
	int rc = load_audio_profile(AUDIO_PROFILE_FILE, &speaker_profile);

	if (rc < 0)
		rc = load_audio_profile(AUDIO_PROFILE_FILE_HOST, &speaker_profile);
	if (rc == 0)
		fprintf(stderr, "audio-engine: audio profile rejected; "
			"using radar-puffin defaults\n");
	if (rc < 0) {
		int target = image_target_is_biscuit(IMAGE_TARGET_FILE);

		if (target < 0)
			target = image_target_is_biscuit(IMAGE_TARGET_FILE_HOST);
		if (target > 0) {
			speaker_profile.biscuit_chain = 1;
			speaker_profile.codec_flat = 1;
		}
	}
	if (speaker_profile.biscuit_chain)
		biscuit_chain = &biscuit_storage;
}

/*
 * Owner settings files.  Both are read at playback start and watched while
 * playing: every OWNER_SETTINGS_POLL_PERIODS periods (12 x 2048 frames, about
 * 0.5 s) the engine stats them, and re-reads only a file whose stat changed.
 * A changed setting is crossfaded in over one period by the chains.
 * owner_settings.reads counts file reads (host tests check it stays put).
 */
#define OWNER_SETTINGS_POLL_PERIODS 12U

struct owner_file_key {
	int present;
	dev_t dev;
	ino_t ino;
	off_t size;
	struct timespec mtime, ctime;
};

static struct {
	unsigned int periods;
	struct owner_file_key tone, boost;
	unsigned long reads;
} owner_settings;

static void owner_file_key_get(const char *root, const char *name,
			       struct owner_file_key *key)
{
	char path[256];
	struct stat st;
	int n;

	memset(key, 0, sizeof(*key));
	n = snprintf(path, sizeof(path), "%s/%s", root, name);
	if (n < 0 || n >= (int)sizeof(path) || lstat(path, &st) != 0)
		return;
	key->present = 1;
	key->dev = st.st_dev;
	key->ino = st.st_ino;
	key->size = st.st_size;
	key->mtime = st.st_mtim;
	key->ctime = st.st_ctim;
}

static int owner_file_key_same(const struct owner_file_key *a,
			       const struct owner_file_key *b)
{
	if (!a->present || !b->present)
		return a->present == b->present;
	return a->dev == b->dev && a->ino == b->ino && a->size == b->size &&
	       a->mtime.tv_sec == b->mtime.tv_sec &&
	       a->mtime.tv_nsec == b->mtime.tv_nsec &&
	       a->ctime.tv_sec == b->ctime.tv_sec &&
	       a->ctime.tv_nsec == b->ctime.tv_nsec;
}

/*
 * Owner equaliser from <root>/tone.conf (schema 1 or 2, speaker_tone.h).  A
 * missing or rejected file is flat, which is the stock sound.  The bands sit
 * on the mono bus before the chain's protection, so they cannot bypass MBCL.
 */
static void load_owner_tone(const char *root, struct speaker_tone *out)
{
	char path[256], text[192];
	int n, rc;

	speaker_tone_flat(out);
	n = snprintf(path, sizeof(path), "%s/%s", root, TONE_SETTINGS_FILE);
	if (n < 0 || n >= (int)sizeof(path))
		return;
	++owner_settings.reads;
	rc = read_small_file(path, text, sizeof(text));
	if (rc < 0)
		return;
	if (rc == 0 || !speaker_tone_parse(text, out)) {
		fprintf(stderr, "audio-engine: tone settings rejected; using flat\n");
		speaker_tone_flat(out);
	}
}

/*
 * Owner gain boost from <root>/boost.conf.  A missing or rejected file is
 * 0 dB, which is the stock sound.  The makeup is applied ahead of the chain's
 * protection, so it cannot bypass it.
 */
static void load_owner_boost(const char *root, float *out_db)
{
	char path[256], text[128];
	int n, rc;

	*out_db = 0.0f;
	n = snprintf(path, sizeof(path), "%s/%s", root, BOOST_SETTINGS_FILE);
	if (n < 0 || n >= (int)sizeof(path))
		return;
	++owner_settings.reads;
	rc = read_small_file(path, text, sizeof(text));
	if (rc < 0)
		return;
	if (rc == 0 || !speaker_boost_parse(text, out_db)) {
		fprintf(stderr, "audio-engine: boost settings rejected; using 0 dB\n");
		*out_db = 0.0f;
	}
}

static void log_owner_tone(const struct speaker_tone *t, const char *when)
{
	fprintf(stderr, "audio-engine: owner tone%s bass %+.1f low-mid %+.1f "
		"high-mid %+.1f treble %+.1f dB\n", when, (double)t->bass_db,
		(double)t->low_mid_db, (double)t->high_mid_db, (double)t->treble_db);
}

/* Playback start: read both files and apply them at once (no history yet). */
static void apply_owner_settings(const char *root, struct speaker_dsp *speaker)
{
	struct speaker_tone tone;
	float boost_db;

	/* Stat before reading: a write racing the read is seen by the next poll. */
	owner_file_key_get(root, TONE_SETTINGS_FILE, &owner_settings.tone);
	owner_file_key_get(root, BOOST_SETTINGS_FILE, &owner_settings.boost);
	owner_settings.periods = 0;
	load_owner_tone(root, &tone);
	load_owner_boost(root, &boost_db);
	speaker_dsp_set_tone(speaker, tone.bass_db, tone.low_mid_db,
			     tone.high_mid_db, tone.treble_db);
	speaker_dsp_set_boost(speaker, boost_db);
	if (biscuit_chain) {
		biscuit_dsp_set_tone(biscuit_chain, tone.bass_db, tone.low_mid_db,
				     tone.high_mid_db, tone.treble_db);
		biscuit_dsp_set_boost(biscuit_chain, boost_db);
	}
	if (!speaker_tone_is_flat(&tone))
		log_owner_tone(&tone, "");
	if (boost_db != 0.0f)
		fprintf(stderr, "audio-engine: owner boost %+.1f dB\n", (double)boost_db);
}

/*
 * While playing, once per period: every OWNER_SETTINGS_POLL_PERIODS periods
 * stat both files and re-read only a changed one.  The chains crossfade the
 * new equaliser and ramp the new boost over one period.  A file removed after
 * a change is flat / 0 dB.  Returns 1 when a setting was re-read.
 */
static int poll_owner_settings(const char *root, struct speaker_dsp *speaker)
{
	struct owner_file_key key;
	int reread = 0;

	if (++owner_settings.periods < OWNER_SETTINGS_POLL_PERIODS)
		return 0;
	owner_settings.periods = 0;
	owner_file_key_get(root, TONE_SETTINGS_FILE, &key);
	if (!owner_file_key_same(&key, &owner_settings.tone)) {
		struct speaker_tone tone;

		owner_settings.tone = key;
		load_owner_tone(root, &tone);
		speaker_dsp_fade_tone(speaker, tone.bass_db, tone.low_mid_db,
				      tone.high_mid_db, tone.treble_db);
		if (biscuit_chain)
			biscuit_dsp_fade_tone(biscuit_chain, tone.bass_db,
					      tone.low_mid_db, tone.high_mid_db,
					      tone.treble_db);
		log_owner_tone(&tone, " changed:");
		reread = 1;
	}
	owner_file_key_get(root, BOOST_SETTINGS_FILE, &key);
	if (!owner_file_key_same(&key, &owner_settings.boost)) {
		float boost_db;

		owner_settings.boost = key;
		load_owner_boost(root, &boost_db);
		speaker_dsp_fade_boost(speaker, boost_db);
		if (biscuit_chain)
			biscuit_dsp_fade_boost(biscuit_chain, boost_db);
		fprintf(stderr, "audio-engine: owner boost changed: %+.1f dB\n",
			(double)boost_db);
		reread = 1;
	}
	return reread;
}

/*
 * Wide output state.  With a 24-bit-capable kernel the PCM is S32_LE and the
 * chain stays in float from the master gain to the DAC: 16-bit volume
 * arithmetic otherwise drops one bit per 6 dB of attenuation.  The int16
 * period is still produced for the AEC reference and the visualizer.
 * wide_supported: -1 unknown, 0 kernel refused S32_LE (S16 fallback), 1 ok.
 * wide_output: the open PCM is S32_LE, so write_period sends wide_samples.
 */
static int wide_output;
static int wide_supported = -1;
static int32_t wide_samples[PERIOD_SIZE * OUTPUT_CHANNELS];

#ifdef LE_ENGINE_LATENCY_TRACE
/* Pre-DSP mix of the period being rendered: the trace times source frames,
 * so speaker-chain delay (the Dot limiter look-ahead) is part of the
 * measurement. */
static int32_t trace_input[PERIOD_SIZE];
#endif

static int32_t wide_from_s16_units(float y)
{
	if (y > 32767.0f)
		y = 32767.0f;
	else if (y < -32767.0f)
		y = -32767.0f;
	/* 24 significant bits; the DL1 MSB-aligned fetch ignores the low byte. */
	return (int32_t)lrintf(y * 256.0f) * 256;
}

static int16_t biscuit_render_s16(struct biscuit_dsp *dsp, int32_t mixed)
{
	/* The Dot chain has no OutputTrim; its own full-band limiter already
	 * holds -0.1 dBFS, so only the S16 conversion guard remains.  The
	 * profile pre-gain lifts the shared -12 dB volume cap for this chain
	 * only, ahead of that limiter. */
	float y = biscuit_dsp_process(dsp, (float)mixed * speaker_profile.pre_gain);

	if (y > 32767.0f)
		y = 32767.0f;
	else if (y < -32767.0f)
		y = -32767.0f;
	return (int16_t)lrintf(y);
}

static void render_period(struct source_bus *sources,
			  const int16_t *sendspin, size_t sendspin_frames,
			  int16_t *output,
			  struct puffin_dynamics *dynamics,
			  struct speaker_dsp *speaker,
			  int32_t target_master_q15, int32_t *current_master_q15)
{
	size_t frame;
	float avl_start = avl_gain, avl_end = music_avl_period_gain(sources);
	int reply_separate = reply_target_q15 >= 0;

	avl_gain = avl_end;
	/* A newly separate reply level starts from the master it replaces. */
	if (!reply_separate)
		reply_current_q15 = -1;
	else if (reply_current_q15 < 0)
		reply_current_q15 = *current_master_q15;
	for (frame = 0; frame < PERIOD_SIZE; ++frame) {
		int32_t mixed, reply = 0;

		/* Ramp the AVL boost across the period: no per-period steps. */
		avl_frame_q15 = (int32_t)lrintf(32768.0f *
			(avl_start + (avl_end - avl_start) *
			 (float)(frame + 1) / (float)PERIOD_SIZE));
		mixed = mix_sources_frame(sources, sendspin, sendspin_frames,
						  frame);
		if (reply_separate) {
			reply = mix_reply_frame(sources, frame);
			reply_current_q15 += (reply_target_q15 - reply_current_q15) /
				(int32_t)(PERIOD_SIZE - frame);
		}
#ifdef LE_ENGINE_LATENCY_TRACE
		trace_input[frame] = mixed + reply;
#endif
		int16_t rendered;
		*current_master_q15 += (target_master_q15 - *current_master_q15) /
			(int32_t)(PERIOD_SIZE - frame);
		if (wide_supported != 0) {
			/* Same chain without integer requantisation after the master.
			 * Rendered before the PCM opens, so this fills both forms. */
			float wide = (float)mixed *
				((float)*current_master_q15 / 32768.0f);
			float y;

			if (reply_separate)
				wide += (float)reply *
					((float)reply_current_q15 / 32768.0f);

#ifdef LIBREECHO_TARGET_LIDAR
			if (speaker_profile.lidar_chain)
				y = lidar_dsp_process_f(&lidar_storage, wide);
			else
#endif
			if (biscuit_chain)
				y = biscuit_dsp_process(biscuit_chain,
					wide * speaker_profile.pre_gain);
			else
				y = puffin_render_mono_f(dynamics,
					speaker_dsp_process_f(speaker, wide));
			wide_samples[frame * OUTPUT_CHANNELS] =
				wide_samples[frame * OUTPUT_CHANNELS + 1] =
				wide_from_s16_units(y);
			if (y > 32767.0f)
				y = 32767.0f;
			else if (y < -32767.0f)
				y = -32767.0f;
			rendered = (int16_t)lrintf(y);
			output[frame * OUTPUT_CHANNELS] = rendered;
			output[frame * OUTPUT_CHANNELS + 1] = rendered;
			continue;
		}
		mixed = (int32_t)(((int64_t)mixed * *current_master_q15) >> 15);
		if (reply_separate)
			mixed += (int32_t)(((int64_t)reply * reply_current_q15) >> 15);
		/* All producer buses meet here: mono EQ, then multiband
		 * protection, then the +3 dB trim and final PCM safety limiter. */
#ifdef LIBREECHO_TARGET_LIDAR
		if (speaker_profile.lidar_chain) {
			float y = lidar_dsp_process_f(&lidar_storage, (float)mixed);

			if (y > 32767.0f)
				y = 32767.0f;
			else if (y < -32767.0f)
				y = -32767.0f;
			rendered = (int16_t)lrintf(y);
		} else
#endif
		if (biscuit_chain) {
			rendered = biscuit_render_s16(biscuit_chain, mixed);
		} else {
			mixed = speaker_dsp_process(speaker, mixed);
			rendered = puffin_render_mono(dynamics, mixed);
		}

        output[frame * OUTPUT_CHANNELS] = rendered;
        output[frame * OUTPUT_CHANNELS + 1] = rendered;
    }
}

/* Shared codec-equivalent mapping: logical 1..100 spans -60..-12 dB on a
 * concave taper, -12 - 48 * (1 - x)^1.3 dB.  Owner listening put logical 50
 * at "uncomfortable in the same room", and on-device microphone captures
 * showed limiter and speaker distortion from about logical 65 of the 0 dB
 * curve upward, so full-scale pre-DSP gain is no longer reachable.  Logical
 * zero remains mute in the callers.
 *
 * Lidar keeps the -60 dB floor and the same shape but tops out at -3 dB
 * (raw 121).  Its chain (lidar_dsp.h) has the stock small-signal gain and
 * its own compressor/limiter, so with LO Driver Gain at 0 dB the maximum
 * sits 3 dB under the stock speaker maximum. */
#ifdef LIBREECHO_TARGET_LIDAR
#define LOGICAL_MASTER_FLOOR_RAW 7
#define LOGICAL_MASTER_TOP_RAW 103
#define LIDAR_MASTER_TOP_RAW 121
#endif
static int logical_master_raw(int percent)
{
#ifdef LIBREECHO_TARGET_LIDAR
	int top = speaker_profile.lidar_chain ? LIDAR_MASTER_TOP_RAW
					      : LOGICAL_MASTER_TOP_RAW;
#endif
	double x = (double)(percent - 1) / 99.0;
#ifdef LIBREECHO_TARGET_LIDAR
	return top - (int)floor((double)(top - LOGICAL_MASTER_FLOOR_RAW) *
				pow(1.0 - x, 1.3) + 0.5);
#else
	return 103 - (int)floor(96.0 * pow(1.0 - x, 1.3) + 0.5);
#endif
}

/* All sources share the hardware master.  Index the equaliser using the
 * currently audible bus, never a device-wide sender-volume override. */
static int speaker_volume_percent_for_mix(int master, int32_t media_gain,
					   int media_ready, int priority_ready)
{
	int raw;
	double db;

	if (master <= 0 || master > 100)
		return 0;
	raw = logical_master_raw(master);
	db = ((double)raw - 127.0) / 2.0;
	if (media_ready && !priority_ready) {
		if (media_gain <= 0)
			return 0;
		db += 20.0 * log10((double)media_gain / 32768.0);
	}
	raw = (int)lround(127.0 + 2.0 * db);
	if (raw < 0)
		raw = 0;
	if (raw > 127)
		raw = 127;
	return (raw * 100 + 63) / 127;
}

static int logical_master_volume(const char *root)
{
	char path[256], text[16], *end;
	struct stat st;
	int fd, n;
	long value;
	n = snprintf(path, sizeof(path), "%s/%s", root, MASTER_VOLUME_FILE);
	if (n < 0 || n >= (int)sizeof(path))
		return 0;
	fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
	if (fd < 0)
		return 0;
	if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) ||
	    st.st_size <= 0 || st.st_size >= (off_t)sizeof(text)) {
		close(fd);
		return 0;
	}
	n = (int)read(fd, text, (size_t)st.st_size);
	close(fd);
	if (n != st.st_size)
		return 0;
	text[n] = '\0';
	errno = 0;
	value = strtol(text, &end, 10);
	if (errno || end == text || (*end != '\n' && *end != '\0') ||
	    (*end == '\n' && end[1] != '\0') || value < 0 || value > 100)
		return 0;
	return (int)value;
}

static int32_t logical_master_gain(int percent)
{
	int raw;
	if (percent <= 0)
		return 0;
	raw = logical_master_raw(percent);
	return db_to_q15(((double)raw - 127.0) / 2.0);
}

static int speaker_volume_percent(const struct source_bus *sources, int master)
{
	int media_ready = source_period_ready(&sources[SOURCE_MEDIA]);
	int airplay_ready = source_period_ready(&sources[SOURCE_AIRPLAY]) &&
		!sources[SOURCE_AIRPLAY].airplay_volume_missing;
	int32_t gain = 0;

	/* Both media buses sum before the shared EQ. A muted producer must not
	 * select the preset for another producer that is actually audible. */
	if (media_ready)
		gain = sources[SOURCE_MEDIA].gain_q15;
	if (airplay_ready && sources[SOURCE_AIRPLAY].gain_q15 > gain)
		gain = sources[SOURCE_AIRPLAY].gain_q15;
	/* A reply at its own level is what is audible over ducked media, so it
	 * picks the loudness preset; an alarm keeps the master's. */
	if (reply_target_q15 >= 0 && master > 0 &&
	    !source_period_ready(&sources[SOURCE_ALARM]) &&
	    (source_period_ready(&sources[SOURCE_SYSTEM]) ||
	     source_period_ready(&sources[SOURCE_ANNOUNCEMENT])))
		master = reply_volume_percent;
	return speaker_volume_percent_for_mix(master, gain,
		media_ready || airplay_ready, higher_priority_active(sources));
}

static int prepare_initial_period(struct source_bus *sources, const char *root,
				  int16_t *output,
				  struct puffin_dynamics *dynamics,
				  struct speaker_dsp *speaker,
				  unsigned int *activity_mask,
				  int master_volume, int32_t *master_gain)
{
	int ready = wait_for_period(sources, root);

	if (ready <= 0)
		return ready;
	avl_master_percent = master_volume;
	/* The FIFO read may precede the first sender-volume callback.  Decide
	 * whether to defer before rendering, then refresh the media gain using
	 * that callback; an already-rendered zero-gain period cannot be fixed
	 * by a later startup gate.  Priority sources remain independently live. */
	if (airplay_is_active(root)) {
		if (sources[SOURCE_AIRPLAY].airplay_volume_missing &&
		    source_period_ready(&sources[SOURCE_AIRPLAY]) &&
		    !higher_priority_active(sources) &&
		    !source_period_ready(&sources[SOURCE_MEDIA]))
			return 2;
	}
	puffin_dynamics_init(dynamics);
	speaker_dsp_init(speaker, speaker_volume_percent(sources, master_volume));
	if (biscuit_chain) {
		biscuit_dsp_init(biscuit_chain,
			speaker_volume_percent(sources, master_volume));
		biscuit_dsp_configure(biscuit_chain, speaker_profile.bass_makeup_db);
	}
#ifdef LIBREECHO_TARGET_LIDAR
	if (speaker_profile.lidar_chain)
		lidar_dsp_init(&lidar_storage,
			speaker_volume_percent(sources, master_volume));
#endif
	apply_owner_settings(root, speaker);
	*master_gain = logical_master_gain(master_volume);
	(void)sendspin_stage(&g_sendspin);
	render_period(sources, g_sendspin.stage, g_sendspin.stage_frames, output,
		      dynamics, speaker, *master_gain, master_gain);
	if (activity_mask)
		*activity_mask = ready_activity_mask(sources);
	return 1;
}

#ifdef LE_ENGINE_LATENCY_TRACE
/*
 * Development-only output latency measurement (never in release builds).
 * Logs the CLOCK_MONOTONIC time at which the first loud SOURCE frame (the
 * pre-DSP mix) after a quiet stretch passes the ALSA hardware pointer, using
 * the same pointer/stamp pair as the Sendspin timing model.  A capture of the
 * same click on the electrical reference, stamped on the same clock, gives the
 * source-frame-to-output latency, including any speaker-chain DSP delay.
 */
static void latency_trace(struct pcm *pcm)
{
	static unsigned int quiet_frames = DEFAULT_RATE;
	struct timespec ts;
	unsigned int avail = 0, i;
	FILE *log;

	for (i = 0; i < PERIOD_SIZE; ++i) {
		int32_t v = trace_input[i];

		if (v > 2000 || v < -2000)
			break;
	}
	if (i == PERIOD_SIZE) {
		quiet_frames += PERIOD_SIZE;
		return;
	}
	if (quiet_frames + i >= DEFAULT_RATE / 5 &&
	    pcm_get_htimestamp(pcm, &avail, &ts) == 0) {
		long long queued = (long long)pcm_get_buffer_size(pcm) - avail;
		long long ahead = queued - (long long)(PERIOD_SIZE - i);
		long long onset = (long long)ts.tv_sec * 1000000LL +
				  ts.tv_nsec / 1000 + ahead * 1000000LL / DEFAULT_RATE;

		log = fopen(DEFAULT_ROOT "/latency-trace.log", "a");
		if (log) {
			fprintf(log, "onset_mono_us=%lld queued=%lld index=%u\n",
				onset, queued, i);
			fclose(log);
		}
	}
	quiet_frames = 0;
	for (i = PERIOD_SIZE; i-- > 0;) {
		int32_t v = trace_input[i];

		if (v > 2000 || v < -2000)
			break;
		++quiet_frames;
	}
}
#endif


static int write_period(struct pcm *pcm, const int16_t *samples,
			struct le_aec_reference_sender *reference,
			unsigned int activity_mask)
{
	if (wide_output) {
		/* 24-bit DAC words; the int16 copy still feeds the AEC tap. */
		if (pcm_writei(pcm, wide_samples, PERIOD_SIZE) != (int)PERIOD_SIZE)
			return -1;
	} else if (pcm_writei(pcm, samples, PERIOD_SIZE) != (int)PERIOD_SIZE) {
		return -1;
	}
#ifdef LE_ENGINE_LATENCY_TRACE
	latency_trace(pcm);
#endif
	/*
	 * Reference delivery is intentionally lossy.  A missing or slow AEC
	 * consumer must never delay the sole owner of the speaker PCM.
	 */
	(void)le_aec_reference_publish(reference, samples, PERIOD_SIZE,
				       OUTPUT_CHANNELS, activity_mask);
	return 0;
}

/*
 * PCM_MONOTONIC selects the CLOCK_MONOTONIC stamp the Sendspin timing model
 * requires; PCM_NORESTART makes an underrun surface as pcm_writei()==-1 with
 * errno==EPIPE instead of a hidden auto-reprepare that discards buffered
 * frames.  Both apply to the 24-bit attempt and to the S16 fallback.
 */
#define OUTPUT_PCM_FLAGS (PCM_OUT | PCM_MONOTONIC | PCM_NORESTART)

/* Prefer 24-bit output; an older kernel rejects S32_LE at hw_params and the
 * engine then stays on the original S16 configuration for this process. */
static struct pcm *open_output_pcm(unsigned int card, unsigned int device,
				   struct pcm_config *s16)
{
	struct pcm_config wide = *s16;
	struct pcm *pcm;

	wide_output = 0;
#ifdef LIBREECHO_TARGET_LIDAR
	/* The Lidar profile names S16_LE explicitly; do not second-guess it
	 * with the 24-bit path, whose DL1 byte placement differs. */
	if (speaker_profile.lidar_chain && speaker_profile.playback_format == 0)
		return pcm_open(card, device, OUTPUT_PCM_FLAGS, s16);
#endif
	if (wide_supported != 0) {
		wide.format = PCM_FORMAT_S32_LE;
		wide.period_size = WIDE_PERIOD_SIZE;
		wide.period_count = WIDE_PERIOD_COUNT;
		wide.stop_threshold = WIDE_PERIOD_SIZE * WIDE_PERIOD_COUNT;
		wide.silence_threshold = WIDE_PERIOD_SIZE * WIDE_PERIOD_COUNT;
		pcm = pcm_open(card, device, OUTPUT_PCM_FLAGS, &wide);
		if (pcm && pcm_is_ready(pcm)) {
			if (wide_supported < 0)
				fprintf(stderr, "audio-engine: output S32_LE (24-bit)\n");
			wide_supported = 1;
			wide_output = 1;
			return pcm;
		}
		if (pcm)
			pcm_close(pcm);
		pcm = pcm_open(card, device, OUTPUT_PCM_FLAGS, s16);
		/* Only a working S16 open proves the format, not the device,
		 * was refused; a busy or absent PCM retries 24-bit next time. */
		if (pcm && pcm_is_ready(pcm) && wide_supported < 0) {
			fprintf(stderr, "audio-engine: output S16_LE "
				"(kernel has no 24-bit playback)\n");
			wide_supported = 0;
		}
		return pcm;
	}
	return pcm_open(card, device, OUTPUT_PCM_FLAGS, s16);
}

/*
 * Play a producer's sub-period remainder before the session closes.
 *
 * A cue that is not a whole number of periods leaves its fade-out in the
 * source ring, where period_ready() can never select it; at teardown it was
 * simply discarded.  Pad that tail with silence to one period, render and
 * write it, then consume it so the next session starts clean.  Only whole
 * input frames are kept: a torn trailing sample cannot be completed.
 */
static int play_partial_tail(struct source_bus *sources, struct pcm *pcm,
			     int16_t *output, struct puffin_dynamics *dynamics,
			     struct speaker_dsp *speaker,
			     struct le_aec_reference_sender *reference,
			     int master, int32_t *master_gain)
{
	const size_t frame_bytes = INPUT_CHANNELS * sizeof(int16_t);
	const size_t period_bytes = PERIOD_SIZE * frame_bytes;
	unsigned int i;
	int pending = 0;

	for (i = 0; i < SOURCE_COUNT; ++i) {
		struct source_bus *source = &sources[i];
		size_t tail;

		if (i == SOURCE_AIRPLAY && source->airplay_volume_missing)
			continue;
		if (source->received == 0 || source->received >= period_bytes)
			continue;
		tail = source->received - source->received % frame_bytes;
		if (tail == 0) {
			source->received = 0;
			continue;
		}
		memset((unsigned char *)source->samples + tail, 0,
		       period_bytes - tail);
		source->received = period_bytes;
		pending = 1;
	}
	if (!pending)
		return 0;
	avl_master_percent = master;
	speaker_dsp_set_volume(speaker, speaker_volume_percent(sources, master));
	if (biscuit_chain)
		biscuit_dsp_set_volume(biscuit_chain,
			speaker_volume_percent(sources, master));
#ifdef LIBREECHO_TARGET_LIDAR
	if (speaker_profile.lidar_chain)
		lidar_dsp_set_volume(&lidar_storage,
			speaker_volume_percent(sources, master));
#endif
	(void)sendspin_stage(&g_sendspin);
	render_period(sources, g_sendspin.stage, g_sendspin.stage_frames, output,
		      dynamics, speaker, logical_master_gain(master), master_gain);
	if (write_period(pcm, output, reference,
			 ready_activity_mask(sources)) < 0) {
		fprintf(stderr, "audio-engine: PCM tail write failed: %s\n",
			pcm_get_error(pcm));
		return -1;
	}
	consume_period(sources);
	return 1;
}

/*
 * Let the already-queued PCM play out before the DAC is muted and the route
 * is changed.  Muting at the first empty producer read discarded the ring's
 * last periods, which is what truncated an isolated cue; the wait is bounded
 * by the ring's duration plus one period so a stalled DMA cannot hang the
 * teardown.  pcm_get_htimestamp() reports the ring's free frames.
 */
static void drain_output_pcm(struct pcm *pcm)
{
	unsigned int buffer_frames;
	long long budget_us;
	long long waited_us = 0;

	if (!pcm || !pcm_is_ready(pcm))
		return;
	buffer_frames = pcm_get_buffer_size(pcm);
	if (buffer_frames == 0)
		return;
	budget_us = ((long long)buffer_frames + PERIOD_SIZE) * 1000000LL /
		    DEFAULT_RATE;
	while (waited_us < budget_us) {
		struct timespec stamp;
		unsigned int avail = 0;

		if (pcm_get_htimestamp(pcm, &avail, &stamp) != 0 ||
		    avail >= buffer_frames)
			break;
		usleep(OUTPUT_DRAIN_SLICE_US);
		waited_us += OUTPUT_DRAIN_SLICE_US;
	}
}

/* All-zero frames for the cue lead-in, large enough for either sample format. */
static const int32_t output_lead_silence[OUTPUT_CUE_LEAD_FRAMES * OUTPUT_CHANNELS];

/* Local audio (cues, announcements, alarms, media FIFO) gets the silent
 * lead-in.  AirPlay and Sendspin start exactly at the first period: the
 * AirPlay delay model and the Sendspin timing model count frames from the DMA
 * start, so a lead would shift them. */
static int cue_lead_wanted(const struct source_bus *sources, const char *root)
{
	return !g_sendspin.have_generation && !sendspin_live(&g_sendspin) &&
	       !sendspin_held(&g_sendspin) &&
	       !source_period_ready(&sources[SOURCE_AIRPLAY]) &&
	       !airplay_is_active(root);
}
#ifdef LIBREECHO_TARGET_LIDAR
/*
 * Leave the Lidar output stage powered but silent.
 *
 * The kernel machine driver pays a 500 ms amplifier settle inside the DAPM
 * power-up that pcm_prepare() triggers (mt8516-amazon-lidar.c,
 * LIDAR_AMP_SETTLE_MS).  The settle protects the amplifier's own power-on
 * transient, so it cannot be shortened, but it only has to happen when the
 * amplifier switches on.  Closing the PCM between sessions powers the DAC and
 * the amplifier down, and the next reply then opens them cold: every voice
 * turn paid the settle before its first sample.  Re-preparing the PCM and
 * muting the DAC keeps the amplifier settled, so a later session's
 * pcm_prepare() is a plain DMA reset.
 *
 * Only the DAC is muted here.  "Output Route" stays on Speaker on purpose:
 * routing to Line Out is what powers the amplifier down.
 */
static int lidar_hold_output_pcm(unsigned int card, struct pcm *pcm)
{
	struct mixer *mixer;

	if (!pcm || !pcm_is_ready(pcm))
		return -1;
	mixer = mixer_open(card);
	if (!mixer)
		return -1;
	if (set_stereo_control(mixer, "LO DAC Playback Switch", 0) < 0) {
		mixer_close(mixer);
		return -1;
	}
	mixer_close(mixer);
	/* Clears a drained stream's XRUN so the next write starts cleanly. */
	return pcm_prepare(pcm) < 0 ? -1 : 0;
}
#endif

static int run_engine(const char *root, unsigned int card, unsigned int device)
{
	struct pcm_config config = {
		.channels = OUTPUT_CHANNELS,
		.rate = DEFAULT_RATE,
		.period_size = PERIOD_SIZE,
		.period_count = PERIOD_COUNT,
		.format = PCM_FORMAT_S16_LE,
		.start_threshold = 1U,
		.stop_threshold = PERIOD_SIZE * PERIOD_COUNT,
		.silence_threshold = PERIOD_SIZE * PERIOD_COUNT,
		.silence_size = 0,
		.avail_min = 0,
	};
	const size_t bytes = PERIOD_SIZE * OUTPUT_CHANNELS * sizeof(int16_t);
	struct source_bus sources[SOURCE_COUNT];
	struct puffin_dynamics dynamics;
	struct speaker_dsp speaker;
	struct music_visualizer visualizer;
	struct playback_status status;
	struct le_aec_reference_sender reference;
	int16_t *output = NULL;
#ifdef LIBREECHO_TARGET_LIDAR
	/* Held across sessions on the Lidar chain; see lidar_hold_output_pcm(). */
	struct pcm *pcm = NULL;
	long long hold_until_us = 0;
#endif
	int result = -1;
	int announcement_led_active = 0;
	int32_t master_gain = 0;
	unsigned int i;

	memset(sources, 0, sizeof(sources));
	memset(&status, 0, sizeof(status));
	memset(&reference, 0, sizeof(reference));
	reference.fd = -1;
	audio_visualizer_init(&visualizer.analyzer);
	memset(visualizer.levels, 0, sizeof(visualizer.levels));
	memset(&visualizer.features, 0, sizeof(visualizer.features));
	music_feature_transport_init(&visualizer.transport,
				     music_visualizer_seed(), PERIOD_SIZE,
				     DEFAULT_RATE);
	visualizer.feature_version = music_visualizer_feature_version();
	visualizer.frame_periods = 0;
	visualizer.silent_periods = 0;
	visualizer.active = 0;
	for (i = 0; i < SOURCE_COUNT; ++i)
		sources[i].fd = -1;
	if (setup_sources(sources, root) < 0) {
		fprintf(stderr, "audio-engine: source setup failed: %s\n",
			strerror(errno));
		goto out;
	}
	if (playback_status_init(&status, root) < 0) {
		fprintf(stderr, "audio-engine: status path is too long\n");
		goto out;
	}
	if (le_aec_reference_init(&reference, root) < 0)
		fprintf(stderr,
			"audio-engine: AEC reference tap unavailable: %s\n",
			strerror(errno));
	sync_playback_status(sources, &status);
	{
		char delay_path[256];

		memset(&g_airplay_delay, 0, sizeof(g_airplay_delay));
		g_airplay_media_read_bytes = 0;
		if (snprintf(delay_path, sizeof(delay_path), "%s/%s", root,
			     AIRPLAY_ENGINE_DELAY_FILE) >= (int)sizeof(delay_path) ||
		    le_ad_engine_open(&g_airplay_delay, delay_path) < 0)
			fprintf(stderr,
				"audio-engine: AirPlay delay channel unavailable: %s\n",
				strerror(errno));
	}
	/* Bind the framed sink now, even while the PCM is idle, so an SDK can
	 * open a generation and begin priming before any legacy FIFO period. */
	{
		char sink_path[256];
		struct le_audio_sink_config sink_config;

		memset(&g_sendspin, 0, sizeof(g_sendspin));
		if (snprintf(sink_path, sizeof(sink_path), "%s/%s", root,
			     SENDPIN_SOCKET_NAME) < (int)sizeof(sink_path)) {
			memset(&sink_config, 0, sizeof(sink_config));
			sink_config.socket_path = sink_path;
			sink_config.capacity_frames = 0;
			sink_config.allowed_uid = (uid_t)-1;
			sink_config.allow_root = 0;
			g_sendspin.sink = le_audio_sink_create(&sink_config);
			if (!g_sendspin.sink)
				fprintf(stderr,
					"audio-engine: framed sink unavailable: %s\n",
					strerror(errno));
		}
	}
	output = malloc(bytes);
	if (!output)
		goto out;
	select_speaker_profile();
#ifdef LIBREECHO_TARGET_LIDAR
	card = (unsigned int)speaker_profile.playback_card;
	device = (unsigned int)speaker_profile.playback_device;
	config.rate = speaker_profile.playback_rate;
	if (speaker_profile.playback_channels != OUTPUT_CHANNELS)
		fprintf(stderr, "audio-engine: profile channels %u unsupported; "
			"using stereo\n", speaker_profile.playback_channels);
	fprintf(stderr, "audio-engine: speaker chain %s codec %s hp-gain %d "
		"lo-gain %d pre %.2f bass %+.1f dB\n",
		speaker_profile.lidar_chain ? "lidar"
			: biscuit_chain ? "biscuit" : "radar-puffin",
		speaker_profile.codec_flat ? "Flat" : "Radar",
		speaker_profile.hp_driver_gain, speaker_profile.lo_driver_gain,
		(double)speaker_profile.pre_gain,
		(double)speaker_profile.bass_makeup_db);
	if (speaker_profile.lidar_chain)
		fprintf(stderr,
			"audio-engine: ready (root=%s, input=S16_LE/%u/stereo, "
			"output=S16_LE/%u/duplicated-stereo, PCM %u,%u)\n",
			root, config.rate, config.rate, card, device);
	else
		fprintf(stderr,
			"audio-engine: ready (root=%s, input=S16_LE/48000/stereo, "
			"output=S16_LE/48000/duplicated-stereo, PCM %u,%u)\n",
			root, card, device);
#else
	fprintf(stderr, "audio-engine: speaker chain %s codec %s hp-gain %d "
		"pre %.2f bass %+.1f dB\n",
		biscuit_chain ? "biscuit" : "radar-puffin",
		speaker_profile.codec_flat ? "Flat" : "Radar",
		speaker_profile.hp_driver_gain,
		(double)speaker_profile.pre_gain,
		(double)speaker_profile.bass_makeup_db);
	fprintf(stderr,
		"audio-engine: ready (root=%s, input=S16_LE/48000/stereo, "
		"output=S16_LE/48000/duplicated-stereo, PCM %u,%u)\n",
		root, card, device);
#endif
	if (snprintf(avl_disable_path, sizeof(avl_disable_path), "%s/avl.disabled",
		     root) >= (int)sizeof(avl_disable_path))
		avl_disable_path[0] = '\0';
	music_avl_init(&music_avl_state);
	fprintf(stderr, "audio-engine: music AVL available (disable: %s)\n",
		avl_disable_path[0] ? avl_disable_path : "unavailable");

	while (!stopping) {
#ifdef LIBREECHO_TARGET_LIDAR
		unsigned int first_activity;
#else
		struct pcm *pcm = NULL;
		unsigned int first_activity;
#endif
		uint64_t start_began_ns = 0;
		int ready;
		int poll_timeout = 20; /* service resets even when all buses are idle */

#ifdef LIBREECHO_TARGET_LIDAR
		/* End a Lidar hold: the window is over, so let the amplifier down
		 * through the normal route/close teardown. */
		if (pcm && hold_until_us != 0 && sendspin_now_us() >= hold_until_us) {
			hold_until_us = 0;
			(void)disable_output_controls(card);
			pcm_close(pcm);
			pcm = NULL;
		}
#endif

		/* Idle snapshot, taken before the wait: its FIFO counter and queue
		 * are a consistent pair, and the poll bounds its age to one tick. */
		g_output_start_due_ns = 0;
		airplay_delay_publish(NULL, sources);
		if (poll_sources_ex(sources, poll_timeout, 1) < 0)
			break;
		if (stopping)
			break;
		if (read_or_retain_sources(sources, root) <= 0)
			continue;
		SENDSPIN_TRACE("s-ready");
		ready = prepare_initial_period(sources, root, output, &dynamics,
					      &speaker, &first_activity,
					      logical_master_volume(root), &master_gain);
		if (ready <= 0) {
			if (ready < 0 || stopping)
				break;
			continue;
		}
		if (ready == 2) {
			/* Keep the buffered media period until its first valid callback. */
			continue;
		}
		sync_announcement_led(sources, &announcement_led_active);
		sync_playback_status(sources, &status);

		if (sources[SOURCE_AIRPLAY].airplay_volume_missing &&
		    source_period_ready(&sources[SOURCE_AIRPLAY])) {
			if (!higher_priority_active(sources) &&
			    !source_period_ready(&sources[SOURCE_MEDIA])) {
				/* Defer only AirPlay media.  Do not clear priority buses while
				 * waiting for the sender's first volume callback. */
				fprintf(stderr,
					"audio-engine: airplay volume unavailable; deferring media\n");
				sources[SOURCE_AIRPLAY].idle_periods = 0;
				stop_music_visualizer(&visualizer);
				sync_playback_status(sources, &status);
				continue;
			}
			/* Keep system, announcement, and alarm audio live.  The
			 * read_sources() gate already muted only AirPlay media. */
			fprintf(stderr,
				"audio-engine: priority audio continues while AirPlay "
				"volume is unavailable\n");
		}
		SENDSPIN_TRACE("s-prepared");
		/* Start path (arm, open, prepare, verify, power, first write): the
		 * engine reads no FIFO and writes no period for a while.  Publish a
		 * truthful "starting" snapshot (PCM not draining, the first period
		 * still queued, nothing in ALSA) between the steps so delay() keeps
		 * answering instead of going stale (LE_AD_STALE_NS) (issue #356).
		 * They also carry when the PCM is expected to start draining, which
		 * covers the long blocking steps; every exit below clears it. */
		start_began_ns = le_ad_now_ns();
		g_output_start_due_ns = start_began_ns + g_output_start_est_ns;
		airplay_delay_publish(NULL, sources);
#ifdef LIBREECHO_TARGET_LIDAR
		if (!pcm) {
			if (arm_output_controls(card) < 0) {
				fprintf(stderr, "audio-engine: output arm failed\n");
				g_output_start_due_ns = 0;
				clear_source_activity(sources, &announcement_led_active,
						      &visualizer, &status);
				continue;
			}
			SENDSPIN_TRACE("s-armed");
			airplay_delay_publish(NULL, sources);
			pcm = open_output_pcm(card, device, &config);
			if (!pcm || !pcm_is_ready(pcm)) {
				fprintf(stderr, "audio-engine: PCM %u,%u unavailable: %s\n",
					card, device,
					pcm ? pcm_get_error(pcm) : "open failed");
				g_output_start_due_ns = 0;
				if (pcm)
					pcm_close(pcm);
				pcm = NULL;
				(void)disable_output_controls(card);
				clear_source_activity(sources, &announcement_led_active,
						      &visualizer, &status);
				usleep(250000);
				continue;
			}
		}
#else
		if (arm_output_controls(card) < 0) {
			fprintf(stderr, "audio-engine: output arm failed\n");
			g_output_start_due_ns = 0;
			clear_source_activity(sources, &announcement_led_active,
					      &visualizer, &status);
			continue;
		}
		SENDSPIN_TRACE("s-armed");
		airplay_delay_publish(NULL, sources);
		pcm = open_output_pcm(card, device, &config);
		if (!pcm || !pcm_is_ready(pcm)) {
			fprintf(stderr, "audio-engine: PCM %u,%u unavailable: %s\n",
				card, device,
				pcm ? pcm_get_error(pcm) : "open failed");
			g_output_start_due_ns = 0;
			if (pcm)
				pcm_close(pcm);
			(void)disable_output_controls(card);
			clear_source_activity(sources, &announcement_led_active,
					      &visualizer, &status);
			usleep(250000);
			continue;
		}
#endif
		/* A fresh PCM has an empty ring: a boundary seen before the open
		 * has nothing to drop, and one seen after it is a new event. */
		g_airplay_drop_pending = 0;
		airplay_delay_publish(NULL, sources);
		/* The clock domain is declared only because the PCM was opened
		 * monotonic.  A chain without a measured output latency stays
		 * uncalibrated: its finish estimates are published anchored to
		 * the hardware sample with that latency treated as zero, never
		 * as a calibrated horizon. */
		{
			struct le_audio_timing_config timing_config;
			int latency_us = chain_output_latency_us(&speaker_profile);

			sendspin_close_timing(&g_sendspin);
			memset(&timing_config, 0, sizeof(timing_config));
			timing_config.pcm = pcm;
#ifdef LIBREECHO_TARGET_LIDAR
			timing_config.rate = config.rate;
#else
			timing_config.rate = DEFAULT_RATE;
#endif
			timing_config.buffer_frames = 0;
			timing_config.clock = LE_AUDIO_TIMING_CLOCK_MONOTONIC;
			timing_config.output_latency_us =
				latency_us > 0 ? (uint32_t)latency_us : 0u;
			timing_config.latency_calibrated = latency_us >= 0;
			g_sendspin.timing = le_audio_timing_create(&timing_config);
			if (!g_sendspin.timing)
				fprintf(stderr,
					"audio-engine: timing model unavailable\n");
		}
		/* The codec stays at its safe fixed reference; software owns gain. */
		int playback_start_failed = 0;
		int lead_used = 0;
#ifdef LIBREECHO_TARGET_LIDAR
		int session_failed = 0;
#endif
		SENDSPIN_TRACE("s-opened");
		airplay_delay_publish(NULL, sources);

		if (pcm_prepare(pcm) < 0)
			playback_start_failed = 1;
		else {
			SENDSPIN_TRACE("s-prepare");
			airplay_delay_publish(NULL, sources);
			if (verify_codec_reference(card) < 0)
				playback_start_failed = 1;
			SENDSPIN_TRACE("s-verified");
			airplay_delay_publish(NULL, sources);
			if (!playback_start_failed && power_output_controls(card) < 0)
				playback_start_failed = 1;
			SENDSPIN_TRACE("s-powered");
			airplay_delay_publish(NULL, sources);
			if (!playback_start_failed) {
				/* Queue the first period only after amp settle.  The PCM starts
				 * muted, and unmute follows this write. */
				int started = 0;
				int unmuted = 0;

				if (cue_lead_wanted(sources, root)) {
					/* Silence runs the DMA while the codec is verified
					 * and the DAC unmuted; the cue follows, whole. */
					lead_used = 1;
					if (pcm_writei(pcm, output_lead_silence,
						       OUTPUT_CUE_LEAD_FRAMES) !=
					    (int)OUTPUT_CUE_LEAD_FRAMES ||
					    verify_codec_reference(card) < 0 ||
					    unmute_output_controls(card) < 0)
						started = -1;
					unmuted = 1;
					SENDSPIN_TRACE("s-lead");
				}
				if (started < 0)
					started = -1;
				else if (g_sendspin.have_generation)
					started = sendspin_write_and_account(
						&g_sendspin, pcm, output, PERIOD_SIZE,
						g_sendspin.stage_frames,
						g_sendspin.first_frame, &reference,
						first_activity);
				else
					started = write_period(pcm, output, &reference,
							       first_activity);
				SENDSPIN_TRACE("s-written");
				if (started < 0 ||
				    (!unmuted && (verify_codec_reference(card) < 0 ||
						  unmute_output_controls(card) < 0)))
					playback_start_failed = 1;
				SENDSPIN_TRACE("s-unmuted");
			}
		}
		if (playback_start_failed) {
			fprintf(stderr, "audio-engine: playback start failed: %s\n",
				pcm_get_error(pcm));
			g_output_start_due_ns = 0;
			sendspin_close_timing(&g_sendspin);
			(void)disable_output_controls(card);
			pcm_close(pcm);
#ifdef LIBREECHO_TARGET_LIDAR
			pcm = NULL;
#endif
			clear_source_activity(sources, &announcement_led_active,
					      &visualizer, &status);
			continue;
		}
		process_music_visualizer(&visualizer, sources,
					 g_sendspin.stage,
					 g_sendspin.stage_frames);
		consume_period(sources);
		g_output_start_due_ns = 0;
		airplay_delay_publish(pcm, sources);
		/* The lead is queued ahead of the first period: it would skew the
		 * measured start of the AirPlay delay model, which never has one. */
		if (!lead_used)
			output_start_measured(start_began_ns);

		while (!stopping && sources_active(sources)) {
			/* A live Sendspin generation paces every period itself
			 * (period_ready() is true), and the blocking PCM write
			 * is the clock.  Waiting the 20 ms FIFO tick on top of it
			 * would spend most of a 2048-frame period's headroom; on
			 * the Radar the first period drained dry behind the
			 * codec verify + unmute and the S32 ring XRUN'd.  FIFO
			 * input is still read, just without blocking. */
			if (poll_sources(sources,
					 sendspin_live(&g_sendspin) ? 0 : 20) < 0 ||
			    read_sources(sources, root) < 0) {
				stopping = 1;
				break;
			}
			drop_airplay_downstream(pcm, sources);
			if (!period_ready(sources))
				break;
			sync_announcement_led(sources, &announcement_led_active);
			sync_playback_status(sources, &status);
			/* Read the atomic logical master each period, not codec readback. */
			int master = logical_master_volume(root);
			int wrote;

			avl_master_percent = master;
			speaker_dsp_set_volume(&speaker,
				speaker_volume_percent(sources, master));
			if (biscuit_chain)
				biscuit_dsp_set_volume(biscuit_chain,
					speaker_volume_percent(sources, master));
#ifdef LIBREECHO_TARGET_LIDAR
			if (speaker_profile.lidar_chain)
				lidar_dsp_set_volume(&lidar_storage,
					speaker_volume_percent(sources, master));
#endif
			(void)poll_owner_settings(root, &speaker);
			(void)sendspin_stage(&g_sendspin);
			render_period(sources, g_sendspin.stage,
				      g_sendspin.stage_frames, output,
				      &dynamics, &speaker,
				      logical_master_gain(master), &master_gain);
			/* Admit SDK audio for the next period while the
			 * hardware drains.  After rendering, so render time
			 * stays hidden behind the queued audio exactly as when
			 * pcm_writei() blocked; the S32 ring holds only 1024
			 * frames once a 2048-frame period fits. */
			sendspin_service_until_writable(&g_sendspin, pcm);
			if (g_sendspin.have_generation)
				wrote = sendspin_write_and_account(
					&g_sendspin, pcm, output, PERIOD_SIZE,
					g_sendspin.stage_frames,
					g_sendspin.first_frame, &reference,
					ready_activity_mask(sources));
			else
				wrote = write_period(pcm, output, &reference,
						     ready_activity_mask(sources));
			if (wrote < 0) {
				fprintf(stderr,
					"audio-engine: PCM write failed: %s\n",
					pcm_get_error(pcm));
#ifdef LIBREECHO_TARGET_LIDAR
				session_failed = 1;
#endif
				break;
			}
			if (g_sendspin.have_generation) {
				struct le_audio_sink_progress sink_progress;

				/* Bound priming/underrun: a starved live generation
				 * paces silence only up to SENDPIN_PRIME_LIMIT periods.
				 * A FINISHed generation with no timing model can never
				 * be observed as physically complete, so the same bound
				 * retires it fail-closed (cancel the exact generation)
				 * instead of pacing generated silence forever. */
				if (le_audio_sink_get_progress(
						g_sendspin.sink,
						&sink_progress) == LE_AUDIO_SINK_OK &&
				    sink_progress.active && !sink_progress.completed) {
					if (sink_progress.finished) {
						g_sendspin.starve_periods =
							g_sendspin.timing
								? 0u
								: g_sendspin.starve_periods + 1u;
						if (!g_sendspin.timing &&
						    g_sendspin.starve_periods >
							    SENDPIN_PRIME_LIMIT)
							sendspin_fail_closed_no_timing(
								&g_sendspin);
					} else if (g_sendspin.stage_frames == 0u) {
						g_sendspin.starve_periods += 1u;
					} else {
						g_sendspin.starve_periods = 0u;
					}
				} else {
					g_sendspin.starve_periods = 0u;
				}
			}
			SENDSPIN_TRACE("period");
			process_music_visualizer(&visualizer, sources,
					 g_sendspin.stage,
					 g_sendspin.stage_frames);
			consume_period(sources);
			airplay_delay_publish(pcm, sources);
		}
		g_output_start_due_ns = 0;
		airplay_delay_publish(NULL, sources);
		SENDSPIN_TRACE("close");
		/* Play the queued ring out before the DAC mute and route change
		 * below cut it off: flush the producer's sub-period remainder,
		 * then wait for the PCM to drain.  A Sendspin generation owns
		 * its own pacing and stays out of the legacy tail path. */
		if (!stopping && !g_sendspin.have_generation &&
		    !sendspin_live(&g_sendspin) && !sendspin_held(&g_sendspin))
			(void)play_partial_tail(sources, pcm, output, &dynamics,
						&speaker, &reference,
						logical_master_volume(root),
						&master_gain);
		if (!stopping)
			drain_output_pcm(pcm);
		clear_source_activity(sources, &announcement_led_active,
				      &visualizer, &status);
		sendspin_close_timing(&g_sendspin);
#ifdef LIBREECHO_TARGET_LIDAR
		/* Lidar keeps a prepared, muted output for a bounded window so the
		 * next reply does not pay the kernel's amplifier settle.  An XRUN
		 * teardown is not held: the failed PCM is closed and the next session
		 * reopens it.  MT8163 is unchanged. */
		if (speaker_profile.lidar_chain && !session_failed && !stopping &&
		    lidar_hold_output_pcm(card, pcm) == 0) {
			hold_until_us = sendspin_now_us() + LIDAR_OUTPUT_HOLD_US;
			SENDSPIN_TRACE("s-held");
		} else {
			hold_until_us = 0;
			(void)disable_output_controls(card);
			pcm_close(pcm);
			pcm = NULL;
		}
#else
		(void)disable_output_controls(card);
		pcm_close(pcm);
#endif
	}
	result = stopping ? 0 : -1;
out:
#ifdef LIBREECHO_TARGET_LIDAR
	if (pcm) {
		(void)disable_output_controls(card);
		pcm_close(pcm);
		pcm = NULL;
	}
#endif
	stop_music_visualizer(&visualizer);
	if (announcement_led_active)
		set_announcement_led(0);
	if (status.path[0] != '\0') {
		for (i = 0; i < SOURCE_COUNT; ++i)
			sources[i].idle_periods = 0;
		sync_playback_status(sources, &status);
	}
	le_aec_reference_close(&reference);
	free(output);
	/* Cleanup errors must never disturb the legacy engine safety path: the
	 * sink and timing are released after the amplifier/PCM teardown above. */
	sendspin_close_timing(&g_sendspin);
	if (g_sendspin.sink) {
		le_audio_sink_destroy(g_sendspin.sink);
		g_sendspin.sink = NULL;
	}
	le_ad_engine_close(&g_airplay_delay);
	close_sources(sources);
	return result;
}

int main(int argc, char **argv)
{
	const char *root = DEFAULT_ROOT;
	unsigned int card = DEFAULT_CARD;
	unsigned int device = DEFAULT_DEVICE;
	struct sigaction action;

	if (argc > 1)
		root = argv[1];
	if (argc > 2)
		card = (unsigned int)strtoul(argv[2], NULL, 10);
	if (argc > 3)
		device = (unsigned int)strtoul(argv[3], NULL, 10);
	if (argc > 4) {
		fprintf(stderr, "Usage: %s [bus-root] [card] [device]\n", argv[0]);
		return 2;
	}
	memset(&action, 0, sizeof(action));
	action.sa_handler = on_signal;
	sigemptyset(&action.sa_mask);
	(void)sigaction(SIGTERM, &action, NULL);
	(void)sigaction(SIGINT, &action, NULL);
	signal(SIGPIPE, SIG_IGN);
	return run_engine(root, card, device) < 0;
}
