#include "bt_audio.h"
#include "bt_hid.h"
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
#include "esp_timer.h"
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
/* A byte ring allows one outstanding receive: a second receiver gets nothing while the first holds its bytes. */
static SemaphoreHandle_t tx_take_lock;
static bool audio_started;

static volatile enum a2dp_link_state a2dp_state;
static volatile uint32_t a2dp_rate = 44100;
static volatile uint8_t a2dp_ch = 2;
static uint8_t a2dp_peer[6];

static volatile enum hfp_link_state hfp_state;
static volatile uint32_t hfp_rate = 16000;
static uint8_t hfp_peer[6];
static volatile bool call_active;
static volatile esp_hf_call_setup_status_t call_setup;

static bool audio_has_chosen;
static uint8_t audio_chosen_bda[6];

/* A phone that still holds the link the board dropped at reset refuses each page until its supervision timeout ends
 * that link, which can take 20 s (the default of the Bluetooth specification), so a failed attempt is tried again for
 * longer than that. */
#define FOLLOW_WINDOW_US (45LL * 1000 * 1000)
#define FOLLOW_RETRY_US  (3 * 1000 * 1000)
static esp_timer_handle_t follow_timer;
static int64_t follow_until;
static uint8_t follow_bda[6];
static bool follow_a2dp;
static bool follow_hfp;

static volatile enum proto_audio_src rx_src = AUDIO_SRC_OFF;
static uint32_t rx_drops;
static uint32_t tx_drops;

static const char *a2dp_name(enum a2dp_link_state s)
{
	return s == A2DP_STREAMING ? "streaming" : s == A2DP_CONNECTED ? "connected" : "idle";
}

static const char *call_name(void)
{
	if (call_active) {
		return "active";
	}
	return call_setup == ESP_HF_CALL_SETUP_STATUS_IDLE ? "idle"
	       : call_setup == ESP_HF_CALL_SETUP_STATUS_INCOMING ? "incoming" : "outgoing";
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

static void format_bda(const uint8_t bda[6], char out[PROTO_ADDR_LEN + 1])
{
	snprintf(out, PROTO_ADDR_LEN + 1, "%02X:%02X:%02X:%02X:%02X:%02X",
		 bda[0], bda[1], bda[2], bda[3], bda[4], bda[5]);
}

static bool is_classic_bonded(const uint8_t bda[6])
{
	int count = esp_bt_gap_get_bond_device_num();

	if (count <= 0) {
		return false;
	}
	esp_bd_addr_t *list = calloc((size_t)count, sizeof(*list));

	if (!list) {
		return false;
	}
	bool found = false;

	if (esp_bt_gap_get_bond_device_list(&count, list) == ESP_OK) {
		for (int i = 0; i < count; i++) {
			if (memcmp(list[i], bda, 6) == 0) {
				found = true;
				break;
			}
		}
	}
	free(list);
	return found;
}

static bool peer_allowed(const uint8_t remote_bda[6])
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool chosen = audio_has_chosen;
	uint8_t wanted[6];
	memcpy(wanted, audio_chosen_bda, 6);
	xSemaphoreGive(audio_lock);

	if (!chosen || memcmp(remote_bda, wanted, 6) == 0) {
		return true;
	}
	if (is_classic_bonded(wanted)) {
		return false;
	}
	/* The chosen host has no Classic bond yet: still keep out every other host paired over LE. */
	return !bt_hid_is_bonded(remote_bda);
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
		if (xRingbufferSend(rx_rb, &pkt, offsetof(struct rx_packet, pcm) + chunk, 0) != pdTRUE) {
			__atomic_fetch_add(&rx_drops, 1u, __ATOMIC_RELAXED);
		}
		off += chunk;
	}
}

