#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ble_transport.h"
#include "class/hid/hid_device.h"
#include "config_console.h"
#include "device_config.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "fingerprint.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "mbedtls/aes.h"
#include "mbedtls/md.h"
#include "piv.h"
#include "touch_pin_hid.h"
#include "tusb.h"
#include "usb_ccid.h"
#include "usb_descriptors.h"

// ---- Mock OS, Timers, Queues & Semaphores ----
static int64_t mock_now_us;
static int mock_binary_sem;
static esp_timer_handle_t mock_timer_handle = (esp_timer_handle_t)0x1;
static void (*mock_timer_cb)(void *arg);
static int64_t mock_timer_at_us = -1;
static int64_t mock_ble_disconnect_at_us = -1;

static int mock_queue_token;
static bool mock_queue_full;
static char mock_queue_item[640];

static SemaphoreHandle_t mock_create_binary_sem(void) {
  mock_binary_sem = 0;
  return &mock_binary_sem;
}

int64_t esp_timer_get_time(void) { return mock_now_us; }
TickType_t xTaskGetTickCount(void) { return (TickType_t)(mock_now_us / 1000); }
void vTaskDelay(TickType_t ticks) { mock_now_us += (int64_t)ticks * 1000LL; }
void esp_fill_random(void *buf, size_t len) { memset(buf, 0x2a, len); }

esp_err_t esp_timer_create(const esp_timer_create_args_t *args,
                           esp_timer_handle_t *out) {
  mock_timer_cb = args->callback;
  *out = mock_timer_handle;
  return ESP_OK;
}

esp_err_t esp_timer_start_once(esp_timer_handle_t timer, uint64_t timeout_us) {
  assert(timer == mock_timer_handle && timeout_us > 0);
  mock_timer_at_us = mock_now_us + (int64_t)timeout_us;
  return ESP_OK;
}

esp_err_t esp_timer_stop(esp_timer_handle_t timer) {
  (void)timer;
  mock_timer_at_us = -1;
  return ESP_OK;
}

// ---- Mock BLE & USB Transport State ----
static device_mode_t mock_mode = DEVICE_MODE_BLE;
static uint16_t mock_typing_delay_ms = 1;
static bool mock_submit_enter = true;
static size_t mock_hid_host_count = 1;
static device_hid_host_t mock_hid_hosts[DEVICE_CONFIG_MAX_HID_HOSTS];

static bool mock_ble_hid_ready = true;
static bool mock_ble_console_ready = true;
static uint32_t mock_ble_session = 1;
static int mock_ble_fail_on_report;
static int mock_ble_bump_session_after_report;

typedef struct {
  uint8_t modifier;
  uint8_t keys[6];
  int64_t sent_at_us;
} hid_report_record_t;

static hid_report_record_t ble_reports[64];
static int ble_report_count;
static int ble_send_attempts;
static hid_report_record_t usb_reports[64];
static int usb_report_count;
static int usb_completed_count;
static bool mock_usb_hid_ready = true;

// ---- Mock Console & Helper Response Automation ----
typedef enum {
  HELPER_REPLY_NONE = 0,
  HELPER_REPLY_PW,
  HELPER_REPLY_PW2,
  HELPER_REPLY_PW_SKIP,
} helper_reply_mode_t;

static helper_reply_mode_t mock_helper_reply_mode = HELPER_REPLY_NONE;
static char mock_helper_password[64] = "Ab";
static char console_lines[32][1024];
static int console_line_count;
static char event_lines[16][1024];
static int event_line_count;
static int event_ble_reports_snapshot[16];

// Forward declare touch_pin_hid callback used by mock USB completion
void tud_hid_report_complete_cb(uint8_t instance, uint8_t const *report, uint16_t len);

static void maybe_fire_scheduled_disconnect(void) {
  if (mock_ble_disconnect_at_us >= 0 && mock_now_us >= mock_ble_disconnect_at_us) {
    mock_ble_disconnect_at_us = -1;
    mock_ble_session++;
    mock_ble_hid_ready = false;
    mock_ble_console_ready = false;
  }
}

