#include "bt_hid.h"
#include "bt_audio.h"
#include "uart_link.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_attr.h"
#include "esp_bt_defs.h"
#include "esp_gap_ble_api.h"
#include "esp_mac.h"
#include "esp_gatts_api.h"
#include "esp_hid_common.h"
#include "esp_hidd.h"
#include "esp_idf_version.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs.h"

static char device_name[sizeof("airhand HID 000000")];
#define SEND_TRIES  10
#define SEND_RETRY_MS 5
#define NVS_NS      "airhand"
#define NVS_NAMES   "peer_names"

enum report_id { ID_KEYS = 1, ID_MOUSE, ID_CONSUMER, ID_POINTER, ID_TOUCH, ID_WIN8 };

/*
 * Exact HID report descriptor from airhand v0.1.7:
 * keyboard, relative mouse + wheel/pan, consumer control, absolute pointer (iOS),
 * single-finger touch screen (Android) + Windows 8 vendor feature report so Android keeps a cursor.
 */
static const uint8_t hid_descriptor[] = {
	/* Keyboard: modifiers, reserved, 6 keys up to F24. */
	0x05, 0x01, 0x09, 0x06, 0xA1, 0x01, 0x85, ID_KEYS,
	0x05, 0x07, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x08, 0x81, 0x02,
	0x95, 0x01, 0x75, 0x08, 0x81, 0x01,
	0x95, 0x06, 0x75, 0x08, 0x15, 0x00, 0x25, 0x73, 0x05, 0x07, 0x19, 0x00, 0x29, 0x73, 0x81, 0x00,
	0xC0,

	/* Relative mouse: 3 buttons + 5 pad bits, dx, dy, wheel, horizontal pan. */
	0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x85, ID_MOUSE, 0x09, 0x01, 0xA1, 0x00,
	0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01, 0x95, 0x03, 0x75, 0x01, 0x81, 0x02,
	0x95, 0x01, 0x75, 0x05, 0x81, 0x01,
	0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x03, 0x81, 0x06,
	0x05, 0x0C, 0x0A, 0x38, 0x02, 0x95, 0x01, 0x81, 0x06,
	0xC0, 0xC0,

	/* Consumer control: one 16-bit usage up to 0x3FF. */
	0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x85, ID_CONSUMER,
	0x15, 0x00, 0x26, 0xFF, 0x03, 0x19, 0x00, 0x2A, 0xFF, 0x03, 0x75, 0x10, 0x95, 0x01, 0x81, 0x00,
	0xC0,

	/* Absolute pointer: 3 buttons + 5 pad bits, X and Y 0..32767. */
	0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x85, ID_POINTER, 0x09, 0x01, 0xA1, 0x00,
	0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01, 0x95, 0x03, 0x75, 0x01, 0x81, 0x02,
	0x95, 0x01, 0x75, 0x05, 0x81, 0x01,
	0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x15, 0x00, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x02, 0x81, 0x02,
	0xC0, 0xC0,

	/* Touch screen (one finger) + Win8 feature report 0xFF0000C6. */
	0x05, 0x0D, 0x09, 0x04, 0xA1, 0x01, 0x85, ID_TOUCH, 0x09, 0x22, 0xA1, 0x02,
	0x09, 0x42, 0x09, 0x32, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x02, 0x81, 0x02,
	0x95, 0x06, 0x81, 0x01,
	0x09, 0x51, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x02,
	0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x02, 0x81, 0x02,
	0xC0,
	0x05, 0x0D, 0x09, 0x54, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x02,
	0x85, ID_WIN8, 0x06, 0x00, 0xFF, 0x09, 0xC6, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x01, 0xB1, 0x02,
	0xC0,
};

static const uint8_t report_ids[] = {
	[REP_KEYS]     = ID_KEYS,
	[REP_MOUSE]    = ID_MOUSE,
	[REP_CONSUMER] = ID_CONSUMER,
	[REP_POINTER]  = ID_POINTER,
	[REP_TOUCH]    = ID_TOUCH,
};

static esp_hid_raw_report_map_t report_maps[] = {
	{.data = hid_descriptor, .len = sizeof(hid_descriptor)},
};

