#include "bt_audio.h"
#include "frame.h"
#include "uart_link.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_a2dp_api.h"
#include "esp_avrc_api.h"
#include "esp_gap_bt_api.h"
#include "esp_hf_client_api.h"
#include "freertos/FreeRTOS.h"
#include "freertos/ringbuf.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#define RX_RINGBUF_BYTES  (32u * 1024u)
#define TX_RINGBUF_BYTES  (32u * 1024u)
#define RX_CHUNK_MAX      512u
#define AUDIO_TX_STACK    4096
#define AUDIO_TX_PRIO     5

struct rx_packet {
	uint8_t chan;
	uint8_t meta;
	uint16_t len;
	uint8_t pcm[RX_CHUNK_MAX];
};

enum a2dp_link_state { A2DP_IDLE = 0, A2DP_CONNECTED, A2DP_STREAMING };
enum hfp_link_state  { HFP_IDLE = 0,  HFP_CONNECTED,  HFP_AUDIO };

static SemaphoreHandle_t audio_lock;
static RingbufHandle_t rx_rb;
static RingbufHandle_t tx_rb;

static volatile enum a2dp_link_state a2dp_state;
static volatile uint32_t a2dp_rate = 44100;
static volatile uint8_t a2dp_ch = 2;
static uint8_t a2dp_peer[6];

static volatile enum hfp_link_state hfp_state;
static volatile uint32_t hfp_rate = 16000;
static uint8_t hfp_peer[6];

static volatile enum proto_audio_src rx_src = AUDIO_SRC_OFF;
static volatile bool rx_stereo;

static const char *a2dp_name(enum a2dp_link_state s)
{
	return s == A2DP_STREAMING ? "streaming" : s == A2DP_CONNECTED ? "connected" : "idle";
}

static const char *hfp_name(enum hfp_link_state s)
{
	return s == HFP_AUDIO ? "audio" : s == HFP_CONNECTED ? "connected" : "idle";
}

static const char *rx_name(enum proto_audio_src s)
{
	switch (s) {
	case AUDIO_SRC_AUTO: return "auto";
	case AUDIO_SRC_A2DP: return "a2dp";
	case AUDIO_SRC_HFP:  return "hfp";
	default:             return "off";
	}
}

static void enqueue_rx(uint8_t chan, uint8_t meta, const uint8_t *pcm, size_t len)
{
	if (!rx_rb || !len) {
		return;
	}
	size_t off = 0;

	while (off < len) {
		uint16_t chunk = (uint16_t)((len - off) > RX_CHUNK_MAX ? RX_CHUNK_MAX : (len - off));
		struct rx_packet pkt = {.chan = chan, .meta = meta, .len = chunk};

		memcpy(pkt.pcm, pcm + off, chunk);
		xRingbufferSend(rx_rb, &pkt, offsetof(struct rx_packet, pcm) + chunk, 0);
		off += chunk;
	}
}

static void audio_uart_tx_task(void *arg)
{
	(void)arg;
	for (;;) {
		size_t sz = 0;
		struct rx_packet *pkt = (struct rx_packet *)xRingbufferReceive(rx_rb, &sz, pdMS_TO_TICKS(50));

		if (!pkt) {
			continue;
		}
		if (rx_src != AUDIO_SRC_OFF && sz >= offsetof(struct rx_packet, pcm) + pkt->len) {
			uart_send_audio(pkt->chan, pkt->meta, pkt->pcm, pkt->len);
		}
		vRingbufferReturnItem(rx_rb, pkt);
	}
}

/* ---- A2DP Sink ---- */

static void parse_sbc_cfg(const esp_a2d_cie_sbc_t *sbc)
{
	uint32_t rate = 44100;

	if (sbc->samp_freq & ESP_A2D_SBC_CIE_SF_48K) {
		rate = 48000;
	} else if (sbc->samp_freq & ESP_A2D_SBC_CIE_SF_44K) {
		rate = 44100;
	} else if (sbc->samp_freq & ESP_A2D_SBC_CIE_SF_32K) {
		rate = 32000;
	} else if (sbc->samp_freq & ESP_A2D_SBC_CIE_SF_16K) {
		rate = 16000;
	}
	a2dp_rate = rate;
	a2dp_ch = (sbc->ch_mode == ESP_A2D_SBC_CIE_CH_MODE_MONO) ? 1 : 2;
}

