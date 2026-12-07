#include "frame.h"

#include <string.h>

static const uint32_t rate_table[] = {8000, 16000, 22050, 24000, 32000, 44100, 48000};
#define RATE_COUNT (sizeof(rate_table) / sizeof(rate_table[0]))

uint8_t frame_crc8(const uint8_t *data, size_t len)
{
	uint8_t crc = 0x00;

	for (size_t i = 0; i < len; i++) {
		crc ^= data[i];
		for (int bit = 0; bit < 8; bit++) {
			crc = (crc & 0x80u) ? (uint8_t)((crc << 1) ^ 0x07u) : (uint8_t)(crc << 1);
		}
	}
	return crc;
}

uint8_t frame_rate_code(uint32_t hz)
{
	for (size_t i = 0; i < RATE_COUNT; i++) {
		if (rate_table[i] == hz) {
			return (uint8_t)i;
		}
	}
	return 1; /* fallback 16000 Hz */
}

uint32_t frame_rate_hz(uint8_t code)
{
	return code < RATE_COUNT ? rate_table[code] : 0;
}

uint8_t frame_meta(uint32_t hz, bool stereo)
{
	return (uint8_t)(frame_rate_code(hz) | (stereo ? FRAME_META_STEREO : 0u));
}

size_t frame_encode(uint8_t *out, size_t out_cap, uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len)
{
	size_t total = (size_t)len + FRAME_OVERHEAD;

	if (!out || len > FRAME_MAX_PAYLOAD || out_cap < total || (len > 0 && !payload)) {
		return 0;
	}
	out[0] = FRAME_SYNC0;
	out[1] = FRAME_SYNC1;
	out[2] = chan;
	out[3] = meta;
	out[4] = (uint8_t)(len & 0xFFu);
	out[5] = (uint8_t)(len >> 8);
	if (len > 0) {
		memcpy(out + FRAME_HEADER_LEN, payload, len);
	}
	out[FRAME_HEADER_LEN + len] = frame_crc8(out + 2, 4u + len);
	return total;
}

size_t audio_downmix_2x(const int16_t *in_stereo, size_t stereo_frames, int16_t *out_mono)
{
	size_t out_n = stereo_frames / 2u;

	for (size_t i = 0; i < out_n; i++) {
		size_t base = i * 4u;
		int32_t sum = (int32_t)in_stereo[base] + in_stereo[base + 1] + in_stereo[base + 2] + in_stereo[base + 3];

		out_mono[i] = (int16_t)(sum / 4);
	}
	return out_n;
}

void frame_demux_init(struct frame_demux *d, frame_line_cb on_line, frame_audio_cb on_frame, void *ctx)
{
	memset(d, 0, sizeof(*d));
	d->on_line = on_line;
	d->on_frame = on_frame;
	d->ctx = ctx;
}

static bool valid_chan(uint8_t chan)
{
	return chan >= FRAME_CHAN_A2DP_RX && chan <= FRAME_CHAN_HFP_TX;
}

static void handle_text_byte(struct frame_demux *d, uint8_t b)
{
	if (b == FRAME_SYNC0) {
		d->line_len = 0;
		d->state = DEMUX_SYNC1;
		return;
	}
	if (b == '\r') {
		return;
	}
	if (b == '\n') {
		d->line[d->line_len] = '\0';
		d->line_len = 0;
		if (d->on_line) {
			d->on_line(d->line, d->ctx);
		}
		return;
	}
	if (d->line_len < FRAME_LINE_MAX) {
		d->line[d->line_len++] = (char)b;
	}
}

static void finish_payload(struct frame_demux *d, uint8_t crc)
{
	uint8_t check = frame_crc8(d->hdr, 4u);

	for (uint16_t i = 0; i < d->payload_len; i++) {
		check ^= d->payload[i];
		for (int bit = 0; bit < 8; bit++) {
			check = (check & 0x80u) ? (uint8_t)((check << 1) ^ 0x07u) : (uint8_t)(check << 1);
		}
	}
	d->state = DEMUX_TEXT;
	if (check == crc && d->on_frame) {
		d->on_frame(d->hdr[0], d->hdr[1], d->payload, d->payload_len, d->ctx);
	}
}

static void feed_byte(struct frame_demux *d, uint8_t b)
{
	switch (d->state) {
	case DEMUX_TEXT:
		handle_text_byte(d, b);
		break;
	case DEMUX_SYNC1:
		if (b == FRAME_SYNC1) {
			d->hdr_pos = 0;
			d->state = DEMUX_HEADER;
		} else if (b != FRAME_SYNC0) {
			d->state = DEMUX_TEXT;
			handle_text_byte(d, b);
		}
		break;
	case DEMUX_HEADER:
		d->hdr[d->hdr_pos++] = b;
		if (d->hdr_pos == 4u) {
			d->payload_len = (uint16_t)d->hdr[2] | ((uint16_t)d->hdr[3] << 8);
			d->payload_pos = 0;
			if (!valid_chan(d->hdr[0]) || d->payload_len > FRAME_MAX_PAYLOAD) {
				d->state = DEMUX_TEXT;
			} else {
				d->state = DEMUX_PAYLOAD;
			}
		}
		break;
	case DEMUX_PAYLOAD:
		if (d->payload_pos < d->payload_len) {
			d->payload[d->payload_pos++] = b;
		} else {
			finish_payload(d, b);
		}
		break;
	}
}

void frame_demux_feed(struct frame_demux *d, const uint8_t *data, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		feed_byte(d, data[i]);
	}
}