static void audio_uart_tx_task(void *arg)
{
	(void)arg;
	uint32_t told_drops = 0;

	for (;;) {
		size_t sz = 0;
		struct rx_packet *pkt = (struct rx_packet *)xRingbufferReceive(rx_rb, &sz, pdMS_TO_TICKS(50));
		uint32_t drops = __atomic_load_n(&rx_drops, __ATOMIC_RELAXED);

		if (drops != told_drops && rx_src != AUDIO_SRC_OFF) {
			told_drops = drops;
			uart_say("evt rx_drop=%lu", (unsigned long)drops);
		}
		if (!pkt) {
			continue;
		}
		if (rx_src != AUDIO_SRC_OFF && sz >= offsetof(struct rx_packet, pcm) + pkt->len) {
			uart_send_audio(pkt->chan, pkt->meta, pkt->pcm, pkt->len);
		}
		vRingbufferReturnItem(rx_rb, pkt);
	}
}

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

/* Call with audio_lock held. A timer callback that already runs finds the window closed and pages nobody. */
static void follow_stop(void)
{
	follow_until = 0;
	follow_a2dp = follow_hfp = false;
	esp_timer_stop(follow_timer);
}

static void follow_connect(bool a2dp, bool hfp)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool go = esp_timer_get_time() < follow_until;
	esp_bd_addr_t peer;

	if (go) {
		memcpy(peer, follow_bda, 6);
		a2dp = a2dp && a2dp_state == A2DP_IDLE;
		hfp = hfp && hfp_state == HFP_IDLE;
	}
	xSemaphoreGive(audio_lock);

	if (!go || !peer_allowed(peer)) {
		return;
	}
	if (a2dp) {
		esp_a2d_sink_connect(peer);
	}
	if (hfp) {
		esp_hf_client_connect(peer);
	}
}

static void follow_retry(void *arg)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	/* A page takes radio time from an open voice channel, so the retry waits until the channel closes. */
	bool on_air = hfp_state == HFP_AUDIO && esp_timer_get_time() < follow_until;
	bool a2dp = follow_a2dp;
	bool hfp = follow_hfp;

	if (!on_air) {
		follow_a2dp = follow_hfp = false;
	}
	xSemaphoreGive(audio_lock);
	if (on_air) {
		esp_timer_start_once(follow_timer, FOLLOW_RETRY_US);
		return;
	}
	follow_connect(a2dp, hfp);
}

/* An attempt the board started failed, not a link that dropped. */
static void follow_failed(const uint8_t bda[6], bool a2dp)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool retry = esp_timer_get_time() < follow_until && memcmp(bda, follow_bda, 6) == 0;

	if (retry) {
		if (a2dp) {
			follow_a2dp = true;
		} else {
			follow_hfp = true;
		}
	}
	xSemaphoreGive(audio_lock);

	if (retry && !esp_timer_is_active(follow_timer)) {
		esp_timer_start_once(follow_timer, FOLLOW_RETRY_US);
	}
}

