#ifndef AIRHAND_BT_HID_H
#define AIRHAND_BT_HID_H

#include "proto.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

void bt_hid_prepare(void);
void bt_hid_set_init_err(int err);
int bt_hid_init(const char *chip_id);
int bt_hid_ready(void);
int bt_hid_send(enum proto_report report, const uint8_t *data, size_t len);
int bt_hid_unpair(void);
void bt_hid_status(char *out, size_t len);
void bt_hid_hosts(struct proto_hosts *out);
int bt_hid_use(const uint8_t *addr);
int bt_hid_pair(void);
int bt_hid_forget(const uint8_t addr[6]);
void bt_hid_record_peer_name(const uint8_t bda[6], const char *name);
bool bt_hid_is_bonded(const uint8_t bda[6]);

#endif