static esp_hid_device_config_t hid_cfg = {
	.vendor_id         = 0x2FE3,
	.product_id        = 0x0005,
	.version           = 0x0200,
	.device_name       = device_name,
	.manufacturer_name = "airhand",
	.serial_number     = "ESP32",
	.report_maps       = report_maps,
	.report_maps_len   = 1,
};

struct peer_name {
	uint8_t bda[6];
	char name[PROTO_NAME_MAX + 1];
};

static SemaphoreHandle_t state_lock;
static esp_hidd_dev_t *hid_dev;
static bool bt_started;
static int hid_init_err;
#define NO_CONN 0xFFFF

static bool peer_connected;
static uint16_t active_conn = NO_CONN;
static uint16_t rejected_conn = NO_CONN;
static uint16_t leaving_conn = NO_CONN;
static bool peer_secure;
static uint8_t peer_bda[6];
static uint16_t interval_units;
static bool has_chosen;
/* While set, every bonded host is turned away, so a host that is new can pair although a bonded one is in range. */
static bool pairing;
static uint8_t chosen_bda[6];
static struct peer_name saved_names[PROTO_HOSTS_MAX];

/* A controller ends a drop by the link's supervision timeout at the latest; the margin covers the events after it. */
#define LE_TIMEOUT_MAX_MS 32000u
#define DROP_MARGIN_MS    3000u
#define DROP_MIN_MS       5000u
/* The known stuck drop comes after minutes on one host; one this soon after a guard restart gets no second restart. */
#define GUARD_QUIET_US    (60LL * 1000 * 1000)
#define GUARD_MAGIC       0x67756172u

static esp_timer_handle_t drop_timer;
static uint16_t dropping_conn = NO_CONN;
static int64_t drop_deadline_us;
/* The guard found a stuck drop and did not restart: no host can connect until a person restarts the board. */
static bool drop_given_up;
static uint32_t link_timeout_ms;
static bool guard_boot;

/* Kept through esp_restart, so that the board comes back on the host that the client chose. */
static RTC_NOINIT_ATTR struct {
	uint32_t magic;
	bool chosen;
	bool pairing;
	uint8_t bda[6];
} guard_note;

static const uint8_t hids_uuid128[16] = {
	0xfb, 0x34, 0x9b, 0x5f, 0x80, 0x00, 0x00, 0x80,
	0x00, 0x10, 0x00, 0x00, 0x12, 0x18, 0x00, 0x00,
};

static esp_ble_adv_data_t adv_data = {
	.set_scan_rsp        = false,
	.include_name        = true,
	.include_txpower     = false,
	.min_interval        = 0x000C, /* 15 ms */
	.max_interval        = 0x0018, /* 30 ms */
	.appearance          = ESP_HID_APPEARANCE_GENERIC,
	.service_uuid_len    = sizeof(hids_uuid128),
	.p_service_uuid      = (uint8_t *)hids_uuid128,
	.flag                = ESP_BLE_ADV_FLAG_GEN_DISC | ESP_BLE_ADV_FLAG_BREDR_NOT_SPT,
};

static esp_ble_adv_params_t adv_params = {
	.adv_int_min       = 0x0020, /* 20 ms */
	.adv_int_max       = 0x0030, /* 30 ms */
	.adv_type          = ADV_TYPE_IND,
	.own_addr_type     = BLE_ADDR_TYPE_RANDOM,
	.channel_map       = ADV_CHNL_ALL,
	/* No accept list for the chosen host: Bluedroid here does not resolve private addresses while
	 * advertising, so a phone would never match. An unchosen host is dropped after it connects. */
	.adv_filter_policy = ADV_FILTER_ALLOW_SCAN_ANY_CON_ANY,
};

static void format_bda(const uint8_t bda[6], char out[PROTO_ADDR_LEN + 1])
{
	snprintf(out, PROTO_ADDR_LEN + 1, "%02X:%02X:%02X:%02X:%02X:%02X",
		 bda[0], bda[1], bda[2], bda[3], bda[4], bda[5]);
}

static bool bda_eq(const uint8_t a[6], const uint8_t b[6])
{
	return memcmp(a, b, 6) == 0;
}

static void load_names(void)
{
	nvs_handle_t h;

	if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
		return;
	}
	size_t sz = sizeof(saved_names);
	nvs_get_blob(h, NVS_NAMES, saved_names, &sz);
	nvs_close(h);
}

