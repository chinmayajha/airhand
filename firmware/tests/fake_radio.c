/* Serves main/proto.c + main/frame.c on a pty and logs HID reports and loopback audio for host tests. */
#include "../main/frame.h"
#include "../main/proto.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifdef __APPLE__
#include <util.h>
#else
#include <pty.h>
#endif

static FILE *reports;
static int host_connected;
static int master_fd = -1;
static int chosen = -1;
static enum proto_audio_src rx_src = AUDIO_SRC_OFF;
static bool rx_stereo;
static bool sco_active;

static int ready(void)
{
	return host_connected ? 0 : -ENOTCONN;
}

static int send_report(enum proto_report report, const uint8_t *data, size_t len)
{
	fprintf(reports, "%d", report);
	for (size_t i = 0; i < len; i++) {
		fprintf(reports, " %u", data[i]);
	}
	fprintf(reports, "\n");
	fflush(reports);
	return 0;
}

static void sleep_ms(uint32_t ms)
{
	(void)ms;
}

static int unpair(void)
{
	return 0;
}

static void status(char *out, size_t len)
{
	snprintf(out, len, "conn=%s sec=%d", host_connected ? "yes" : "no", host_connected ? 2 : 0);
}

static void hosts(struct proto_hosts *out)
{
	static const struct proto_host paired[] = {{"AA:BB:CC:DD:EE:01", "Pixel"}, {"AA:BB:CC:DD:EE:02", "iPad"}};

	out->count = 2;
	memcpy(out->list, paired, sizeof(paired));
	out->chosen = chosen;
	out->connected = host_connected ? (chosen < 0 ? 0 : chosen) : -1;
}

static int use(int index)
{
	chosen = index;
	return 0;
}

static const char *rx_src_name(enum proto_audio_src src)
{
	switch (src) {
	case AUDIO_SRC_AUTO: return "auto";
	case AUDIO_SRC_A2DP: return "a2dp";
	case AUDIO_SRC_HFP:  return "hfp";
	default:             return "off";
	}
}

static void audio_status(char *out, size_t len)
{
	snprintf(out, len, "a2dp=%s a2dp_rate=44100 a2dp_ch=2 hfp=%s hfp_rate=16000 rx=%s rx_ch=%d tx_ms=0",
		 host_connected ? "connected" : "idle",
		 !host_connected ? "idle" : (sco_active ? "audio" : "connected"),
		 rx_src_name(rx_src), rx_stereo ? 2 : 1);
}

static int audio_rx(enum proto_audio_src src, bool stereo)
{
	rx_src = src;
	rx_stereo = stereo;
	return 0;
}

static int audio_sco(bool on)
{
	if (!host_connected) {
		return -ENOTCONN;
	}
	sco_active = on;
	return 0;
}

static int audio_tx_clear(void)
{
	return 0;
}

static const struct proto_ops ops = {
	.ready = ready,
	.send = send_report,
	.sleep_ms = sleep_ms,
	.unpair = unpair,
	.status = status,
	.chip_id = "HOST",
	.hid_init_err = 0,
	.hosts = hosts,
	.use = use,
	.audio_status = audio_status,
	.audio_rx = audio_rx,
	.audio_sco = audio_sco,
	.audio_tx_clear = audio_tx_clear,
};

static void on_line(const char *line, void *ctx)
{
	(void)ctx;
	const char *reply = proto_handle(&ops, line);

	if (*reply) {
		dprintf(master_fd, "%s\n", reply);
	}
}

/* Loop back HFP TX audio frames as HFP RX when rx is active, so host tests verify C framing end-to-end. */
static void on_audio_frame(uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len, void *ctx)
{
	(void)ctx;
	if (chan == FRAME_CHAN_HFP_TX && (rx_src == AUDIO_SRC_AUTO || rx_src == AUDIO_SRC_HFP)) {
		uint8_t encoded[FRAME_MAX_PAYLOAD + FRAME_OVERHEAD];
		size_t n = frame_encode(encoded, sizeof(encoded), FRAME_CHAN_HFP_RX, meta, payload, len);

		if (n > 0) {
			ssize_t written = write(master_fd, encoded, n);
			(void)written;
		}
	}
}

int main(int argc, char **argv)
{
	char name[128];
	uint8_t chunk[512];
	struct frame_demux demux;
	int slave;

	if (argc != 3) {
		fprintf(stderr, "usage: fake_radio <report log> <host connected 0|1>\n");
		return 2;
	}
	reports = fopen(argv[1], "a");
	host_connected = atoi(argv[2]);
	if (!reports || openpty(&master_fd, &slave, name, NULL, NULL) != 0) {
		perror("fake_radio");
		return 1;
	}
	frame_demux_init(&demux, on_line, on_audio_frame, NULL);
	printf("%s\n", name);
	fflush(stdout);
	for (;;) {
		ssize_t n = read(master_fd, chunk, sizeof(chunk));

		if (n <= 0) {
			return 0;
		}
		frame_demux_feed(&demux, chunk, (size_t)n);
	}
}
