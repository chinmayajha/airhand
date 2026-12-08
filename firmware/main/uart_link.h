#ifndef AIRHAND_UART_LINK_H
#define AIRHAND_UART_LINK_H

#include "proto.h"

#include <stddef.h>
#include <stdint.h>

#define AIRHAND_UART_BAUD 921600

typedef void (*uart_audio_tx_cb)(const uint8_t *pcm, uint16_t len, uint32_t sample_rate);

void uart_link_init(const struct proto_ops *ops, uart_audio_tx_cb on_audio_tx);
void uart_link_start(void);
/* Waits until the UART has sent every byte written so far, as before a restart. */
void uart_link_flush(void);

/* Thread-safe line writer (replies and evt lines); never interleaves with binary audio frames. */
void uart_say(const char *fmt, ...);

/* Thread-safe binary audio frame writer (0xFF 0xFE ... crc8); never interleaves with lines. */
void uart_send_audio(uint8_t chan, uint8_t meta, const uint8_t *pcm, uint16_t len);

#endif
