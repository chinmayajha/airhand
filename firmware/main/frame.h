/*
 * UTF-8-disjoint binary audio framing and mixed line/frame UART demultiplexer.
 * Free of ESP-IDF dependencies so host tests compile and test it directly.
 *
 * Wire format (7 bytes overhead):
 *   [0xFF] [0xFE] [chan] [meta] [len_lo] [len_hi] [payload: len bytes] [crc8]
 *
 * Neither 0xFF nor 0xFE can ever appear in valid UTF-8 text, so binary frames
 * and newline-terminated UTF-8 control lines coexist unambiguously on one UART.
 */
#ifndef AIRHAND_FRAME_H
#define AIRHAND_FRAME_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define FRAME_SYNC0       0xFFu
#define FRAME_SYNC1       0xFEu
#define FRAME_HEADER_LEN  6u
#define FRAME_OVERHEAD    7u
#define FRAME_MAX_PAYLOAD 1024u

enum frame_chan {
	FRAME_CHAN_A2DP_RX = 1,
	FRAME_CHAN_HFP_RX  = 2,
	FRAME_CHAN_HFP_TX  = 3,
};

#define FRAME_META_RATE_MASK 0x0Fu
#define FRAME_META_STEREO    0x10u

#define FRAME_LINE_MAX 256u

uint8_t frame_crc8(const uint8_t *data, size_t len);
uint8_t frame_rate_code(uint32_t hz);
uint32_t frame_rate_hz(uint8_t code);
uint8_t frame_meta(uint32_t hz, bool stereo);

/* Encodes one frame into out (needs len + FRAME_OVERHEAD bytes). Returns encoded length, or 0 on error. */
size_t frame_encode(uint8_t *out, size_t out_cap, uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len);

/* Downmixes stereo 16-bit PCM to mono and decimates 2:1 (averages 2 stereo frames per output sample). */
size_t audio_downmix_2x(const int16_t *in_stereo, size_t stereo_frames, int16_t *out_mono);

typedef void (*frame_line_cb)(const char *line, void *ctx);
typedef void (*frame_audio_cb)(uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len, void *ctx);

enum frame_demux_state {
	DEMUX_TEXT = 0,
	DEMUX_SYNC1,
	DEMUX_HEADER,
	DEMUX_PAYLOAD,
};

struct frame_demux {
	enum frame_demux_state state;
	char line[FRAME_LINE_MAX + 1];
	size_t line_len;
	uint8_t hdr[4]; /* chan, meta, len_lo, len_hi */
	uint8_t hdr_pos;
	uint8_t payload[FRAME_MAX_PAYLOAD];
	uint16_t payload_len;
	uint16_t payload_pos;
	frame_line_cb on_line;
	frame_audio_cb on_frame;
	void *ctx;
};

void frame_demux_init(struct frame_demux *d, frame_line_cb on_line, frame_audio_cb on_frame, void *ctx);
void frame_demux_feed(struct frame_demux *d, const uint8_t *data, size_t len);

#endif
