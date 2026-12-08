#ifndef AIRHAND_BT_AUDIO_H
#define AIRHAND_BT_AUDIO_H

#include "proto.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

void bt_audio_prepare(void);
int bt_audio_init(void);
void bt_audio_status(char *out, size_t len);
int bt_audio_rx(enum proto_audio_src src);
int bt_audio_sco(bool on);
int bt_audio_call(enum proto_call cmd, const char *arg);
int bt_audio_tx_clear(void);
void bt_audio_push_tx(const uint8_t *pcm, uint16_t len, uint32_t sample_rate);
void bt_audio_set_chosen(bool active, const uint8_t bda[6]);
void bt_audio_follow(const uint8_t bda[6]);
int bt_audio_unpair(void);
void bt_audio_forget(const uint8_t bda[6]);

#endif