static void save_names(void)
{
	nvs_handle_t h;

	if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
		return;
	}
	nvs_set_blob(h, NVS_NAMES, saved_names, sizeof(saved_names));
	nvs_commit(h);
	nvs_close(h);
}

void bt_hid_record_peer_name(const uint8_t bda[6], const char *name)
{
	if (!name || !*name || !state_lock) {
		return;
	}
	xSemaphoreTake(state_lock, portMAX_DELAY);
	int slot = -1;

	for (int i = 0; i < PROTO_HOSTS_MAX; i++) {
		if (bda_eq(saved_names[i].bda, bda)) {
			slot = i;
			break;
		}
		if (slot < 0 && !saved_names[i].name[0]) {
			slot = i;
		}
	}
	if (slot < 0) {
		slot = PROTO_HOSTS_MAX - 1;
	}
	memcpy(saved_names[slot].bda, bda, 6);
	strncpy(saved_names[slot].name, name, PROTO_NAME_MAX);
	saved_names[slot].name[PROTO_NAME_MAX] = '\0';
	save_names();
	xSemaphoreGive(state_lock);
}

static void lookup_name(const uint8_t bda[6], char out[PROTO_NAME_MAX + 1])
{
	out[0] = '\0';
	for (int i = 0; i < PROTO_HOSTS_MAX; i++) {
		if (saved_names[i].name[0] && bda_eq(saved_names[i].bda, bda)) {
			strncpy(out, saved_names[i].name, PROTO_NAME_MAX);
			out[PROTO_NAME_MAX] = '\0';
			return;
		}
	}
}

/* A phone connects from a rotating private address; the identity address it sent at bonding is the one that lasts,
 * and the one its Classic side pairs from. */
static const uint8_t *identity_addr(const esp_ble_bond_dev_t *dev)
{
	return (dev->bond_key.key_mask & ESP_LE_KEY_PID) ? dev->bond_key.pid_key.static_addr : dev->bd_addr;
}

static bool peer_identity(const uint8_t bda[6], uint8_t out[6])
{
	int count = esp_ble_get_bond_device_num();

	if (count <= 0) {
		return false;
	}
	esp_ble_bond_dev_t *list = calloc((size_t)count, sizeof(*list));

	if (!list) {
		return false;
	}
	bool found = false;

	if (esp_ble_get_bond_device_list(&count, list) == ESP_OK) {
		for (int i = 0; i < count && !found; i++) {
			const uint8_t *identity = identity_addr(&list[i]);

			if (bda_eq(list[i].bd_addr, bda) || bda_eq(identity, bda)) {
				memcpy(out, identity, 6);
				found = true;
			}
		}
	}
	free(list);
	return found;
}

static void start_adv(void)
{
	esp_err_t err = esp_ble_gap_start_advertising(&adv_params);

	if (err == ESP_OK) {
		uart_say("evt ready adv=on");
	} else {
		uart_say("evt ready adv=failed err=%d", (int)err);
	}
}

static void request_fast_interval(const uint8_t bda[6])
{
	esp_ble_conn_update_params_t params = {0};

	memcpy(params.bda, bda, 6);
	params.min_int = 0x000C; /* 15 ms: accepted by iOS and Android */
	params.max_int = 0x000C;
	params.latency = 0;
	params.timeout = 400;    /* 4000 ms */
	esp_ble_gap_update_conn_params(&params);
}

/* Call with state_lock held, before the board asks the controller to drop the active host. */
static void watch_drop(void)
{
	/* A second request for the same drop must not move its deadline: the guard would never fire. */
	if (dropping_conn == active_conn) {
		return;
	}
	uint32_t ms = (link_timeout_ms ? link_timeout_ms : LE_TIMEOUT_MAX_MS) + DROP_MARGIN_MS;
	uint64_t us = (uint64_t)(ms < DROP_MIN_MS ? DROP_MIN_MS : ms) * 1000u;

	dropping_conn = active_conn;
	drop_deadline_us = esp_timer_get_time() + (int64_t)us;
	esp_timer_stop(drop_timer);
	esp_timer_start_once(drop_timer, us);
}