static void a2dp_cb(esp_a2d_cb_event_t event, esp_a2d_cb_param_t *param)
{
	switch (event) {
	case ESP_A2D_CONNECTION_STATE_EVT:
		if (param->conn_stat.state == ESP_A2D_CONNECTION_STATE_CONNECTED) {
			memcpy(a2dp_peer, param->conn_stat.remote_bda, 6);
			a2dp_state = A2DP_CONNECTED;
			uart_say("evt a2dp=connected");
		} else if (param->conn_stat.state == ESP_A2D_CONNECTION_STATE_DISCONNECTED) {
			a2dp_state = A2DP_IDLE;
			uart_say("evt a2dp=idle");
		}
		break;
	case ESP_A2D_AUDIO_STATE_EVT:
		if (param->audio_stat.state == ESP_A2D_AUDIO_STATE_STARTED) {
			a2dp_state = A2DP_STREAMING;
			uart_say("evt a2dp=streaming");
		} else if (a2dp_state == A2DP_STREAMING) {
			a2dp_state = A2DP_CONNECTED;
			uart_say("evt a2dp=connected");
		}
		break;
	case ESP_A2D_AUDIO_CFG_EVT:
		if (param->audio_cfg.mcc.type == ESP_A2D_MCT_SBC) {
			parse_sbc_cfg(&param->audio_cfg.mcc.cie.sbc_info);
		}
		break;
	default:
		break;
	}
}

static void a2dp_data_cb(const uint8_t *data, uint32_t len)
{
	enum proto_audio_src src = rx_src;

	if (src == AUDIO_SRC_OFF || src == AUDIO_SRC_HFP) {
		return;
	}
	if (src == AUDIO_SRC_AUTO && hfp_state == HFP_AUDIO) {
		return;
	}
	uint32_t rate = a2dp_rate;
	uint8_t ch = a2dp_ch;

	if (!rx_stereo && ch == 2) {
		/* Downmix stereo 44.1/48 kHz -> mono 22.05/24 kHz so 921600 baud never overflows. */
		size_t stereo_frames = len / 4u;
		int16_t mono[RX_CHUNK_MAX / 2u];
		size_t pos = 0;

		while (pos < stereo_frames) {
			size_t batch = stereo_frames - pos;
			if (batch > RX_CHUNK_MAX) {
				batch = RX_CHUNK_MAX;
			}
			size_t out_n = audio_downmix_2x((const int16_t *)(data + pos * 4u), batch, mono);
			if (out_n > 0) {
				enqueue_rx(FRAME_CHAN_A2DP_RX, frame_meta(rate / 2u, false),
					   (const uint8_t *)mono, out_n * 2u);
			}
			pos += batch;
		}
		return;
	}
	enqueue_rx(FRAME_CHAN_A2DP_RX, frame_meta(rate, ch == 2), data, len);
}

/* ---- HFP Hands-Free (Voice over HCI) ---- */

static void hf_incoming_cb(const uint8_t *buf, uint32_t len)
{
	enum proto_audio_src src = rx_src;

	if (src == AUDIO_SRC_AUTO || src == AUDIO_SRC_HFP) {
		enqueue_rx(FRAME_CHAN_HFP_RX, frame_meta(hfp_rate, false), buf, len);
	}
	/* SCO is synchronous full-duplex: clock outgoing microphone frame on every incoming frame. */
	esp_hf_client_outgoing_data_ready();
}

static uint32_t hf_outgoing_cb(uint8_t *buf, uint32_t len)
{
	if (!tx_rb) {
		memset(buf, 0, len);
		return len;
	}
	uint32_t got = 0;

	/* Ringbuf bytebuf may wrap across the end; up to two reads fill the SCO frame cleanly. */
	while (got < len) {
		size_t n = 0;
		uint8_t *chunk = (uint8_t *)xRingbufferReceiveUpTo(tx_rb, &n, 0, len - got);

		if (!chunk || !n) {
			break;
		}
		memcpy(buf + got, chunk, n);
		vRingbufferReturnItem(tx_rb, chunk);
		got += (uint32_t)n;
	}
	if (got < len) {
		memset(buf + got, 0, len - got);
	}
	return len;
}

static void hf_client_cb(esp_hf_client_cb_event_t event, esp_hf_client_cb_param_t *param)
{
	switch (event) {
	case ESP_HF_CLIENT_CONNECTION_STATE_EVT:
		if (param->conn_stat.state == ESP_HF_CLIENT_CONNECTION_STATE_SLC_CONNECTED) {
			memcpy(hfp_peer, param->conn_stat.remote_bda, 6);
			hfp_state = HFP_CONNECTED;
			uart_say("evt hfp=connected");
		} else if (param->conn_stat.state == ESP_HF_CLIENT_CONNECTION_STATE_DISCONNECTED) {
			hfp_state = HFP_IDLE;
			uart_say("evt hfp=idle");
		}
		break;
	case ESP_HF_CLIENT_AUDIO_STATE_EVT:
		if (param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED_MSBC) {
			hfp_rate = 16000;
			hfp_state = HFP_AUDIO;
			esp_hf_client_register_data_callback(hf_incoming_cb, hf_outgoing_cb);
			uart_say("evt hfp=audio rate=16000");
		} else if (param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED) {
			hfp_rate = 8000;
			hfp_state = HFP_AUDIO;
			esp_hf_client_register_data_callback(hf_incoming_cb, hf_outgoing_cb);
			uart_say("evt hfp=audio rate=8000");
		} else if (param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_DISCONNECTED) {
			if (hfp_state == HFP_AUDIO) {
				hfp_state = HFP_CONNECTED;
			}
			uart_say("evt hfp=connected");
		}
		break;
	default:
		break;
	}
}

