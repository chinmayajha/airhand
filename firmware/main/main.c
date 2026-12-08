/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * airhand on ESP32: dual-mode Bluetooth (BLE HID + Classic A2DP Sink + Classic HFP Hands-Free)
 * bridged over UART0 (921600 baud) with UTF-8 control lines and 0xFF 0xFE binary audio frames.
 */

#include "bt_audio.h"
#include "bt_hid.h"
#include "proto.h"
#include "uart_link.h"

#include <stdio.h>
#include <string.h>

#include "esp_bt.h"
#include "esp_bt_device.h"
#include "esp_bt_main.h"
#include "esp_gap_bt_api.h"
#include "esp_mac.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"

static char chip_id[13];

static void read_chip_id(void)
{
	uint8_t mac[6] = {0};

	esp_read_mac(mac, ESP_MAC_BT);
	snprintf(chip_id, sizeof(chip_id), "%02X%02X%02X%02X%02X%02X",
		 mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

static void sleep_ms(uint32_t ms)
{
	if (ms > 0) {
		vTaskDelay(pdMS_TO_TICKS(ms));
	}
}

static int unpair_all(void)
{
	bt_audio_unpair();
	return bt_hid_unpair();
}

static void bt_gap_cb(esp_bt_gap_cb_event_t event, esp_bt_gap_cb_param_t *param)
{
	switch (event) {
	case ESP_BT_GAP_AUTH_CMPL_EVT:
		if (param->auth_cmpl.stat == ESP_BT_STATUS_SUCCESS) {
			bt_hid_record_peer_name(param->auth_cmpl.bda, (const char *)param->auth_cmpl.device_name);
			uart_say("evt bt_paired name=%s", (const char *)param->auth_cmpl.device_name);
		}
		break;
	case ESP_BT_GAP_CFM_REQ_EVT:
		esp_bt_gap_ssp_confirm_reply(param->cfm_req.bda, true);
		break;
	case ESP_BT_GAP_PIN_REQ_EVT: {
		esp_bt_pin_code_t pin = {'0', '0', '0', '0'};
		esp_bt_gap_pin_reply(param->pin_req.bda, true, 4, pin);
		break;
	}
	case ESP_BT_GAP_READ_REMOTE_NAME_EVT:
		if (param->read_rmt_name.stat == ESP_BT_STATUS_SUCCESS) {
			bt_hid_record_peer_name(param->read_rmt_name.bda, (const char *)param->read_rmt_name.rmt_name);
		}
		break;
	default:
		break;
	}
}

static void init_classic_gap(void)
{
	char name[sizeof("airhand audio 000000")];

	esp_bt_gap_register_callback(bt_gap_cb);
	snprintf(name, sizeof(name), "airhand audio %s", chip_id + 6);
	esp_bt_gap_set_device_name(name);

	/* Advertise as Audio/Rendering/Capturing Wearable Headset (minor 0x01) so phones connect A2DP + HFP. */
	esp_bt_cod_t cod = {
		.service = ESP_BT_COD_SRVC_AUDIO | ESP_BT_COD_SRVC_RENDERING | ESP_BT_COD_SRVC_CAPTURING,
		.major   = ESP_BT_COD_MAJOR_DEV_AV,
		.minor   = 0x01,
	};
	esp_bt_gap_set_cod(cod, ESP_BT_SET_COD_ALL);

	esp_bt_io_cap_t iocap = ESP_BT_IO_CAP_NONE;
	esp_bt_gap_set_security_param(ESP_BT_SP_IOCAP_MODE, &iocap, sizeof(iocap));

	esp_bt_pin_code_t pin = {'0', '0', '0', '0'};
	esp_bt_gap_set_pin(ESP_BT_PIN_TYPE_FIXED, 4, pin);

	esp_bt_gap_set_scan_mode(ESP_BT_CONNECTABLE, ESP_BT_GENERAL_DISCOVERABLE);
}

static int init_bt_stack(void)
{
	esp_bt_controller_config_t bt_cfg = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
	esp_err_t err = esp_bt_controller_init(&bt_cfg);

	if (err == ESP_OK) {
		err = esp_bt_controller_enable(ESP_BT_MODE_BTDM);
	}
	if (err == ESP_OK) {
		esp_bluedroid_config_t bd_cfg = BT_BLUEDROID_INIT_CONFIG_DEFAULT();
		bd_cfg.ssp_en = true;
		err = esp_bluedroid_init_with_cfg(&bd_cfg);
	}
	if (err == ESP_OK) {
		err = esp_bluedroid_enable();
	}
	return (int)err;
}

void app_main(void)
{
	esp_err_t nvs_err = nvs_flash_init();

	if (nvs_err == ESP_ERR_NVS_NO_FREE_PAGES || nvs_err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
		nvs_flash_erase();
		nvs_err = nvs_flash_init();
	}

	read_chip_id();
	bt_hid_prepare();
	bt_audio_prepare();

	static struct proto_ops ops = {
		.ready          = bt_hid_ready,
		.send           = bt_hid_send,
		.sleep_ms       = sleep_ms,
		.unpair         = unpair_all,
		.status         = bt_hid_status,
		.chip_id        = chip_id,
		.hid_init_err   = 0,
		.hosts          = bt_hid_hosts,
		.use            = bt_hid_use,
		.pair           = bt_hid_pair,
		.forget         = bt_hid_forget,
		.audio_status   = bt_audio_status,
		.audio_rx       = bt_audio_rx,
		.audio_sco      = bt_audio_sco,
		.audio_tx_clear = bt_audio_tx_clear,
		.call           = bt_audio_call,
	};

	/* Start the serial link before BT init so version and status answer even if BT hangs or fails. */
	uart_link_init(&ops, bt_audio_push_tx);
	uart_link_start();

	int bt_err = init_bt_stack();

	if (bt_err != 0) {
		ops.hid_init_err = bt_err;
		bt_hid_set_init_err(bt_err);
		uart_say("evt bt_failed err=%d", bt_err);
		return;
	}
	init_classic_gap();
	ops.hid_init_err = bt_hid_init(chip_id);
	int audio_err = bt_audio_init();

	if (audio_err != 0) {
		uart_say("evt audio_failed err=%d", audio_err);
	}
}