/* The controller never ended the drop, so no host can connect until a restart. */
static void drop_stuck(void *arg)
{
	(void)arg;
	xSemaphoreTake(state_lock, portMAX_DELAY);
	int64_t now = esp_timer_get_time();
	/* A callback that waited for the lock while a later drop started belongs to the earlier drop. */
	bool stuck = dropping_conn != NO_CONN && now >= drop_deadline_us;
	bool restart = stuck && !(guard_boot && now < GUARD_QUIET_US);

	drop_given_up = stuck && !restart;
	if (restart) {
		guard_note.magic = GUARD_MAGIC;
		guard_note.chosen = has_chosen;
		guard_note.pairing = pairing;
		memcpy(guard_note.bda, chosen_bda, 6);
	}
	xSemaphoreGive(state_lock);
	if (restart) {
		uart_say_and_restart("evt stuck restart=yes");
	} else if (stuck) {
		uart_say("evt stuck restart=no");
	}
}

static void take_guard_note(void)
{
	guard_boot = esp_reset_reason() == ESP_RST_SW && guard_note.magic == GUARD_MAGIC;
	if (guard_boot) {
		has_chosen = guard_note.chosen;
		pairing = guard_note.pairing;
		memcpy(chosen_bda, guard_note.bda, 6);
	}
	guard_note.magic = 0;
}

static const char *boot_name(void)
{
	if (guard_boot) {
		return "guard";
	}
	switch (esp_reset_reason()) {
	case ESP_RST_POWERON:  return "power";
	case ESP_RST_SW:       return "software";
	case ESP_RST_PANIC:
	case ESP_RST_INT_WDT:
	case ESP_RST_TASK_WDT:
	case ESP_RST_WDT:      return "crash";
	case ESP_RST_BROWNOUT: return "brownout";
	default:               return "other";
	}
}

static void choose_paired(const uint8_t bda[6], const uint8_t identity[6])
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool paired = pairing;

	if (paired) {
		pairing = false;
		has_chosen = true;
		memcpy(chosen_bda, bda, 6);
	}
	xSemaphoreGive(state_lock);
	if (paired) {
		bt_audio_set_chosen(true, identity);
	}
}

/* A host that the board turned away can still finish security before its disconnect: only the accepted host may. */
static bool is_accepted_peer(const uint8_t bda[6])
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool connected = peer_connected;
	uint8_t peer[6];

	memcpy(peer, peer_bda, 6);
	xSemaphoreGive(state_lock);
	if (!connected || bda_eq(peer, bda)) {
		return connected;
	}
	/* Both events give the stack's pseudo address; the identity covers a form that is not proven on a board. */
	uint8_t peer_id[6];
	uint8_t bda_id[6];

	return peer_identity(peer, peer_id) && peer_identity(bda, bda_id) && bda_eq(peer_id, bda_id);
}

static void auth_complete(const esp_ble_auth_cmpl_t *auth)
{
	if (!is_accepted_peer(auth->bd_addr)) {
		return;
	}
	xSemaphoreTake(state_lock, portMAX_DELAY);
	peer_secure = auth->success;
	xSemaphoreGive(state_lock);
	if (auth->success) {
		uint8_t identity[6];

		uart_say("evt security sec=2");
		if (peer_identity(auth->bd_addr, identity)) {
			choose_paired(auth->bd_addr, identity);
			bt_audio_follow(identity);
		}
	} else {
		uart_say("evt security_failed err=%u", auth->fail_reason);
	}
}

static void ble_gap_cb(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param)
{
	switch (event) {
	case ESP_GAP_BLE_ADV_DATA_SET_COMPLETE_EVT:
		start_adv();
		break;
	case ESP_GAP_BLE_SEC_REQ_EVT:
		esp_ble_gap_security_rsp(param->ble_security.ble_req.bd_addr,
					 is_accepted_peer(param->ble_security.ble_req.bd_addr));
		break;
	case ESP_GAP_BLE_NC_REQ_EVT:
		esp_ble_confirm_reply(param->ble_security.key_notif.bd_addr,
				      is_accepted_peer(param->ble_security.key_notif.bd_addr));
		break;
	case ESP_GAP_BLE_AUTH_CMPL_EVT:
		auth_complete(&param->ble_security.auth_cmpl);
		break;
	case ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT:
		if (param->update_conn_params.status == ESP_BT_STATUS_SUCCESS) {
			xSemaphoreTake(state_lock, portMAX_DELAY);
			link_timeout_ms = param->update_conn_params.timeout * 10u;
			interval_units = param->update_conn_params.conn_int;
			xSemaphoreGive(state_lock);
		}
		uart_say("evt params interval_ms=%u.%02u latency=%u timeout_ms=%u",
			 param->update_conn_params.conn_int * 125u / 100u, param->update_conn_params.conn_int * 125u % 100u,
			 param->update_conn_params.latency, param->update_conn_params.timeout * 10u);
		break;
	default:
		break;
	}
}