int xSemaphoreTake(SemaphoreHandle_t sem, TickType_t ticks) {
  assert(sem == &mock_binary_sem);
  if (*sem != 0) {
    *sem = 0;
    return pdTRUE;
  }
  int64_t deadline_us = mock_now_us + (int64_t)ticks * 1000LL;
  if (mock_timer_at_us >= 0 && mock_timer_at_us <= deadline_us) {
    mock_now_us = mock_timer_at_us;
    mock_timer_at_us = -1;
    maybe_fire_scheduled_disconnect();
    if (mock_timer_cb) mock_timer_cb(NULL);
    assert(*sem != 0);
    *sem = 0;
    return pdTRUE;
  }
  mock_now_us = deadline_us;
  maybe_fire_scheduled_disconnect();
  return pdFALSE;
}

int xSemaphoreGive(SemaphoreHandle_t sem) {
  assert(sem == &mock_binary_sem);
  *sem = 1;
  return pdTRUE;
}

QueueHandle_t xQueueCreate(uint32_t length, uint32_t item_size) {
  (void)length; (void)item_size;
  mock_queue_full = false;
  return &mock_queue_token;
}

void xQueueReset(QueueHandle_t queue) {
  assert(queue == &mock_queue_token);
  mock_queue_full = false;
  memset(mock_queue_item, 0, sizeof(mock_queue_item));
}

BaseType_t xQueueSend(QueueHandle_t queue, const void *item, TickType_t ticks) {
  (void)ticks;
  assert(queue == &mock_queue_token);
  if (mock_queue_full) return pdFALSE;
  memcpy(mock_queue_item, item, sizeof(mock_queue_item));
  mock_queue_full = true;
  return pdTRUE;
}

BaseType_t xQueueOverwrite(QueueHandle_t queue, const void *item) {
  assert(queue == &mock_queue_token);
  memcpy(mock_queue_item, item, sizeof(mock_queue_item));
  mock_queue_full = true;
  return pdTRUE;
}

BaseType_t xQueueReceive(QueueHandle_t queue, void *out, TickType_t ticks) {
  assert(queue == &mock_queue_token);
  if (mock_queue_full) {
    memcpy(out, mock_queue_item, sizeof(mock_queue_item));
    mock_queue_full = false;
    return pdTRUE;
  }
  mock_now_us += (int64_t)ticks * 1000LL;
  maybe_fire_scheduled_disconnect();
  return pdFALSE;
}

// ---- Mock Crypto ----
static const mbedtls_md_info_t mock_md_info = {0};
const mbedtls_md_info_t *mbedtls_md_info_from_type(mbedtls_md_type_t md_type) {
  (void)md_type;
  return &mock_md_info;
}

int mbedtls_md_hmac(const mbedtls_md_info_t *md_info, const unsigned char *key,
                    size_t keylen, const unsigned char *input, size_t ilen,
                    unsigned char *output) {
  (void)md_info; (void)key; (void)keylen; (void)input; (void)ilen;
  memset(output, 0xaa, 32);
  return 0;
}

void mbedtls_aes_init(mbedtls_aes_context *ctx) { memset(ctx, 0, sizeof(*ctx)); }
void mbedtls_aes_free(mbedtls_aes_context *ctx) { memset(ctx, 0, sizeof(*ctx)); }
int mbedtls_aes_setkey_enc(mbedtls_aes_context *ctx, const unsigned char *key,
                           unsigned int keybits) {
  (void)keybits;
  memcpy(ctx->key, key, 32);
  return 0;
}
int mbedtls_aes_crypt_ctr(mbedtls_aes_context *ctx, size_t length, size_t *nc_off,
                          unsigned char nonce_counter[16],
                          unsigned char stream_block[16],
                          const unsigned char *input, unsigned char *output) {
  (void)ctx; (void)nc_off; (void)nonce_counter; (void)stream_block;
  memcpy(output, input, length);
  return 0;
}

