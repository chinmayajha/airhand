#include "uart_link.h"
#include "frame.h"

#include <ctype.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "driver/uart.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "soc/uart_pins.h"

#define UART_PORT       UART_NUM_0
#define UART_RX_BUF     8192
#define UART_TX_BUF     4096
#define RX_READ_CHUNK   256
#define RX_TASK_STACK   4096
#define RX_TASK_PRIO    6
#define CMD_TASK_STACK  4096
#define CMD_TASK_PRIO   5
#define CMD_QUEUE_LEN   8

static SemaphoreHandle_t tx_lock;
static QueueHandle_t cmd_queue;
static const struct proto_ops *proto_ops_ref;
static uart_audio_tx_cb audio_tx_cb;

static void write_all(const uint8_t *data, size_t len)
{
	if (!tx_lock || !len) {
		return;
	}
	xSemaphoreTake(tx_lock, portMAX_DELAY);
	uart_write_bytes(UART_PORT, data, len);
	xSemaphoreGive(tx_lock);
}

void uart_say(const char *fmt, ...)
{
	char line[PROTO_REPLY_MAX + 24];
	va_list args;

	va_start(args, fmt);
	int n = vsnprintf(line, sizeof(line) - 1, fmt, args);
	va_end(args);
	if (n <= 0) {
		return;
	}
	size_t len = (size_t)n >= sizeof(line) - 1 ? sizeof(line) - 2 : (size_t)n;
	line[len++] = '\n';
	write_all((const uint8_t *)line, len);
}

void uart_send_audio(uint8_t chan, uint8_t meta, const uint8_t *pcm, uint16_t len)
{
	uint8_t buf[FRAME_MAX_PAYLOAD + FRAME_OVERHEAD];
	size_t n = frame_encode(buf, sizeof(buf), chan, meta, pcm, len);

	if (n > 0) {
		write_all(buf, n);
	}
}

static void reply_busy(const char *line)
{
	while (*line == ' ') {
		line++;
	}
	const char *space = strchr(line, ' ');
	size_t id_len = space ? (size_t)(space - line) : 0;
	bool numeric = id_len > 0 && id_len <= 10;

	for (size_t i = 0; numeric && i < id_len; i++) {
		numeric = isdigit((unsigned char)line[i]) != 0;
	}
	if (numeric) {
		uart_say("%.*s err busy", (int)id_len, line);
	} else {
		uart_say("0 err busy");
	}
}

/* Never run blocking proto commands in uart_rx_task so audio TX frames keep draining at line rate. */
static void on_line(const char *line, void *ctx)
{
	(void)ctx;
	if (!cmd_queue || !proto_ops_ref) {
		return;
	}
	char item[FRAME_LINE_MAX + 1];

	strncpy(item, line, FRAME_LINE_MAX);
	item[FRAME_LINE_MAX] = '\0';
	if (xQueueSend(cmd_queue, item, 0) != pdTRUE) {
		reply_busy(item);
	}
}

static void on_frame(uint8_t chan, uint8_t meta, const uint8_t *payload, uint16_t len, void *ctx)
{
	(void)ctx;
	if (chan == FRAME_CHAN_HFP_TX && audio_tx_cb && len > 0) {
		audio_tx_cb(payload, len, frame_rate_hz(meta & FRAME_META_RATE_MASK));
	}
}

static void uart_cmd_task(void *arg)
{
	(void)arg;
	char line[FRAME_LINE_MAX + 1];

	for (;;) {
		if (xQueueReceive(cmd_queue, line, portMAX_DELAY) == pdTRUE && proto_ops_ref) {
			const char *reply = proto_handle(proto_ops_ref, line);

			if (*reply) {
				uart_say("%s", reply);
			}
		}
	}
}

static void uart_rx_task(void *arg)
{
	(void)arg;
	static struct frame_demux demux;
	uint8_t chunk[RX_READ_CHUNK];
	unsigned int idle_ticks = 0;

	frame_demux_init(&demux, on_line, on_frame, NULL);
	for (;;) {
		int n = uart_read_bytes(UART_PORT, chunk, sizeof(chunk), pdMS_TO_TICKS(20));

		if (n > 0) {
			idle_ticks = 0;
			frame_demux_feed(&demux, chunk, (size_t)n);
		} else if (++idle_ticks >= 5u) {
			idle_ticks = 0;
			frame_demux_flush(&demux);
		}
	}
}

void uart_link_init(const struct proto_ops *ops, uart_audio_tx_cb on_audio_tx)
{
	proto_ops_ref = ops;
	audio_tx_cb = on_audio_tx;
	tx_lock = xSemaphoreCreateMutex();
	cmd_queue = xQueueCreate(CMD_QUEUE_LEN, FRAME_LINE_MAX + 1);

	const uart_config_t cfg = {
		.baud_rate = AIRHAND_UART_BAUD,
		.data_bits = UART_DATA_8_BITS,
		.parity = UART_PARITY_DISABLE,
		.stop_bits = UART_STOP_BITS_1,
		.flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
		.source_clk = UART_SCLK_DEFAULT,
	};
	uart_driver_install(UART_PORT, UART_RX_BUF, UART_TX_BUF, 0, NULL, 0);
	uart_param_config(UART_PORT, &cfg);
	uart_set_pin(UART_PORT, U0TXD_GPIO_NUM, U0RXD_GPIO_NUM, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
	uart_flush_input(UART_PORT);
}

void uart_say_and_restart(const char *line)
{
	/* The lock is never given back, so no audio frame can start after the line and be cut by the restart. */
	xSemaphoreTake(tx_lock, portMAX_DELAY);
	uart_write_bytes(UART_PORT, line, strlen(line));
	uart_write_bytes(UART_PORT, "\n", 1);
	uart_wait_tx_done(UART_PORT, pdMS_TO_TICKS(100));
	esp_restart();
}

void uart_link_start(void)
{
	xTaskCreatePinnedToCore(uart_cmd_task, "uart_cmd", CMD_TASK_STACK, NULL, CMD_TASK_PRIO, NULL, 1);
	xTaskCreatePinnedToCore(uart_rx_task, "uart_rx", RX_TASK_STACK, NULL, RX_TASK_PRIO, NULL, 1);
}
