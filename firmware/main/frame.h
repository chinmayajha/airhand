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
#define FRAME_BUF_SIZE    (4u + FRAME_MAX_PAYLOAD + 1u)

enum frame_chan {
	FRAME_CHAN_HFP_RX  = 2,
	FRAME_CHAN_HFP_TX  = 3,
	FRAME_CHAN_A2DP_RX = 4, /* SBC frames as the phone sent them; 1 was decoded PCM up to 0.2.1 */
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
	bool resync;
	uint8_t utf8_need;
	uint8_t utf8_lo;
	uint8_t utf8_hi;
	uint8_t frame[FRAME_BUF_SIZE]; /* hdr[0..3], payload[4..4+len-1], crc[4+len] */
	uint16_t frame_pos;
	uint16_t payload_len;
	frame_line_cb on_line;
	frame_audio_cb on_frame;
	void *ctx;
};

void frame_demux_init(struct frame_demux *d, frame_line_cb on_line, frame_audio_cb on_frame, void *ctx);
void frame_demux_feed(struct frame_demux *d, const uint8_t *data, size_t len);
void frame_demux_flush(struct frame_demux *d);

#endif