// ---- Mock Subsystems ----
uint8_t const tiny_touch_hid_report_descriptor[] = {0};

device_mode_t device_config_mode(void) { return mock_mode; }
uint16_t device_config_typing_delay_ms(void) { return mock_typing_delay_ms; }
bool device_config_submit_enter(void) { return mock_submit_enter; }
uint16_t device_config_touch_cooldown_ms(void) { return 800; }
uint16_t device_config_piv_wake_delay_ms(void) { return 700; }
uint16_t device_config_piv_delay_ms(void) { return 50; }
device_options_t device_config_options(void) { return (device_options_t){.version = 1, .piv_auto_type = 1}; }
size_t device_config_copy_hid_hosts(device_hid_host_t hosts[DEVICE_CONFIG_MAX_HID_HOSTS]) {
  memcpy(hosts, mock_hid_hosts, sizeof(mock_hid_hosts));
  return mock_hid_host_count;
}

bool ble_transport_hid_ready(void) { return mock_ble_hid_ready; }
bool ble_transport_console_ready(void) { return mock_ble_console_ready; }
uint32_t ble_transport_session_id(void) { return mock_ble_session; }
bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]) {
  if (!mock_ble_hid_ready) return false;
  assert(ble_report_count < 64);
  ble_send_attempts++;
  if (mock_ble_fail_on_report && ble_send_attempts == mock_ble_fail_on_report) {
    return false;
  }
  hid_report_record_t *rec = &ble_reports[ble_report_count++];
  rec->modifier = modifier;
  if (keys) memcpy(rec->keys, keys, 6);
  else memset(rec->keys, 0, 6);
  rec->sent_at_us = mock_now_us;
  if (mock_ble_bump_session_after_report &&
      ble_report_count == mock_ble_bump_session_after_report) {
    mock_ble_session++;
  }
  return true;
}

bool tud_mounted(void) { return true; }
bool tud_suspended(void) { return false; }
bool tud_remote_wakeup(void) { return false; }
bool tud_hid_ready(void) { return mock_usb_hid_ready; }
bool tud_hid_keyboard_report(uint8_t instance, uint8_t modifier, const uint8_t *keys) {
  (void)instance;
  assert(usb_report_count < 64);
  hid_report_record_t *rec = &usb_reports[usb_report_count++];
  rec->modifier = modifier;
  if (keys) memcpy(rec->keys, keys, 6);
  else memset(rec->keys, 0, 6);
  rec->sent_at_us = mock_now_us;
  usb_completed_count++;
  tud_hid_report_complete_cb(0, NULL, sizeof(hid_keyboard_report_t));
  return true;
}

bool fingerprint_is_ready(void) { return true; }
bool fingerprint_recover(void) { return true; }
bool fingerprint_present_hint(void) { return false; }
bool fingerprint_take_lift(void) { return false; }
void fingerprint_wait_for_touch(void) {}
void fingerprint_led_service(void) {}
bool fingerprint_try_poll_match(fingerprint_match_t *match) {
  (void)match; return false;
}
bool fingerprint_prompted_authorization_active(void) { return false; }
int fingerprint_count(void) { return 1; }

void piv_note_user_presence(void) {}
bool usb_ccid_touch_enabled(void) { return false; }
void usb_ccid_defer_reconnect_for_touch(void) {}
void usb_ccid_touch_begin(void) {}
void usb_ccid_touch_cancel(void) {}
bool usb_ccid_wait_for_piv(void) { return true; }
bool usb_ccid_touch_ready(void) { return true; }

void config_console_send_line(const char *line) {
  assert(console_line_count < 32);
  snprintf(console_lines[console_line_count++], sizeof(console_lines[0]), "%s", line);
}

