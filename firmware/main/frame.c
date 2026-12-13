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

void frame_demux_init(struct frame_demux *d, frame_line_cb on_line, frame_audio_cb on_frame, void *ctx)
{
	memset(d, 0, sizeof(*d));
	d->on_line = on_line;
	d->on_frame = on_frame;
	d->ctx = ctx;
}

static bool valid_chan(uint8_t chan)
{
	return chan >= FRAME_CHAN_HFP_RX && chan <= FRAME_CHAN_A2DP_RX;
}

static bool valid_header(uint8_t chan, uint8_t meta, uint16_t len)
{
	uint32_t rate = frame_rate_hz(meta & FRAME_META_RATE_MASK);

	if (!valid_chan(chan) || len > FRAME_MAX_PAYLOAD || (meta & ~(FRAME_META_RATE_MASK | FRAME_META_STEREO)) != 0u ||
	    rate == 0u) {
		return false;
	}
	if (chan == FRAME_CHAN_HFP_RX || chan == FRAME_CHAN_HFP_TX) {
		uint16_t sample_bytes = (meta & FRAME_META_STEREO) ? 4u : 2u;

		if ((len % sample_bytes) != 0u) {
			return false;
		}
	}
	return true;
}

static void enter_resync(struct frame_demux *d)
{
	d->resync = true;
	d->line_len = 0u;
	d->utf8_need = 0u;
}

static uint8_t utf8_start(uint8_t b, uint8_t *lo, uint8_t *hi)
{
	*lo = 0x80u;
	*hi = 0xBFu;
	if (b >= 0xC2u && b <= 0xDFu) {
		return 1u;
	}
	if (b >= 0xE0u && b <= 0xEFu) {
		if (b == 0xE0u) {
			*lo = 0xA0u;
		} else if (b == 0xEDu) {
			*hi = 0x9Fu;
		}
		return 2u;
	}
	if (b >= 0xF0u && b <= 0xF4u) {
		if (b == 0xF0u) {
			*lo = 0x90u;
		} else if (b == 0xF4u) {
			*hi = 0x8Fu;
		}
		return 3u;
	}
	return 0u;
}

static void append_line_byte(struct frame_demux *d, uint8_t b)
{
	if (d->line_len == FRAME_LINE_MAX) {
		if (!d->resync) {
			return;
		}
		size_t drop = 1u;

		while (drop < d->line_len && ((uint8_t)d->line[drop] & 0xC0u) == 0x80u) {
			drop++;
		}
		d->line_len -= drop;
		if (d->line_len > 0u) {
			memmove(d->line, d->line + drop, d->line_len);
		}
	}
	d->line[d->line_len++] = (char)b;
}

static bool is_lower_ascii(char c)
{
	return c >= 'a' && c <= 'z';
}

static bool is_digit_ascii(char c)
{
	return c >= '0' && c <= '9';
}

static bool is_evt_at(const char *s, size_t len, size_t i)
{
	return i + 4u < len && memcmp(s + i, "evt ", 4u) == 0 && is_lower_ascii(s[i + 4u]);
}

static bool is_id_verb_at(const char *s, size_t len, size_t i)
{
	if (!is_digit_ascii(s[i]) || (i > 0u && is_digit_ascii(s[i - 1u]))) {
		return false;
	}
	size_t j = i;

	while (j < len && is_digit_ascii(s[j])) {
		j++;
	}
	size_t id_len = j - i;

	if (id_len == 0u || id_len > 10u || j >= len || s[j] != ' ') {
		return false;
	}
	j++;
	if (j >= len || !is_lower_ascii(s[j])) {
		return false;
	}
	while (j < len && is_lower_ascii(s[j])) {
		j++;
	}
	return j == len || s[j] == ' ';
}

static size_t resync_line_start(const char *s, size_t len)
{
	for (size_t i = 0u; i < len; i++) {
		if (is_evt_at(s, len, i) || is_id_verb_at(s, len, i)) {
			return i;
		}
	}
	return len;
}

static void emit_line(struct frame_demux *d, bool replaying)
{
	size_t start = 0u;

	if (d->resync) {
		start = resync_line_start(d->line, d->line_len);
		if (start == d->line_len) {
			d->line_len = 0u;
			return;
		}
		if (!replaying) {
			d->resync = false;
		}
	}
	d->line[d->line_len] = '\0';
	d->line_len = 0u;
	if (d->on_line) {
		d->on_line(d->line + start, d->ctx);
	}
}