void __real_smp_check_auth_req(void *cb, void *data);
void __real_btm_sec_clear_ble_keys(void *dev_rec);
static bool link_encrypted_step;

/* debt: ESP-IDF v5.5.6 erases a bonded peer's LE keys from RAM each time that peer encrypts the link again, so
 * its next address does not resolve until a restart. v5.5.5 has no erase in this step and later branches erase
 * only after a new pairing, whose key distribution replaces the keys anyway. Remove both wraps when the build
 * moves off v5.5.6. */
void __wrap_smp_check_auth_req(void *cb, void *data)
{
	link_encrypted_step = true;
	__real_smp_check_auth_req(cb, data);
	link_encrypted_step = false;
}

#if ESP_IDF_VERSION != ESP_IDF_VERSION_VAL(5, 5, 6)
#error "The two SMP wraps are for ESP-IDF v5.5.6 only: remove them and their linker flags"
#endif

void __wrap_btm_sec_clear_ble_keys(void *dev_rec)
{
	if (!link_encrypted_step) {
		__real_btm_sec_clear_ble_keys(dev_rec);
	}
}
/* Each link event comes once for every GATT service of esp_hid, with the same conn_id. */
enum link_part { LINK_FIRST, LINK_REPEAT, LINK_OTHER };

static enum link_part claim(uint16_t *slot, uint16_t conn, bool first)
{
	if (first) {
		*slot = conn;
		return LINK_FIRST;
	}
	return *slot == conn ? LINK_REPEAT : LINK_OTHER;
}

static void ble_gatts_cb(esp_gatts_cb_event_t event, esp_gatt_if_t gatts_if, esp_ble_gatts_cb_param_t *param)
{
	if (event == ESP_GATTS_CONNECT_EVT) {
		uint16_t conn = param->connect.conn_id;
		uint8_t identity[6];
		bool bonded = peer_identity(param->connect.remote_bda, identity);
		enum link_part accepted = LINK_OTHER;
		enum link_part rejected = LINK_OTHER;

		xSemaphoreTake(state_lock, portMAX_DELAY);
		bool known = conn == active_conn || conn == rejected_conn;
		bool unwanted = pairing ? bonded : has_chosen && !bda_eq(chosen_bda, param->connect.remote_bda);

		leaving_conn = NO_CONN;
		rejected = claim(&rejected_conn, conn, !known && (unwanted || peer_connected));
		accepted = claim(&active_conn, conn, !known && rejected == LINK_OTHER);
		if (accepted == LINK_FIRST) {
			peer_connected = true;
			peer_secure = false;
			memcpy(peer_bda, param->connect.remote_bda, 6);
			link_timeout_ms = param->connect.conn_params.timeout * 10u;
		}
		xSemaphoreGive(state_lock);

		if (rejected == LINK_FIRST) {
			esp_ble_gap_disconnect(param->connect.remote_bda);
		}
		if (accepted == LINK_OTHER) {
			return;
		}
		if (accepted == LINK_FIRST) {
			request_fast_interval(param->connect.remote_bda);
		}
	} else if (event == ESP_GATTS_DISCONNECT_EVT) {
		uint16_t conn = param->disconnect.conn_id;
		bool restart = false;

		xSemaphoreTake(state_lock, portMAX_DELAY);
		bool left = claim(&leaving_conn, conn, conn == active_conn) != LINK_OTHER;

		if (conn == active_conn) {
			active_conn = NO_CONN;
			dropping_conn = NO_CONN;
			drop_given_up = false;
			esp_timer_stop(drop_timer);
			peer_connected = false;
			peer_secure = false;
			interval_units = 0;
		} else if (conn == rejected_conn) {
			rejected_conn = NO_CONN;
			restart = !peer_connected && !left;
		}
		xSemaphoreGive(state_lock);

		if (!left) {
			/* esp_hid never saw a rejected host connect, so it restarts no advertising for it. */
			if (restart) {
				start_adv();
			}
			return;
		}
	}
	esp_hidd_gatts_event_handler(event, gatts_if, param);
}