static void encode_hex(const uint8_t *in, size_t len, char *out) {
  static const char digits[] = "0123456789abcdef";
  for (size_t i = 0; i < len; i++) {
    out[i * 2] = digits[in[i] >> 4];
    out[i * 2 + 1] = digits[in[i] & 0x0f];
  }
  out[len * 2] = '\0';
}

bool touch_pin_hid_submit_response(const char *response);

void config_console_send_event_line(const char *line) {
  assert(event_line_count < 16);
  snprintf(event_lines[event_line_count], sizeof(event_lines[0]), "%s", line);
  event_ble_reports_snapshot[event_line_count] = ble_report_count;
  event_line_count++;

  if (mock_helper_reply_mode == HELPER_REPLY_NONE) return;

  // Extract nonce from "EV <nonce> ..." or "EV2 <nonce> ..."
  const char *space = strchr(line, ' ');
  assert(space != NULL);
  char nonce[33] = {0};
  memcpy(nonce, space + 1, 32);

  char mac_hex[65];
  memset(mac_hex, 'a', 64);
  mac_hex[64] = '\0';

  char reply[640];
  if (mock_helper_reply_mode == HELPER_REPLY_PW_SKIP) {
    snprintf(reply, sizeof(reply), "PW_SKIP %s %s", nonce, mac_hex);
  } else {
    char iv_hex[33];
    memset(iv_hex, '0', 32);
    iv_hex[32] = '\0';
    char ct_hex[129];
    size_t pw_len = strlen(mock_helper_password);
    encode_hex((const uint8_t *)mock_helper_password, pw_len, ct_hex);
    if (mock_helper_reply_mode == HELPER_REPLY_PW2) {
      char key_id_hex[17];
      encode_hex(mock_hid_hosts[0].id, DEVICE_CONFIG_HID_KEY_ID_SIZE, key_id_hex);
      snprintf(reply, sizeof(reply), "PW2 %s %s %s %s %s",
               key_id_hex, nonce, iv_hex, ct_hex, mac_hex);
    } else {
      snprintf(reply, sizeof(reply), "PW %s %s %s %s",
               nonce, iv_hex, ct_hex, mac_hex);
    }
  }
  assert(touch_pin_hid_submit_response(reply));
}

#undef xSemaphoreCreateBinary
#define xSemaphoreCreateBinary() mock_create_binary_sem()

#include "touch_pin_hid.c"

static void reset_harness(device_mode_t mode) {
  mock_now_us = 10000000; // 10 s uptime
  mock_binary_sem = 0;
  mock_timer_at_us = -1;
  mock_ble_disconnect_at_us = -1;
  mock_queue_full = false;
  memset(mock_queue_item, 0, sizeof(mock_queue_item));

  mock_mode = mode;
  mock_typing_delay_ms = 1;
  mock_submit_enter = true;
  mock_hid_host_count = 1;
  memset(mock_hid_hosts, 0, sizeof(mock_hid_hosts));
  for (size_t i = 0; i < DEVICE_CONFIG_MAX_HID_HOSTS; i++) {
    memset(mock_hid_hosts[i].id, (uint8_t)(i + 1), DEVICE_CONFIG_HID_KEY_ID_SIZE);
    memset(mock_hid_hosts[i].key, (uint8_t)(0x10 + i), 32);
  }

  mock_ble_hid_ready = true;
  mock_ble_console_ready = true;
  mock_ble_session = 1;
  mock_ble_fail_on_report = 0;
  mock_ble_bump_session_after_report = 0;

  ble_report_count = 0;
  ble_send_attempts = 0;
  usb_report_count = 0;
  usb_completed_count = 0;
  mock_usb_hid_ready = true;
  memset(ble_reports, 0, sizeof(ble_reports));
  memset(usb_reports, 0, sizeof(usb_reports));

  mock_helper_reply_mode = HELPER_REPLY_NONE;
  snprintf(mock_helper_password, sizeof(mock_helper_password), "Ab");
  console_line_count = 0;
  event_line_count = 0;
  memset(console_lines, 0, sizeof(console_lines));
  memset(event_lines, 0, sizeof(event_lines));
  memset(event_ble_reports_snapshot, 0, sizeof(event_ble_reports_snapshot));

  // Reset touch_pin_hid.c internal state
  hid_session = 0;
  hid_transfer = HID_IDLE;
  password_request_nonce[0] = '\0';
  event_counter = 0;
  device_log_next = 0;
  device_log_count = 0;
  host_screen = HOST_SCREEN_NONE;
  host_screen_at = 0;

  touch_pin_hid_start();
}

