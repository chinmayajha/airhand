/*
 * The serial protocol, free of ESP-IDF so the host tests can build it.
 * A request is "<id> <verb> [args]" and gets exactly one reply, "<id> ok [data]" or "<id> err <reason>".
 */
#ifndef AIRHAND_PROTO_H
#define AIRHAND_PROTO_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define PROTO_LINE_MAX 256
#define PROTO_REPLY_MAX 192
#define CALL_ARG_MAX 32
#ifndef PROTO_VERSION
#error "PROTO_VERSION comes from firmware/VERSION"
#endif

enum proto_call { CALL_ASSISTANT_ON, CALL_ASSISTANT_OFF, CALL_DIAL, CALL_ANSWER, CALL_END, CALL_TONES };
enum proto_report { REP_KEYS, REP_MOUSE, REP_CONSUMER, REP_POINTER, REP_TOUCH };

enum proto_audio_src {
	AUDIO_SRC_OFF = 0,
	AUDIO_SRC_AUTO,
	AUDIO_SRC_A2DP,
	AUDIO_SRC_HFP,
};

#define KEYS_LEN 8
#define MOUSE_LEN 5
#define CONSUMER_LEN 2
#define POINTER_LEN 5
#define TOUCH_LEN 7
#define WIN8_LEN 1
#define POINTER_MAX 0x7FFF
#define PROTO_HOSTS_MAX 4
#define PROTO_ADDR_LEN 17
#define PROTO_NAME_MAX 32

struct proto_host {
	char addr[PROTO_ADDR_LEN + 1];
	char name[PROTO_NAME_MAX + 1];
};

/* chosen and connected are indexes into list, -1 for any host and for none. */
struct proto_hosts {
	int count;
	int chosen;
	int connected;
	struct proto_host list[PROTO_HOSTS_MAX];
};

struct proto_ops {
	/* 0 when a host can take reports, -ENOTCONN without a host, -EACCES on a link that is not encrypted. */
	int (*ready)(void);
	/* 0 when the stack queued the report, a negative errno otherwise. */
	int (*send)(enum proto_report report, const uint8_t *data, size_t len);
	void (*sleep_ms)(uint32_t ms);
	int (*unpair)(void);
	void (*status)(char *out, size_t len);
	const char *chip_id;
	int hid_init_err;
	void (*hosts)(struct proto_hosts *out);
	/* Lets only the paired host with this address connect and drops any other; NULL lets every paired host connect
	 * again. use and forget give -ENOENT for an address that no paired host has; use and pair give -EBUSY while a
	 * host that the board dropped never left. */
	int (*use)(const uint8_t *addr);
	int (*pair)(void);
	int (*forget)(const uint8_t addr[6]);
	/* Optional Bluetooth audio callbacks (A2DP sink + HFP hands-free). */
	void (*audio_status)(char *out, size_t len);
	int (*audio_rx)(enum proto_audio_src src);
	int (*audio_sco)(bool on);
	int (*audio_tx_clear)(void);
	/* A headset command to the host's telephony; arg is the number of CALL_DIAL and the digits of CALL_TONES. */
	int (*call)(enum proto_call cmd, const char *arg);
};

/* Runs one line; returns the reply line without its newline. Empty lines get no reply (an empty string). */
const char *proto_handle(const struct proto_ops *ops, const char *line);

#endif