static void ble_hidd_cb(void *handler_args, esp_event_base_t base, int32_t id, void *event_data)
{
	(void)handler_args;
	(void)base;
	esp_hidd_event_data_t *param = (esp_hidd_event_data_t *)event_data;

	switch ((esp_hidd_event_t)id) {
	case ESP_HIDD_CONNECT_EVENT:
		uart_say("evt connected");
		break;
	case ESP_HIDD_DISCONNECT_EVENT:
		uart_say("evt disconnected reason=0x%02x", param->disconnect.reason);
		start_adv();
		break;
	default:
		break;
	}
}

void bt_hid_prepare(void)
{
	if (!state_lock) {
		state_lock = xSemaphoreCreateMutex();
		take_guard_note();
	}
	load_names();
}

void bt_hid_set_init_err(int err)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	hid_init_err = err;
	xSemaphoreGive(state_lock);
}

int bt_hid_init(const char *chip_id)
{
	bt_hid_prepare();
	hid_cfg.serial_number = chip_id;
	snprintf(device_name, sizeof(device_name), "airhand HID %s", chip_id + 6);

	const esp_timer_create_args_t drop_args = {.callback = drop_stuck, .name = "hid_drop"};
	esp_err_t err = esp_timer_create(&drop_args, &drop_timer);

	if (err == ESP_OK) {
		err = esp_ble_gap_register_callback(ble_gap_cb);
	}
	if (err == ESP_OK) {
		err = esp_ble_gatts_register_callback(ble_gatts_cb);
	}
	if (err == ESP_OK) {
		esp_ble_gap_set_device_name(device_name);
		esp_ble_auth_req_t auth = ESP_LE_AUTH_REQ_SC_BOND;
		esp_ble_io_cap_t iocap = ESP_IO_CAP_NONE;
		uint8_t key_size = 16;
		uint8_t init_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;
		uint8_t rsp_key = ESP_BLE_ENC_KEY_MASK | ESP_BLE_ID_KEY_MASK;

		esp_ble_gap_set_security_param(ESP_BLE_SM_AUTHEN_REQ_MODE, &auth, sizeof(auth));
		esp_ble_gap_set_security_param(ESP_BLE_SM_IOCAP_MODE, &iocap, sizeof(iocap));
		esp_ble_gap_set_security_param(ESP_BLE_SM_MAX_KEY_SIZE, &key_size, sizeof(key_size));
		esp_ble_gap_set_security_param(ESP_BLE_SM_SET_INIT_KEY, &init_key, sizeof(init_key));
		esp_ble_gap_set_security_param(ESP_BLE_SM_SET_RSP_KEY, &rsp_key, sizeof(rsp_key));
		err = esp_hidd_dev_init(&hid_cfg, ESP_HID_TRANSPORT_BLE, ble_hidd_cb, &hid_dev);
	}
	if (err == ESP_OK) {
		esp_hidd_dev_battery_set(hid_dev, 100);
		/* On the Classic address an iPhone pairs only the audio side and never lists the keyboard, so LE takes a
		 * static random address of its own (top two bits set). */
		uint8_t rand_addr[6];

		esp_read_mac(rand_addr, ESP_MAC_BT);
		rand_addr[0] |= 0xC0;
		esp_ble_gap_set_rand_addr(rand_addr);
		err = esp_ble_gap_config_adv_data(&adv_data);
	}
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bt_started = (err == ESP_OK);
	hid_init_err = (int)err;
	bool chosen = has_chosen;
	uint8_t target[6];

	memcpy(target, chosen_bda, 6);
	xSemaphoreGive(state_lock);
	uint8_t identity[6];

	if (err == ESP_OK && chosen && peer_identity(target, identity)) {
		bt_audio_set_chosen(true, identity);
	}
	return (int)err;
}