static bool has_logged_event(const char *event_name) {
  console_line_count = 0;
  touch_pin_hid_send_logs();
  char needle[64];
  snprintf(needle, sizeof(needle), "event=%s ", event_name);
  for (int i = 0; i < console_line_count; i++) {
    if (strstr(console_lines[i], needle) != NULL) return true;
  }
  return false;
}

static void test_ble_pacing_floor_and_override(void) {
  // Scenario 1: DEVICE_MODE_BLE with typing_delay_ms = 1 enforces >= 10 ms floor
  // and routes via ble_transport_hid_send_report(), NOT tud_hid_keyboard_report().
  reset_harness(DEVICE_MODE_BLE);
  mock_typing_delay_ms = 1;
  mock_submit_enter = true;
  const uint8_t pw[] = {'A', 'b'};

  assert(type_ascii_in_session(pw, sizeof(pw), ble_transport_session_id()));
  assert(usb_report_count == 0);
  assert(ble_report_count == 6);

  // Shift+A press, release, b press, release, Enter press, release
  assert(ble_reports[0].modifier == KEYBOARD_MODIFIER_LEFTSHIFT && ble_reports[0].keys[0] == 4);
  assert(ble_reports[1].modifier == 0 && ble_reports[1].keys[0] == 0);
  assert(ble_reports[2].modifier == 0 && ble_reports[2].keys[0] == 5);
  assert(ble_reports[3].modifier == 0 && ble_reports[3].keys[0] == 0);
  assert(ble_reports[4].modifier == 0 && ble_reports[4].keys[0] == HID_KEY_ENTER);
  assert(ble_reports[5].modifier == 0 && ble_reports[5].keys[0] == 0);

  for (int i = 1; i < ble_report_count; i++) {
    assert(ble_reports[i].sent_at_us - ble_reports[i - 1].sent_at_us >= 10000);
  }
  assert(mock_now_us - ble_reports[0].sent_at_us >= 6 * 10000LL);

  // Scenario 2: typing_delay_ms = 25 honors 25 ms (> 10 ms floor).
  reset_harness(DEVICE_MODE_BLE);
  mock_typing_delay_ms = 25;
  assert(type_ascii_in_session(pw, sizeof(pw), ble_transport_session_id()));
  assert(usb_report_count == 0);
  assert(ble_report_count == 6);
  for (int i = 1; i < ble_report_count; i++) {
    assert(ble_reports[i].sent_at_us - ble_reports[i - 1].sent_at_us >= 25000);
  }
  assert(mock_now_us - ble_reports[0].sent_at_us >= 6 * 25000LL);

  // Regression check: DEVICE_MODE_HID with typing_delay_ms = 1 keeps USB path & 1 ms pacing.
  reset_harness(DEVICE_MODE_HID);
  mock_typing_delay_ms = 1;
  assert(type_ascii_in_session(pw, sizeof(pw), hid_session_id()));
  assert(ble_report_count == 0);
  assert(usb_report_count == 6);
  for (int i = 1; i < usb_report_count; i++) {
    int64_t gap = usb_reports[i].sent_at_us - usb_reports[i - 1].sent_at_us;
    assert(gap >= 1000 && gap < 10000);
  }
}

