/* Serves main/proto.c + main/frame.c on a pty with a separate command worker (mirroring uart_link.c). */
#include "../main/frame.h"
#include "../main/proto.h"

#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <unistd.h>
#ifdef __APPLE__
#include <util.h>
#else
#include <pty.h>
#endif

#define CMD_Q_CAP 16

static FILE *reports;
static int host_connected;
static int real_sleep;
static int master_fd = -1;
static int chosen = -1;
static enum proto_audio_src rx_src = AUDIO_SRC_OFF;
static bool sco_active;
static const char *call_state = "idle";

static pthread_mutex_t write_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t q_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t q_ready = PTHREAD_COND_INITIALIZER;
static char cmd_q[CMD_Q_CAP][FRAME_LINE_MAX + 1];
static size_t q_head, q_tail, q_count;
static bool q_closed;

static void write_locked(const void *buf, size_t len)
{
	pthread_mutex_lock(&write_lock);
	ssize_t ignored = write(master_fd, buf, len);
	(void)ignored;
	pthread_mutex_unlock(&write_lock);
}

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
	if (real_sleep && ms > 0) {
		usleep(ms * 1000u);
	}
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

static int host_index(const uint8_t addr[6])
{
	struct proto_hosts h;
	char text[PROTO_ADDR_LEN + 1];

	hosts(&h);
	snprintf(text, sizeof(text), "%02X:%02X:%02X:%02X:%02X:%02X", addr[0], addr[1], addr[2], addr[3], addr[4],
		 addr[5]);
	for (int i = 0; i < h.count; i++) {
		if (strcmp(h.list[i].addr, text) == 0) {
			return i;
		}
	}
	return -1;
}

static int use(const uint8_t *addr)
{
	int index = addr ? host_index(addr) : -1;

	if (addr && index < 0) {
		return -ENOENT;
	}
	chosen = index;
	return 0;
}

static int forget(const uint8_t addr[6])
{
	return host_index(addr) < 0 ? -ENOENT : 0;
}

static int pair(void)
{
	chosen = -1;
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
	struct proto_hosts h;

	hosts(&h);
	const char *peer = h.connected >= 0 ? h.list[h.connected].addr : "none";

	snprintf(out, len,
		 "a2dp=%s a2dp_rate=44100 a2dp_ch=2 hfp=%s hfp_rate=16000 rx=%s tx_ms=0 rx_drop=0 tx_drop=0 peer=%s call=%s",
		 host_connected ? "connected" : "idle",
		 !host_connected ? "idle" : (sco_active ? "audio" : "connected"),
		 rx_src_name(rx_src), peer, call_state);
}

static int audio_rx(enum proto_audio_src src)
{
	rx_src = src;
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

static int call(enum proto_call cmd, const char *arg)
{
	(void)arg;
	if (!host_connected) {
		return -ENOTCONN;
	}
	switch (cmd) {
	case CALL_ASSISTANT_ON:
	case CALL_ASSISTANT_OFF:
		sco_active = cmd == CALL_ASSISTANT_ON;
		break;
	case CALL_DIAL:
		call_state = "outgoing";
		break;
	case CALL_ANSWER:
		call_state = "active";
		break;
	case CALL_END:
		call_state = "idle";
		break;
	case CALL_TONES:
		break;
	}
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
	.pair = pair,
	.forget = forget,
	.audio_status = audio_status,
	.audio_rx = audio_rx,
	.audio_sco = audio_sco,
	.audio_tx_clear = audio_tx_clear,
	.call = call,
};

static void *cmd_worker(void *arg)
{
	(void)arg;
	char line[FRAME_LINE_MAX + 1];

	for (;;) {
		pthread_mutex_lock(&q_lock);
		while (q_count == 0 && !q_closed) {
			pthread_cond_wait(&q_ready, &q_lock);
		}
		if (q_count == 0 && q_closed) {
			pthread_mutex_unlock(&q_lock);
			return NULL;
		}
		memcpy(line, cmd_q[q_head], sizeof(line));
		q_head = (q_head + 1) % CMD_Q_CAP;
		q_count--;
		pthread_mutex_unlock(&q_lock);

		const char *reply = proto_handle(&ops, line);

		if (*reply) {
			char out[PROTO_REPLY_MAX + 32];
			int n = snprintf(out, sizeof(out), "%s\n", reply);

			if (n > 0) {
				write_locked(out, (size_t)n < sizeof(out) ? (size_t)n : sizeof(out) - 1);
			}
		}
	}
}

static void on_line(const char *line, void *ctx)
{
	(void)ctx;
	pthread_mutex_lock(&q_lock);
	if (q_count < CMD_Q_CAP) {
		strncpy(cmd_q[q_tail], line, FRAME_LINE_MAX);
		cmd_q[q_tail][FRAME_LINE_MAX] = '\0';
		q_tail = (q_tail + 1) % CMD_Q_CAP;
		q_count++;
		pthread_cond_signal(&q_ready);
	}
	pthread_mutex_unlock(&q_lock);
}

/* Loop back HFP TX audio frames as HFP RX when rx is active, so host tests verify C framing end-to-end. */
static void on_audio_frame(uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len, void *ctx)
{
	(void)ctx;
	if (chan == FRAME_CHAN_HFP_TX && (rx_src == AUDIO_SRC_AUTO || rx_src == AUDIO_SRC_HFP)) {
		uint8_t encoded[FRAME_MAX_PAYLOAD + FRAME_OVERHEAD];
		size_t n = frame_encode(encoded, sizeof(encoded), FRAME_CHAN_HFP_RX, meta, payload, len);

		if (n > 0) {
			write_locked(encoded, n);
		}
	}
}

int main(int argc, char **argv)
{
	char name[128];
	uint8_t chunk[512];
	struct frame_demux demux;
	pthread_t worker;
	int slave;

	if (argc != 3) {
		fprintf(stderr, "usage: fake_radio <report log> <host connected 0|1>\n");
		return 2;
	}
	reports = fopen(argv[1], "a");
	host_connected = atoi(argv[2]);
	real_sleep = getenv("FAKE_RADIO_SLEEP") != NULL;
	if (!reports || openpty(&master_fd, &slave, name, NULL, NULL) != 0) {
		perror("fake_radio");
		return 1;
	}
	pthread_create(&worker, NULL, cmd_worker, NULL);
	frame_demux_init(&demux, on_line, on_audio_frame, NULL);
	printf("%s\n", name);
	fflush(stdout);
	for (;;) {
		fd_set rfds;
		struct timeval tv = {.tv_sec = 0, .tv_usec = 50000};

		FD_ZERO(&rfds);
		FD_SET(master_fd, &rfds);
		int ready_fd = select(master_fd + 1, &rfds, NULL, NULL, &tv);

		if (ready_fd == 0) {
			frame_demux_flush(&demux);
			continue;
		}
		if (ready_fd < 0 && errno == EINTR) {
			continue;
		}
		ssize_t n = ready_fd > 0 ? read(master_fd, chunk, sizeof(chunk)) : -1;

		if (n <= 0) {
			pthread_mutex_lock(&q_lock);
			q_closed = true;
			pthread_cond_signal(&q_ready);
			pthread_mutex_unlock(&q_lock);
			pthread_join(worker, NULL);
			return 0;
		}
		frame_demux_feed(&demux, chunk, (size_t)n);
	}
}