int bt_hid_ready(void)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool conn = peer_connected && hid_dev && esp_hidd_dev_connected(hid_dev);
	bool sec = peer_secure;
	xSemaphoreGive(state_lock);

	if (!conn) {
		return -ENOTCONN;
	}
	return sec ? 0 : -EACCES;
}

int bt_hid_send(enum proto_report report, const uint8_t *data, size_t len)
{
	if (!hid_dev || !esp_hidd_dev_connected(hid_dev)) {
		return -ENOTCONN;
	}
	uint8_t buf[KEYS_LEN];

	if (len > sizeof(buf)) {
		return -EINVAL;
	}
	memcpy(buf, data, len);
	for (int attempt = 0; attempt < SEND_TRIES; attempt++) {
		if (esp_hidd_dev_input_set(hid_dev, 0, report_ids[report], buf, len) == ESP_OK) {
			return 0;
		}
		vTaskDelay(pdMS_TO_TICKS(SEND_RETRY_MS));
	}
	return -ENOMEM;
}

bool bt_hid_is_bonded(const uint8_t bda[6])
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool started = bt_started;
	xSemaphoreGive(state_lock);
	uint8_t identity[6];

	return started && peer_identity(bda, identity);
}

int bt_hid_unpair(void)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool started = bt_started;
	bool conn = peer_connected;
	uint8_t active[6];
	memcpy(active, peer_bda, 6);
	has_chosen = false;
	pairing = false;
	if (started && conn) {
		watch_drop();
	}
	memset(saved_names, 0, sizeof(saved_names));
	save_names();
	xSemaphoreGive(state_lock);

	bt_audio_set_chosen(false, NULL);
	if (!started) {
		return 0;
	}
	if (conn) {
		esp_ble_gap_disconnect(active);
	}
	int count = esp_ble_get_bond_device_num();

	if (count > 0) {
		esp_ble_bond_dev_t *list = calloc((size_t)count, sizeof(*list));

		if (list) {
			if (esp_ble_get_bond_device_list(&count, list) == ESP_OK) {
				for (int i = 0; i < count; i++) {
					esp_ble_remove_bond_device(list[i].bd_addr);
				}
			}
			free(list);
		}
	}
	return 0;
}

void bt_hid_status(char *out, size_t len)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool conn = peer_connected;
	unsigned int sec = peer_secure ? 2u : 0u;
	uint16_t itvl = interval_units;
	int init_err = hid_init_err;
	const char *bt = bt_started ? "on" : init_err ? "failed" : "starting";
	xSemaphoreGive(state_lock);

	snprintf(out, len, "conn=%s sec=%u interval_ms=%u hid_init=%d uptime_s=%u boot=%s bt=%s",
		 conn ? "yes" : "no", sec, (unsigned int)(itvl * 125u / 100u),
		 init_err, (unsigned int)(esp_timer_get_time() / 1000000LL), boot_name(), bt);
}

void bt_hid_hosts(struct proto_hosts *out)
{
	memset(out, 0, sizeof(*out));
	out->chosen = -1;
	out->connected = -1;

	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool started = bt_started;
	xSemaphoreGive(state_lock);
	if (!started) {
		return;
	}

	int count = esp_ble_get_bond_device_num();

	if (count <= 0) {
		return;
	}
	esp_ble_bond_dev_t *list = calloc((size_t)count, sizeof(*list));

	if (!list) {
		return;
	}
	if (esp_ble_get_bond_device_list(&count, list) == ESP_OK) {
		xSemaphoreTake(state_lock, portMAX_DELAY);
		int n = count < PROTO_HOSTS_MAX ? count : PROTO_HOSTS_MAX;

		out->count = n;
		for (int i = 0; i < n; i++) {
			const uint8_t *identity = identity_addr(&list[i]);

			format_bda(identity, out->list[i].addr);
			lookup_name(identity, out->list[i].name);
			if (has_chosen && bda_eq(chosen_bda, list[i].bd_addr)) {
				out->chosen = i;
			}
			if (peer_connected && bda_eq(peer_bda, list[i].bd_addr)) {
				out->connected = i;
			}
		}
		xSemaphoreGive(state_lock);
	}
	free(list);
}