static void avrc_tg_cb(esp_avrc_tg_cb_event_t event, esp_avrc_tg_cb_param_t *param)
{
	(void)event;
	(void)param;
}

static void avrc_ct_cb(esp_avrc_ct_cb_event_t event, esp_avrc_ct_cb_param_t *param)
{
	(void)event;
	(void)param;
}

int bt_audio_init(void)
{
	audio_lock = xSemaphoreCreateMutex();
	rx_rb = xRingbufferCreate(RX_RINGBUF_BYTES, RINGBUF_TYPE_NOSPLIT);
	tx_rb = xRingbufferCreate(TX_RINGBUF_BYTES, RINGBUF_TYPE_BYTEBUF);
	if (!rx_rb || !tx_rb) {
		return -ENOMEM;
	}
	xTaskCreatePinnedToCore(audio_uart_tx_task, "audio_tx", AUDIO_TX_STACK, NULL, AUDIO_TX_PRIO, NULL, 1);

	esp_avrc_ct_init();
	esp_avrc_ct_register_callback(avrc_ct_cb);
	esp_avrc_tg_init();
	esp_avrc_tg_register_callback(avrc_tg_cb);

	esp_a2d_register_callback(a2dp_cb);
	esp_a2d_sink_register_data_callback(a2dp_data_cb);
	esp_err_t err = esp_a2d_sink_init();

	if (err != ESP_OK) {
		return (int)err;
	}
	esp_hf_client_register_callback(hf_client_cb);
	esp_hf_client_register_data_callback(hf_incoming_cb, hf_outgoing_cb);
	err = esp_hf_client_init();
	return (int)err;
}

void bt_audio_status(char *out, size_t len)
{
	uint32_t tx_bytes = 0;

	if (tx_rb) {
		size_t free_bytes = xRingbufferGetCurFreeSize(tx_rb);
		tx_bytes = free_bytes < TX_RINGBUF_BYTES ? (uint32_t)(TX_RINGBUF_BYTES - free_bytes) : 0u;
	}
	uint32_t rate = hfp_rate ? hfp_rate : 16000u;
	uint32_t tx_ms = (tx_bytes * 1000u) / (rate * 2u);

	snprintf(out, len, "a2dp=%s a2dp_rate=%lu a2dp_ch=%u hfp=%s hfp_rate=%lu rx=%s rx_ch=%d tx_ms=%lu",
		 a2dp_name(a2dp_state), (unsigned long)a2dp_rate, (unsigned int)a2dp_ch,
		 hfp_name(hfp_state), (unsigned long)hfp_rate,
		 rx_name(rx_src), rx_stereo ? 2 : 1, (unsigned long)tx_ms);
}

int bt_audio_rx(enum proto_audio_src src, bool stereo)
{
	rx_src = src;
	rx_stereo = stereo;
	return 0;
}

int bt_audio_sco(bool on)
{
	if (hfp_state == HFP_IDLE) {
		return -ENOTCONN;
	}
	esp_err_t err = on ? esp_hf_client_connect_audio(hfp_peer) : esp_hf_client_disconnect_audio(hfp_peer);

	return err == ESP_OK ? 0 : -EIO;
}

int bt_audio_tx_clear(void)
{
	if (!tx_rb) {
		return 0;
	}
	for (;;) {
		size_t n = 0;
		void *chunk = xRingbufferReceiveUpTo(tx_rb, &n, 0, 1024);

		if (!chunk || !n) {
			break;
		}
		vRingbufferReturnItem(tx_rb, chunk);
	}
	return 0;
}

void bt_audio_push_tx(const uint8_t *pcm, uint16_t len, uint32_t sample_rate)
{
	(void)sample_rate;
	if (!tx_rb || !len) {
		return;
	}
	xRingbufferSend(tx_rb, pcm, len, 0);
}

int bt_audio_unpair(void)
{
	if (a2dp_state != A2DP_IDLE) {
		esp_a2d_sink_disconnect(a2dp_peer);
	}
	if (hfp_state != HFP_IDLE) {
		esp_hf_client_disconnect(hfp_peer);
	}
	int count = esp_bt_gap_get_bond_device_num();

	if (count > 0) {
		esp_bd_addr_t *list = calloc((size_t)count, sizeof(*list));

		if (list) {
			if (esp_bt_gap_get_bond_device_list(&count, list) == ESP_OK) {
				for (int i = 0; i < count; i++) {
					esp_bt_gap_remove_bond_device(list[i]);
				}
			}
			free(list);
		}
	}
	return 0;
}