static void test_ble_disconnect_mid_password_no_enter(void) {
  // Scenario 3a: ble_session increments after the 1st character is typed (2nd report = release).
  // type_ascii_in_session() returns false, does NOT send Enter, and stops immediately.
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_bump_session_after_report = 2; // After 'A' release
  const uint8_t pw[] = {'A', 'b'};
  uint32_t session = ble_transport_session_id();

  assert(!type_ascii_in_session(pw, sizeof(pw), session));
  assert(ble_report_count == 2);
  for (int i = 0; i < ble_report_count; i++) {
    assert(ble_reports[i].keys[0] != HID_KEY_ENTER);
  }

  // Scenario 3b: ble_session increments mid-character (right after 1st char press).
  // Stops immediately without sending release or Enter on the new session.
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_bump_session_after_report = 1; // After 'A' press
  session = ble_transport_session_id();
  assert(!type_ascii_in_session(pw, sizeof(pw), session));
  assert(ble_report_count == 1);
  assert(ble_reports[0].keys[0] != HID_KEY_ENTER);

  // Scenario 3c: BLE disconnect happens during the pacing delay after report 2.
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_disconnect_at_us = mock_now_us + 15000; // During pacing after 'A' release (10..20ms)
  session = ble_transport_session_id();
  assert(!type_ascii_in_session(pw, sizeof(pw), session));
  assert(ble_report_count == 2);
  for (int i = 0; i < ble_report_count; i++) {
    assert(ble_reports[i].keys[0] != HID_KEY_ENTER);
  }

  // Scenario 3d: Notify failure on char 2 press while session still active releases held key,
  // never sends Enter.
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_fail_on_report = 3;
  session = ble_transport_session_id();
  assert(!type_ascii_in_session(pw, sizeof(pw), session));
  assert(ble_send_attempts == 4);
  assert(ble_report_count == 3); // Press 'A', Release 'A', then Release cleanup
  assert(ble_reports[2].modifier == 0 && ble_reports[2].keys[0] == 0);
  for (int i = 0; i < ble_report_count; i++) {
    assert(ble_reports[i].keys[0] != HID_KEY_ENTER);
  }
}

static void test_ble_disconnected_touch_logs_and_aborts(void) {
  fingerprint_match_t match = {.slot = 1, .score = 95};

  // Scenario 4a: ble_transport_hid_ready() == false
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_hid_ready = false;
  mock_ble_console_ready = true;
  handle_fingerprint_match(match);
  assert(event_line_count == 0);
  assert(ble_report_count == 0);
  assert(usb_report_count == 0);
  assert(has_logged_event("ble_disconnected"));

  // Scenario 4b: ble_transport_console_ready() == false
  reset_harness(DEVICE_MODE_BLE);
  mock_ble_hid_ready = true;
  mock_ble_console_ready = false;
  handle_fingerprint_match(match);
  assert(event_line_count == 0);
  assert(ble_report_count == 0);
  assert(usb_report_count == 0);
  assert(has_logged_event("ble_disconnected"));
}

