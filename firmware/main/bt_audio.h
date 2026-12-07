#ifndef AIRHAND_BT_AUDIO_H
#define AIRHAND_BT_AUDIO_H

#include "proto.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

int bt_audio_init(void);
void bt_audio_status(char *out, size_t len);
int bt_audio_rx(enum proto_audio_src src, bool stereo);
int bt_audio_sco(bool on);
int bt_audio_tx_clear(void);
void bt_audio_push_tx(const uint8_t *pcm, uint16_t len, uint32_t sample_rate);
int bt_audio_unpair(void);

#endif