int bt_hid_forget(int index)
{
	int count = esp_ble_get_bond_device_num();

	if (index < 0 || index >= count) {
		return -ENOENT;
	}
	esp_ble_bond_dev_t *list = calloc((size_t)count, sizeof(*list));

	if (!list) {
		return -ENOMEM;
	}
	int err = -ENOENT;

	if (esp_ble_get_bond_device_list(&count, list) == ESP_OK && index < count) {
		uint8_t bda[6];
		uint8_t identity[6];

		memcpy(bda, list[index].bd_addr, 6);
		memcpy(identity, identity_addr(&list[index]), 6);
		xSemaphoreTake(state_lock, portMAX_DELAY);
		bool drop = peer_connected && bda_eq(peer_bda, bda);
		bool was_chosen = has_chosen && bda_eq(chosen_bda, bda);

		if (drop) {
			watch_drop();
		}
		if (was_chosen) {
			has_chosen = false;
		}
		for (int i = 0; i < PROTO_HOSTS_MAX; i++) {
			if (bda_eq(saved_names[i].bda, bda) || bda_eq(saved_names[i].bda, identity)) {
				memset(&saved_names[i], 0, sizeof(saved_names[i]));
			}
		}
		save_names();
		xSemaphoreGive(state_lock);
		if (was_chosen) {
			bt_audio_set_chosen(false, NULL);
		}
		bt_audio_forget(identity);
		if (drop) {
			esp_ble_gap_disconnect(bda);
		}
		esp_ble_remove_bond_device(bda);
		err = 0;
	}
	free(list);
	return err;
}

int bt_hid_pair(void)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool started = bt_started;
	bool drop = peer_connected;
	uint8_t active[6];

	if (drop_given_up) {
		xSemaphoreGive(state_lock);
		return -EBUSY;
	}
	memcpy(active, peer_bda, 6);
	if (started) {
		pairing = true;
		has_chosen = false;
		if (drop) {
			watch_drop();
		}
	}
	xSemaphoreGive(state_lock);
	if (!started) {
		return -ENOTCONN;
	}
	bt_audio_set_chosen(false, NULL);
	if (drop) {
		esp_ble_gap_disconnect(active);
	} else {
		start_adv();
	}
	return 0;
}

int bt_hid_use(int index)
{
	xSemaphoreTake(state_lock, portMAX_DELAY);
	bool started = bt_started;
	pairing = false;
	if (index < 0) {
		has_chosen = false;
		bool need_adv = started && !peer_connected;
		xSemaphoreGive(state_lock);
		bt_audio_set_chosen(false, NULL);
		if (need_adv) {
			start_adv();
		}
		return 0;
	}
	bool given_up = drop_given_up;
	xSemaphoreGive(state_lock);
	if (given_up) {
		return -EBUSY;
	}
	if (!started) {
		return -ENOTCONN;
	}

	int count = esp_ble_get_bond_device_num();

	if (index >= count || count <= 0) {
		return -ENOENT;
	}
	esp_ble_bond_dev_t *list = calloc((size_t)count, sizeof(*list));

	if (!list) {
		return -ENOMEM;
	}
	int err = -ENOENT;

	if (esp_ble_get_bond_device_list(&count, list) == ESP_OK && index < count) {
		bool drop = false;
		bool need_adv = false;
		uint8_t active[6];
		uint8_t target[6];

		uint8_t target_identity[6];

		memcpy(target, list[index].bd_addr, 6);
		memcpy(target_identity, identity_addr(&list[index]), 6);
		xSemaphoreTake(state_lock, portMAX_DELAY);
		has_chosen = true;
		memcpy(chosen_bda, target, 6);
		if (peer_connected && !bda_eq(peer_bda, chosen_bda)) {
			drop = true;
			memcpy(active, peer_bda, 6);
			watch_drop();
		} else if (!peer_connected) {
			need_adv = true;
		}
		xSemaphoreGive(state_lock);
		bt_audio_set_chosen(true, target_identity);
		if (drop) {
			esp_ble_gap_disconnect(active);
		} else if (need_adv) {
			start_adv();
		} else {
			bt_audio_follow(target_identity);
		}
		err = 0;
	}
	free(list);
	return err;
}