static void a2dp_cb(esp_a2d_cb_event_t event, esp_a2d_cb_param_t *param)
{
	switch (event) {
	case ESP_A2D_CONNECTION_STATE_EVT:
		if (param->conn_stat.state == ESP_A2D_CONNECTION_STATE_CONNECTED) {
			if (!peer_allowed(param->conn_stat.remote_bda)) {
				esp_a2d_sink_disconnect(param->conn_stat.remote_bda);
				break;
			}
			xSemaphoreTake(audio_lock, portMAX_DELAY);
			memcpy(a2dp_peer, param->conn_stat.remote_bda, 6);
			a2dp_state = A2DP_CONNECTED;
			xSemaphoreGive(audio_lock);
			uart_say("evt a2dp=connected");
		} else if (param->conn_stat.state == ESP_A2D_CONNECTION_STATE_DISCONNECTED) {
			bool dropped_active = false;

			xSemaphoreTake(audio_lock, portMAX_DELAY);
			if (a2dp_state != A2DP_IDLE && memcmp(a2dp_peer, param->conn_stat.remote_bda, 6) == 0) {
				a2dp_state = A2DP_IDLE;
				dropped_active = true;
			}
			xSemaphoreGive(audio_lock);
			if (dropped_active) {
				uart_say("evt a2dp=idle");
			} else {
				follow_failed(param->conn_stat.remote_bda, true);
			}
		}
		break;
	case ESP_A2D_AUDIO_STATE_EVT:
		if (param->audio_stat.state == ESP_A2D_AUDIO_STATE_STARTED) {
			xSemaphoreTake(audio_lock, portMAX_DELAY);
			a2dp_state = A2DP_STREAMING;
			xSemaphoreGive(audio_lock);
			uart_say("evt a2dp=streaming");
		} else {
			bool was_streaming = false;

			xSemaphoreTake(audio_lock, portMAX_DELAY);
			if (a2dp_state == A2DP_STREAMING) {
				a2dp_state = A2DP_CONNECTED;
				was_streaming = true;
			}
			xSemaphoreGive(audio_lock);
			if (was_streaming) {
				uart_say("evt a2dp=connected");
			}
		}
		break;
	case ESP_A2D_PROF_STATE_EVT:
		if (param->a2d_prof_stat.init_state == ESP_A2D_INIT_SUCCESS) {
			/* The host decodes 8 subbands only, which is what phones send. */
			esp_a2d_mcc_t sbc = {
				.type = ESP_A2D_MCT_SBC,
				.cie.sbc_info = {
					.samp_freq = ESP_A2D_SBC_CIE_SF_44K | ESP_A2D_SBC_CIE_SF_48K,
					.ch_mode = ESP_A2D_SBC_CIE_CH_MODE_MONO | ESP_A2D_SBC_CIE_CH_MODE_DUAL_CHANNEL |
						   ESP_A2D_SBC_CIE_CH_MODE_STEREO | ESP_A2D_SBC_CIE_CH_MODE_JOINT_STEREO,
					.block_len = ESP_A2D_SBC_CIE_BLOCK_LEN_4 | ESP_A2D_SBC_CIE_BLOCK_LEN_8 |
						     ESP_A2D_SBC_CIE_BLOCK_LEN_12 | ESP_A2D_SBC_CIE_BLOCK_LEN_16,
					.num_subbands = ESP_A2D_SBC_CIE_NUM_SUBBANDS_8,
					.alloc_mthd = ESP_A2D_SBC_CIE_ALLOC_MTHD_SNR | ESP_A2D_SBC_CIE_ALLOC_MTHD_LOUDNESS,
					.min_bitpool = 2,
					.max_bitpool = 53,
				},
			};

			esp_a2d_sink_register_stream_endpoint(0, &sbc);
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

static void a2dp_data_cb(esp_a2d_conn_hdl_t conn, esp_a2d_audio_buff_t *buf)
{
	enum proto_audio_src src = rx_src;

	(void)conn;
	if (src == AUDIO_SRC_A2DP || (src == AUDIO_SRC_AUTO && hfp_state != HFP_AUDIO)) {
		enqueue_rx(FRAME_CHAN_A2DP_RX, frame_meta(a2dp_rate, a2dp_ch == 2), buf->data, buf->data_len);
	}
	esp_a2d_audio_buff_free(buf);
}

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
	uint32_t got = 0;

	/* The stack's task must not wait: while a clear holds the ring, this frame is silence, as the clear wants. */
	if (tx_rb && xSemaphoreTake(tx_take_lock, 0) == pdTRUE) {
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
		xSemaphoreGive(tx_take_lock);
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
			if (!peer_allowed(param->conn_stat.remote_bda)) {
				esp_hf_client_disconnect(param->conn_stat.remote_bda);
				break;
			}
			xSemaphoreTake(audio_lock, portMAX_DELAY);
			memcpy(hfp_peer, param->conn_stat.remote_bda, 6);
			hfp_state = HFP_CONNECTED;
			xSemaphoreGive(audio_lock);
			uart_say("evt hfp=connected");
		} else if (param->conn_stat.state == ESP_HF_CLIENT_CONNECTION_STATE_DISCONNECTED) {
			bool dropped_active = false;

			xSemaphoreTake(audio_lock, portMAX_DELAY);
			if (hfp_state != HFP_IDLE && memcmp(hfp_peer, param->conn_stat.remote_bda, 6) == 0) {
				hfp_state = HFP_IDLE;
				call_active = false;
				call_setup = ESP_HF_CALL_SETUP_STATUS_IDLE;
				dropped_active = true;
			}
			xSemaphoreGive(audio_lock);
			if (dropped_active) {
				uart_say("evt hfp=idle");
			} else {
				follow_failed(param->conn_stat.remote_bda, false);
			}
		}
		break;
	case ESP_HF_CLIENT_AUDIO_STATE_EVT:
		if (param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED_MSBC ||
		    param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED) {
			uint32_t rate = param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED_MSBC ? 16000 : 8000;

			/* Microphone sound that a client queued for an earlier voice channel must not start this one. */
			bt_audio_tx_clear();
			xSemaphoreTake(audio_lock, portMAX_DELAY);
			hfp_rate = rate;
			hfp_state = HFP_AUDIO;
			xSemaphoreGive(audio_lock);
			esp_hf_client_register_data_callback(hf_incoming_cb, hf_outgoing_cb);
			uart_say("evt hfp=audio rate=%lu", (unsigned long)rate);
		} else if (param->audio_stat.state == ESP_HF_CLIENT_AUDIO_STATE_DISCONNECTED) {
			xSemaphoreTake(audio_lock, portMAX_DELAY);
			bool was_audio = hfp_state == HFP_AUDIO;

			if (was_audio) {
				hfp_state = HFP_CONNECTED;
			}
			xSemaphoreGive(audio_lock);
			/* The event also comes with no open voice channel, as after the hands-free link went idle. */
			if (was_audio) {
				uart_say("evt hfp=connected");
			}
		}
		break;
	case ESP_HF_CLIENT_CIND_CALL_EVT:
		call_active = param->call.status == ESP_HF_CALL_STATUS_CALL_IN_PROGRESS;
		break;
	case ESP_HF_CLIENT_CIND_CALL_SETUP_EVT:
		call_setup = param->call_setup.status;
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

void bt_audio_prepare(void)
{
	if (!audio_lock) {
		audio_lock = xSemaphoreCreateMutex();
	}
}

int bt_audio_init(void)
{
	bt_audio_prepare();
	tx_take_lock = xSemaphoreCreateMutex();
	rx_rb = xRingbufferCreate(RX_RINGBUF_BYTES, RINGBUF_TYPE_NOSPLIT);
	tx_rb = tx_take_lock ? xRingbufferCreate(TX_RINGBUF_BYTES, RINGBUF_TYPE_BYTEBUF) : NULL;
	if (!rx_rb || !tx_rb) {
		return -ENOMEM;
	}
	xTaskCreatePinnedToCore(audio_uart_tx_task, "audio_tx", AUDIO_TX_STACK, NULL, AUDIO_TX_PRIO, NULL, 1);
	const esp_timer_create_args_t follow_args = {.callback = follow_retry, .name = "audio_follow"};

	if (esp_timer_create(&follow_args, &follow_timer) != ESP_OK) {
		return -ENOMEM;
	}

	esp_avrc_ct_init();
	esp_avrc_ct_register_callback(avrc_ct_cb);
	esp_avrc_tg_init();
	esp_avrc_tg_register_callback(avrc_tg_cb);

	esp_a2d_register_callback(a2dp_cb);
	esp_a2d_sink_register_audio_data_callback(a2dp_data_cb);
	esp_err_t err = esp_a2d_sink_init();

	if (err != ESP_OK) {
		return (int)err;
	}
	esp_hf_client_register_callback(hf_client_cb);
	esp_hf_client_register_data_callback(hf_incoming_cb, hf_outgoing_cb);
	err = esp_hf_client_init();
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	audio_started = (err == ESP_OK);
	xSemaphoreGive(audio_lock);
	return (int)err;
}

void bt_audio_set_chosen(bool active, const uint8_t bda[6])
{
	bool started = false;
	bool has_a2dp = false;
	bool has_hfp = false;
	uint8_t cur_a2dp[6];
	uint8_t cur_hfp[6];

	xSemaphoreTake(audio_lock, portMAX_DELAY);
	audio_has_chosen = active && bda != NULL;
	if (audio_has_chosen) {
		memcpy(audio_chosen_bda, bda, 6);
	}
	/* The board must not page the old host back; a caller that keeps a connected host follows it again. */
	follow_stop();
	started = audio_started;
	has_a2dp = a2dp_state != A2DP_IDLE;
	has_hfp = hfp_state != HFP_IDLE;
	memcpy(cur_a2dp, a2dp_peer, 6);
	memcpy(cur_hfp, hfp_peer, 6);
	xSemaphoreGive(audio_lock);

	if (!started || !active) {
		return;
	}
	if (has_a2dp && !peer_allowed(cur_a2dp)) {
		esp_a2d_sink_disconnect(cur_a2dp);
	}
	if (has_hfp && !peer_allowed(cur_hfp)) {
		esp_hf_client_disconnect(cur_hfp);
	}
}

/* A headset pages its phone back; with HID up, the board opens audio to the same phone if it paired its Classic side. */
void bt_audio_follow(const uint8_t bda[6])
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool started = audio_started;
	xSemaphoreGive(audio_lock);

	if (!started || !is_classic_bonded(bda) || !peer_allowed(bda)) {
		return;
	}
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	memcpy(follow_bda, bda, 6);
	follow_until = esp_timer_get_time() + FOLLOW_WINDOW_US;
	bool on_air = hfp_state == HFP_AUDIO;

	follow_a2dp = follow_hfp = on_air;
	xSemaphoreGive(audio_lock);
	if (!on_air) {
		follow_connect(true, true);
	} else if (!esp_timer_is_active(follow_timer)) {
		/* As in follow_retry: no page while a voice channel is open. */
		esp_timer_start_once(follow_timer, FOLLOW_RETRY_US);
	}
}

void bt_audio_status(char *out, size_t len)
{
	enum a2dp_link_state a_st;
	enum hfp_link_state h_st;
	char peer[PROTO_ADDR_LEN + 1] = "none";

	xSemaphoreTake(audio_lock, portMAX_DELAY);
	a_st = a2dp_state;
	h_st = hfp_state;
	if (h_st != HFP_IDLE) {
		format_bda(hfp_peer, peer);
	} else if (a_st != A2DP_IDLE) {
		format_bda(a2dp_peer, peer);
	}
	xSemaphoreGive(audio_lock);

	uint32_t tx_bytes = 0;

	if (tx_rb) {
		size_t free_bytes = xRingbufferGetCurFreeSize(tx_rb);
		tx_bytes = free_bytes < TX_RINGBUF_BYTES ? (uint32_t)(TX_RINGBUF_BYTES - free_bytes) : 0u;
	}
	uint32_t rate = hfp_rate ? hfp_rate : 16000u;
	uint32_t tx_ms = (tx_bytes * 1000u) / (rate * 2u);
	unsigned long rd = (unsigned long)__atomic_load_n(&rx_drops, __ATOMIC_RELAXED);
	unsigned long td = (unsigned long)__atomic_load_n(&tx_drops, __ATOMIC_RELAXED);

	snprintf(out, len,
		 "a2dp=%s a2dp_rate=%lu a2dp_ch=%u hfp=%s hfp_rate=%lu rx=%s tx_ms=%lu rx_drop=%lu tx_drop=%lu peer=%s call=%s",
		 a2dp_name(a_st), (unsigned long)a2dp_rate, (unsigned int)a2dp_ch,
		 hfp_name(h_st), (unsigned long)hfp_rate,
		 rx_name(rx_src), (unsigned long)tx_ms, rd, td, peer, call_name());
}

int bt_audio_rx(enum proto_audio_src src)
{
	rx_src = src;
	return 0;
}

int bt_audio_sco(bool on)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool connected = audio_started && hfp_state != HFP_IDLE;
	uint8_t peer[6];
	memcpy(peer, hfp_peer, 6);
	xSemaphoreGive(audio_lock);

	if (!connected) {
		return -ENOTCONN;
	}
	esp_err_t err = on ? esp_hf_client_connect_audio(peer) : esp_hf_client_disconnect_audio(peer);

	return err == ESP_OK ? 0 : -EIO;
}

int bt_audio_call(enum proto_call cmd, const char *arg)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool connected = audio_started && hfp_state != HFP_IDLE;
	xSemaphoreGive(audio_lock);

	if (!connected) {
		return -ENOTCONN;
	}
	esp_err_t err = ESP_OK;

	switch (cmd) {
	case CALL_ASSISTANT_ON:
		err = esp_hf_client_start_voice_recognition();
		break;
	case CALL_ASSISTANT_OFF:
		err = esp_hf_client_stop_voice_recognition();
		break;
	case CALL_DIAL:
		err = esp_hf_client_dial(arg);
		break;
	case CALL_ANSWER:
		err = esp_hf_client_answer_call();
		break;
	case CALL_END:
		err = esp_hf_client_reject_call();
		break;
	case CALL_TONES:
		for (; *arg && err == ESP_OK; arg++) {
			err = esp_hf_client_send_dtmf(*arg);
		}
		break;
	}
	return err == ESP_OK ? 0 : -EIO;
}