static void test_ble_wake_key_and_pw_skip_suppression(void) {
  fingerprint_match_t match = {.slot = 1, .score = 99};

  // Scenario 5a: HOST_SCREEN_PASSWORD -> sends one Left Shift press + release wake report
  // BEFORE EV/EV2 exchange, then types password over BLE HID.
  reset_harness(DEVICE_MODE_BLE);
  mock_helper_reply_mode = HELPER_REPLY_PW;
  assert(touch_pin_hid_set_host_screen("LOCKED"));
  mock_now_us += 1000000; // 1 s old
  handle_fingerprint_match(match);
  assert(event_line_count == 1);
  assert(strncmp(event_lines[0], "EV ", 3) == 0);
  assert(event_ble_reports_snapshot[0] == 2); // Wake press + release occurred BEFORE EV
  assert(ble_reports[0].modifier == KEYBOARD_MODIFIER_LEFTSHIFT && ble_reports[0].keys[0] == 0);
  assert(ble_reports[1].modifier == 0 && ble_reports[1].keys[0] == 0);
  assert(ble_report_count == 8); // 2 wake + 6 for "Ab\n"
  assert(ble_reports[2].modifier == KEYBOARD_MODIFIER_LEFTSHIFT && ble_reports[2].keys[0] == 4);
  assert(ble_reports[6].keys[0] == HID_KEY_ENTER);
  assert(has_logged_event("hid_typed"));

  // Scenario 5b: Stale HOST_SCREEN_UNLOCKED (> 5 s / > 6 s) with EV2 multi-host ->
  // sends wake key before EV2 exchange and decrypts PW2.
  reset_harness(DEVICE_MODE_BLE);
  mock_hid_host_count = 2;
  mock_helper_reply_mode = HELPER_REPLY_PW2;
  assert(touch_pin_hid_set_host_screen("UNLOCKED"));
  mock_now_us += 7000000; // 7 s stale
  handle_fingerprint_match(match);
  assert(event_line_count == 1);
  assert(strncmp(event_lines[0], "EV2 ", 4) == 0);
  assert(event_ble_reports_snapshot[0] == 2);
  assert(ble_reports[0].modifier == KEYBOARD_MODIFIER_LEFTSHIFT && ble_reports[0].keys[0] == 0);
  assert(ble_reports[1].modifier == 0 && ble_reports[1].keys[0] == 0);
  assert(ble_report_count == 8);
  assert(has_logged_event("hid_typed"));

  // Scenario 5c: Fresh HOST_SCREEN_UNLOCKED -> NO wake key, sends EV, helper's PW_SKIP
  // suppresses typing completely.
  reset_harness(DEVICE_MODE_BLE);
  mock_helper_reply_mode = HELPER_REPLY_PW_SKIP;
  assert(touch_pin_hid_set_host_screen("UNLOCKED"));
  mock_now_us += 1000000; // 1 s fresh
  handle_fingerprint_match(match);
  assert(event_line_count == 1);
  assert(strncmp(event_lines[0], "EV ", 3) == 0);
  assert(event_ble_reports_snapshot[0] == 0);
  assert(ble_report_count == 0);
  assert(usb_report_count == 0);
  assert(has_logged_event("hid_input_blocked"));
}

static void test_usb_detach_does_not_cancel_ble_password_request(void) {
  reset_harness(DEVICE_MODE_BLE);
  const char nonce[] = "11111111111111111111111111111111";
  assert(begin_password_request(nonce, ble_transport_session_id()));
  touch_pin_hid_usb_detached();
  char skip[128];
  char mac_hex[65];
  memset(mac_hex, 'a', 64);
  mac_hex[64] = '\0';
  snprintf(skip, sizeof(skip), "PW_SKIP %s %s", nonce, mac_hex);
  assert(touch_pin_hid_submit_response(skip));
  end_password_request();

  // BLE disconnect while waiting for PW/PW2 aborts within <= 100 ms instead of
  // hanging for the full 6000 ms timeout and leaves no keystrokes/Enter sent.
  reset_harness(DEVICE_MODE_BLE);
  assert(touch_pin_hid_set_host_screen("UNLOCKED"));
  mock_now_us += 1000000;
  mock_helper_reply_mode = HELPER_REPLY_NONE;
  mock_ble_disconnect_at_us = mock_now_us + 75000; // Disconnect at 75 ms
  int64_t started_us = mock_now_us;
  fingerprint_match_t match = {.slot = 1, .score = 99};
  handle_fingerprint_match(match);
  assert(event_line_count == 1);
  assert(ble_report_count == 0);
  assert(mock_now_us - started_us <= 150000);
  assert(has_logged_event("hid_failed"));
}

int main(void) {
  test_ble_pacing_floor_and_override();
  test_ble_disconnect_mid_password_no_enter();
  test_ble_disconnected_touch_logs_and_aborts();
  test_ble_wake_key_and_pw_skip_suppression();
  test_usb_detach_does_not_cancel_ble_password_request();
  return 0;
}