static void handle_text_byte(struct frame_demux *d, uint8_t b, bool replaying)
{
	if (d->utf8_need > 0u) {
		if (b >= d->utf8_lo && b <= d->utf8_hi) {
			append_line_byte(d, b);
			if (--d->utf8_need > 0u) {
				d->utf8_lo = 0x80u;
				d->utf8_hi = 0xBFu;
			}
			return;
		}
		enter_resync(d);
	}
	if (b == FRAME_SYNC0) {
		d->line_len = 0u;
		d->utf8_need = 0u;
		d->state = DEMUX_SYNC1;
		return;
	}
	if (b == '\r') {
		return;
	}
	if (b == '\n') {
		emit_line(d, replaying);
		return;
	}
	if (b >= 0x20u && b <= 0x7Eu) {
		append_line_byte(d, b);
		return;
	}
	uint8_t lo, hi;
	uint8_t need = utf8_start(b, &lo, &hi);

	if (need > 0u) {
		d->utf8_need = need;
		d->utf8_lo = lo;
		d->utf8_hi = hi;
		append_line_byte(d, b);
	} else {
		enter_resync(d);
	}
}

static bool step_byte(struct frame_demux *d, uint8_t b, bool replaying)
{
	switch (d->state) {
	case DEMUX_TEXT:
		handle_text_byte(d, b, replaying);
		return false;
	case DEMUX_SYNC1:
		if (b == FRAME_SYNC1) {
			d->frame_pos = 0u;
			d->state = DEMUX_HEADER;
		} else if (b != FRAME_SYNC0) {
			d->state = DEMUX_TEXT;
			enter_resync(d);
			handle_text_byte(d, b, replaying);
		}
		return false;
	case DEMUX_HEADER:
		d->frame[d->frame_pos++] = b;
		if (d->frame_pos < 4u) {
			return false;
		}
		d->payload_len = (uint16_t)d->frame[2] | ((uint16_t)d->frame[3] << 8);
		if (!valid_header(d->frame[0], d->frame[1], d->payload_len)) {
			return true;
		}
		d->state = DEMUX_PAYLOAD;
		return false;
	case DEMUX_PAYLOAD:
		if (d->frame_pos < (uint16_t)(4u + d->payload_len)) {
			d->frame[d->frame_pos++] = b;
			return false;
		}
		d->frame[d->frame_pos++] = b;
		if (frame_crc8(d->frame, 4u + (size_t)d->payload_len) == b) {
			d->state = DEMUX_TEXT;
			d->resync = false;
			if (d->on_frame) {
				d->on_frame(d->frame[0], d->frame[1], d->frame + 4, d->payload_len, d->ctx);
			}
			return false;
		}
		return true;
	}
	return false;
}

static void replay_pending(struct frame_demux *d)
{
	uint16_t rlen = d->frame_pos;
	uint16_t rpos = 0u;

	d->state = DEMUX_TEXT;
	enter_resync(d);
	while (rpos < rlen) {
		uint8_t b = d->frame[rpos++];

		if (step_byte(d, b, rpos < rlen)) {
			uint16_t tail = (uint16_t)(rlen - rpos);

			if (tail > 0u) {
				/* frame_pos <= rpos - 2 because 0xFF 0xFE were consumed before frame_pos started. */
				memmove(d->frame + d->frame_pos, d->frame + rpos, tail);
			}
			rlen = (uint16_t)(d->frame_pos + tail);
			rpos = 0u;
			d->state = DEMUX_TEXT;
			enter_resync(d);
		}
	}
}

void frame_demux_feed(struct frame_demux *d, const uint8_t *data, size_t len)
{
	for (size_t i = 0; i < len; i++) {
		if (step_byte(d, data[i], false)) {
			replay_pending(d);
		}
	}
}

void frame_demux_flush(struct frame_demux *d)
{
	while (d->state == DEMUX_HEADER || d->state == DEMUX_PAYLOAD) {
		replay_pending(d);
	}
	if (d->state == DEMUX_SYNC1) {
		d->state = DEMUX_TEXT;
		enter_resync(d);
	}
}