int bt_audio_tx_clear(void)
{
	if (!tx_rb) {
		return 0;
	}
	xSemaphoreTake(tx_take_lock, portMAX_DELAY);
	/* The serial task can add sound during the clear; one ring of bytes bounds the loop. */
	for (size_t cleared = 0; cleared < TX_RINGBUF_BYTES;) {
		size_t n = 0;
		void *chunk = xRingbufferReceiveUpTo(tx_rb, &n, 0, TX_RINGBUF_BYTES - cleared);

		if (!chunk || !n) {
			break;
		}
		vRingbufferReturnItem(tx_rb, chunk);
		cleared += n;
	}
	xSemaphoreGive(tx_take_lock);
	return 0;
}

void bt_audio_push_tx(const uint8_t *pcm, uint16_t len, uint32_t sample_rate)
{
	(void)sample_rate;
	if (!tx_rb || !len) {
		return;
	}
	if (xRingbufferSend(tx_rb, pcm, len, 0) != pdTRUE) {
		__atomic_fetch_add(&tx_drops, 1u, __ATOMIC_RELAXED);
	}
}

void bt_audio_forget(const uint8_t bda[6])
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool started = audio_started;
	bool has_a2dp = a2dp_state != A2DP_IDLE && memcmp(a2dp_peer, bda, 6) == 0;
	bool has_hfp = hfp_state != HFP_IDLE && memcmp(hfp_peer, bda, 6) == 0;
	esp_bd_addr_t peer;

	memcpy(peer, bda, 6);
	if (memcmp(follow_bda, bda, 6) == 0) {
		follow_stop();
	}
	xSemaphoreGive(audio_lock);

	if (!started) {
		return;
	}
	if (has_a2dp) {
		esp_a2d_sink_disconnect(peer);
	}
	if (has_hfp) {
		esp_hf_client_disconnect(peer);
	}
	esp_bt_gap_remove_bond_device(peer);
}

int bt_audio_unpair(void)
{
	xSemaphoreTake(audio_lock, portMAX_DELAY);
	bool started = audio_started;
	bool has_a2dp = a2dp_state != A2DP_IDLE;
	bool has_hfp = hfp_state != HFP_IDLE;
	uint8_t cur_a2dp[6];
	uint8_t cur_hfp[6];
	memcpy(cur_a2dp, a2dp_peer, 6);
	memcpy(cur_hfp, hfp_peer, 6);
	audio_has_chosen = false;
	follow_stop();
	xSemaphoreGive(audio_lock);

	if (!started) {
		return 0;
	}
	if (has_a2dp) {
		esp_a2d_sink_disconnect(cur_a2dp);
	}
	if (has_hfp) {
		esp_hf_client_disconnect(cur_hfp);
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
