#ifndef AIRHAND_UART_LINK_H
#define AIRHAND_UART_LINK_H

#include "proto.h"

#include <stddef.h>
#include <stdint.h>

#define AIRHAND_UART_BAUD 921600

typedef void (*uart_audio_tx_cb)(const uint8_t *pcm, uint16_t len, uint32_t sample_rate);

void uart_link_init(const struct proto_ops *ops, uart_audio_tx_cb on_audio_tx);
void uart_link_start(void);
/* Sends line, waits until the UART has sent it and restarts the board; nothing else goes out in between. */
void uart_say_and_restart(const char *line);

/* Thread-safe line writer (replies and evt lines); never interleaves with binary audio frames. */
void uart_say(const char *fmt, ...);

/* Thread-safe binary audio frame writer (0xFF 0xFE ... crc8); never interleaves with lines. */
void uart_send_audio(uint8_t chan, uint8_t meta, const uint8_t *pcm, uint16_t len);

#endif
