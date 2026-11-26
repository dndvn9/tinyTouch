#include <assert.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ble_transport.h"
#include "config_console.h"
#include "device_config.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "fingerprint.h"
#include "firmware_update.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host_pairing.h"
#include "mbedtls/base64.h"
#include "mbedtls/md.h"
#include "nvs_flash.h"
#include "piv.h"
#include "touch_pin_hid.h"
#include "tusb.h"
#include "usb_ccid.h"

// ---- Mock OS & HAL state ----
static int64_t mock_now_us;
static int mock_mutexes[16];
static int mock_mutex_count;
static int mock_binary_sem;
static int mock_rx_signal_gives;
static int mock_delay_calls;
static int mock_restart_calls;
static int mock_restart_order;
static int mock_ble_stop_order;
static int mock_order_counter;

int64_t esp_timer_get_time(void) { return mock_now_us; }
TickType_t xTaskGetTickCount(void) { return (TickType_t)(mock_now_us / 1000); }
void vTaskDelay(TickType_t ticks) {
  mock_delay_calls++;
  mock_now_us += (int64_t)ticks * 1000LL;
}
void vTaskDelete(TaskHandle_t task) { (void)task; }
void esp_restart(void) {
  mock_restart_calls++;
  mock_restart_order = ++mock_order_counter;
}

SemaphoreHandle_t xSemaphoreCreateMutex(void) {
  assert(mock_mutex_count < (int)(sizeof(mock_mutexes) / sizeof(mock_mutexes[0])));
  mock_mutexes[mock_mutex_count] = 0;
  return &mock_mutexes[mock_mutex_count++];
}

SemaphoreHandle_t mock_create_binary_sem(void) {
  mock_binary_sem = 0;
  return &mock_binary_sem;
}

int xSemaphoreTake(SemaphoreHandle_t sem, TickType_t ticks) {
  (void)ticks;
  if (sem == &mock_binary_sem) {
    if (*sem == 0) return pdFALSE;
    *sem = 0;
    return pdTRUE;
  }
  assert(*sem == 0);
  *sem = 1;
  return pdTRUE;
}

int xSemaphoreGive(SemaphoreHandle_t sem) {
  if (sem == &mock_binary_sem) {
    mock_rx_signal_gives++;
    *sem = 1;
    return pdTRUE;
  }
  assert(*sem == 1);
  *sem = 0;
  return pdTRUE;
}

esp_err_t nvs_flash_erase(void) { return ESP_OK; }
esp_err_t nvs_flash_init(void) { return ESP_OK; }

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
int mbedtls_base64_decode(unsigned char *dst, size_t dlen, size_t *olen,
                          const unsigned char *src, size_t slen) {
  (void)src;
  if (slen == 0 || (slen % 4) != 0) return -1;
  size_t out_len = (slen / 4) * 3;
  if (out_len > dlen) return -1;
  memset(dst, 0x55, out_len);
  *olen = out_len;
  return 0;
}

// ---- Mock USB CDC ----
static bool mock_usb_connected = true;
static char usb_rx_buf[8192];
static size_t usb_rx_len;
static char usb_tx_buf[16384];
static size_t usb_tx_len;

static void usb_rx_push(const char *data) {
  size_t n = strlen(data);
  assert(usb_rx_len + n <= sizeof(usb_rx_buf));
  memcpy(usb_rx_buf + usb_rx_len, data, n);
  usb_rx_len += n;
}

bool tud_cdc_connected(void) { return mock_usb_connected; }
uint32_t tud_cdc_available(void) { return (uint32_t)usb_rx_len; }
uint32_t tud_cdc_read(void *buffer, uint32_t bufsize) {
  size_t n = usb_rx_len < bufsize ? usb_rx_len : bufsize;
  if (n > 0) {
    memcpy(buffer, usb_rx_buf, n);
    memmove(usb_rx_buf, usb_rx_buf + n, usb_rx_len - n);
    usb_rx_len -= n;
  }
  return (uint32_t)n;
}
uint32_t tud_cdc_write(const void *buffer, uint32_t bufsize) {
  assert(usb_tx_len + bufsize <= sizeof(usb_tx_buf));
  memcpy(usb_tx_buf + usb_tx_len, buffer, bufsize);
  usb_tx_len += bufsize;
  return bufsize;
}
uint32_t tud_cdc_write_flush(void) { return 0; }

// ---- Mock BLE Transport ----
static bool mock_ble_active;
static bool mock_ble_connected;
static bool mock_ble_encrypted;
static bool mock_ble_bonded;
static bool mock_ble_clear_bonds_fail;
static uint32_t mock_ble_session = 1;
static int mock_ble_clear_bonds_calls;
static int mock_ble_disconnect_stop_calls;
static char ble_rx_buf[8192];
static size_t ble_rx_len;
static char ble_tx_buf_cap[16384];
static size_t ble_tx_len;

static void ble_rx_push(const char *data) {
  size_t n = strlen(data);
  assert(ble_rx_len + n <= sizeof(ble_rx_buf));
  memcpy(ble_rx_buf + ble_rx_len, data, n);
  ble_rx_len += n;
}

bool ble_transport_start(ble_transport_rx_cb_t rx_cb,
                         ble_transport_disconnect_cb_t disconnect_cb) {
  (void)rx_cb; (void)disconnect_cb;
  mock_ble_active = true;
  return true;
}
bool ble_transport_is_active(void) { return mock_ble_active; }
bool ble_transport_is_connected(void) { return mock_ble_active && mock_ble_connected; }
bool ble_transport_is_encrypted(void) {
  return mock_ble_active && mock_ble_connected && mock_ble_encrypted;
}
bool ble_transport_has_bonds(void) { return mock_ble_active && mock_ble_bonded; }
uint32_t ble_transport_session_id(void) { return mock_ble_session; }
bool ble_transport_clear_bonds(void) {
  mock_ble_clear_bonds_calls++;
  if (!mock_ble_active || mock_ble_clear_bonds_fail) return false;
  mock_ble_bonded = false;
  return true;
}
bool ble_transport_console_ready(void) {
  return mock_ble_active && mock_ble_connected && mock_ble_encrypted;
}
size_t ble_transport_console_available(void) { return ble_rx_len; }
size_t ble_transport_console_read(char *out, size_t max_len) {
  size_t n = ble_rx_len < max_len ? ble_rx_len : max_len;
  if (n > 0) {
    memcpy(out, ble_rx_buf, n);
    memmove(ble_rx_buf, ble_rx_buf + n, ble_rx_len - n);
    ble_rx_len -= n;
  }
  return n;
}
bool ble_transport_console_write(const char *data, size_t len, int64_t deadline_us) {
  (void)deadline_us;
  if (!ble_transport_console_ready()) return false;
  assert(ble_tx_len + len <= sizeof(ble_tx_buf_cap));
  memcpy(ble_tx_buf_cap + ble_tx_len, data, len);
  ble_tx_len += len;
  return true;
}
bool ble_transport_hid_ready(void) { return ble_transport_console_ready(); }
bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]) {
  (void)modifier; (void)keys;
  return ble_transport_hid_ready();
}
void ble_transport_disconnect_and_stop(void) {
  mock_ble_disconnect_stop_calls++;
  mock_ble_stop_order = ++mock_order_counter;
  mock_ble_active = false;
  mock_ble_connected = false;
  mock_ble_encrypted = false;
}

// ---- Mock Subsystems ----
static atomic_uint mock_epoch;
unsigned host_pairing_epoch(void) { return atomic_load(&mock_epoch); }
void host_pairing_usb_reset(void) { atomic_fetch_add(&mock_epoch, 1); }
bool host_pairing_open(const uint8_t peer[65], uint8_t public_key[65]) {
  (void)peer; (void)public_key; return false;
}
bool host_pairing_finish(const uint8_t packet[68], uint8_t id[8], uint8_t key[32]) {
  (void)packet; (void)id; (void)key; return false;
}

static device_mode_t mock_mode = DEVICE_MODE_PIV;
static bool mock_set_mode_fail;
device_mode_t device_config_mode(void) { return mock_mode; }
const char *device_config_mode_name(void) {
  if (mock_mode == DEVICE_MODE_BLE) return "ble";
  if (mock_mode == DEVICE_MODE_HID) return "hid";
  return "piv";
}
bool device_config_set_mode(device_mode_t mode) {
  if (mock_set_mode_fail || mode > DEVICE_MODE_BLE) return false;
  mock_mode = mode;
  return true;
}
size_t device_config_hid_host_count(void) { return 1; }
size_t device_config_copy_hid_hosts(device_hid_host_t hosts[DEVICE_CONFIG_MAX_HID_HOSTS]) {
  memset(hosts, 0, sizeof(device_hid_host_t) * DEVICE_CONFIG_MAX_HID_HOSTS);
  return 0;
}
bool device_config_add_hid_host(const uint8_t id[8], const uint8_t key[32]) {
  (void)id; (void)key; return true;
}
bool device_config_remove_hid_host(const uint8_t id[8]) { (void)id; return true; }
bool device_config_set_fingerprint_profile_views(uint8_t views) { (void)views; return true; }
uint16_t device_config_typing_delay_ms(void) { return 1; }
bool device_config_set_typing_delay_ms(uint16_t value) { (void)value; return true; }
bool device_config_submit_enter(void) { return true; }
bool device_config_set_submit_enter(bool value) { (void)value; return true; }
uint16_t device_config_touch_cooldown_ms(void) { return 800; }
bool device_config_set_touch_cooldown_ms(uint16_t value) { (void)value; return true; }
bool device_config_factory_reset(void) { mock_mode = DEVICE_MODE_PIV; return true; }
device_led_mode_t device_config_led_mode(void) { return DEVICE_LED_ON; }
const char *device_config_led_mode_name(void) { return "on"; }
bool device_config_set_led_mode(device_led_mode_t value) { (void)value; return true; }
device_options_t device_config_options(void) { return (device_options_t){.version = 1}; }
bool device_config_set_option(device_option_t option, uint16_t value) {
  (void)option; (void)value; return true;
}
bool device_config_piv_touch_enabled(void) { return false; }
bool device_config_set_piv_touch_enabled(bool value) { (void)value; return true; }
uint16_t device_config_piv_wake_delay_ms(void) { return 700; }
bool device_config_set_piv_wake_delay_ms(uint16_t value) { (void)value; return true; }
uint16_t device_config_piv_delay_ms(void) { return 50; }
bool device_config_set_piv_delay_ms(uint16_t value) { (void)value; return true; }

static int mock_fp_count = 1;
static bool mock_fp_auth_ok = true;
int fingerprint_count(void) { return mock_fp_count; }
bool fingerprint_is_ready(void) { return mock_fp_count >= 0; }
bool fingerprint_authorize_prompted(void (*prompt)(void)) {
  if (prompt) prompt();
  return mock_fp_auth_ok;
}
bool fingerprint_delete_all(void) { return true; }
bool fingerprint_inventory(fingerprint_inventory_t *inv) {
  memset(inv, 0, sizeof(*inv));
  inv->capacity = 40;
  return true;
}
bool fingerprint_enroll_finger(unsigned finger, bool replace, void (*prompt)(const char *),
                               bool (*connected)(void)) {
  (void)finger; (void)replace; (void)prompt; (void)connected;
  return false;
}
bool fingerprint_delete_finger(unsigned finger) { (void)finger; return true; }
const char *fingerprint_led_control_status(void) { return "software"; }
bool fingerprint_led_update_pending(void) { return false; }
bool fingerprint_set_led_mode(device_led_mode_t mode) { (void)mode; return true; }
bool fingerprint_set_option(device_option_t option, uint16_t value) {
  (void)option; (void)value; return true;
}
bool fingerprint_preview_led(uint8_t c, uint8_t e, uint16_t d) {
  (void)c; (void)e; (void)d; return true;
}
unsigned finger_profiles_count(uint64_t mask) { (void)mask; return 0; }
uint64_t finger_profiles_block(unsigned finger) { (void)finger; return 0; }
bool finger_profiles_block_fits(unsigned finger, unsigned capacity) {
  (void)finger; (void)capacity; return false;
}

static bool mock_ota_active;
static bool mock_ota_staged;
static size_t mock_ota_written;
static int mock_ota_abort_calls;

bool firmware_update_begin(size_t size, const uint8_t expected_sha256[32]) {
  (void)size; (void)expected_sha256;
  mock_ota_active = true;
  mock_ota_written = 0;
  return true;
}
bool firmware_update_write(size_t offset, const uint8_t *data, size_t length) {
  (void)data;
  if (!mock_ota_active || offset != mock_ota_written) return false;
  mock_ota_written += length;
  return true;
}
bool firmware_update_commit(void) {
  if (!mock_ota_active) return false;
  mock_ota_active = false;
  mock_ota_staged = true;
  return true;
}
void firmware_update_abort(void) {
  mock_ota_abort_calls++;
  mock_ota_active = false;
  mock_ota_written = 0;
}
bool firmware_update_active(void) { return mock_ota_active; }
bool firmware_update_staged(void) { return mock_ota_staged; }
size_t firmware_update_written(void) { return mock_ota_written; }

void piv_identity_hash(char out[41]) {
  memset(out, '0', 40);
  out[40] = '\0';
}
bool piv_uses_provisioned_keys(void) { return false; }
void piv_reload_keys(void) {}
void piv_note_configuration_presence(void) {}
void piv_note_user_presence(void) {}
bool piv_create_identity(void) { return false; }

static char mock_last_pw_response[128];
bool touch_pin_hid_prove(const char *request, char result[65]) {
  (void)request; (void)result; return false;
}
bool touch_pin_hid_submit_response(const char *response) {
  snprintf(mock_last_pw_response, sizeof(mock_last_pw_response), "%s", response);
  return true;
}
void touch_pin_hid_send_logs(void) {
  config_console_send_line("LOG ms=10 event=boot value=0");
  config_console_send_line("OK LOGS");
}
bool touch_pin_hid_set_host_screen(const char *state) { (void)state; return true; }

void usb_ccid_begin_console_command(void) {}
void usb_ccid_end_console_command(void) {}
void usb_ccid_open_setup(void) {}
void usb_ccid_rescan(void) {}
bool usb_ccid_touch_enabled(void) { return false; }
bool usb_ccid_piv_visible(void) { return false; }
void usb_ccid_touch_begin(void) {}
void usb_ccid_touch_cancel(void) {}
bool usb_ccid_wait_for_piv(void) { return true; }

// Ensure binary semaphore creation uses the mock binary sem rather than mutexes.
#undef xSemaphoreCreateBinary
#define xSemaphoreCreateBinary() mock_create_binary_sem()

#include "config_console.c"

static void clear_outputs(void) {
  memset(usb_tx_buf, 0, sizeof(usb_tx_buf));
  usb_tx_len = 0;
  memset(ble_tx_buf_cap, 0, sizeof(ble_tx_buf_cap));
  ble_tx_len = 0;
}

static void reset_console_harness(void) {
  mock_now_us = 1000000;
  mock_mutex_count = 0;
  mock_binary_sem = 0;
  mock_rx_signal_gives = 0;
  mock_delay_calls = 0;
  mock_restart_calls = 0;
  mock_restart_order = 0;
  mock_ble_stop_order = 0;
  mock_order_counter = 0;
  atomic_store(&mock_epoch, 0);

  mock_usb_connected = true;
  usb_rx_len = 0;
  ble_rx_len = 0;
  clear_outputs();

  mock_ble_active = false;
  mock_ble_connected = false;
  mock_ble_encrypted = false;
  mock_ble_bonded = false;
  mock_ble_clear_bonds_fail = false;
  mock_ble_session = 1;
  mock_ble_clear_bonds_calls = 0;
  mock_ble_disconnect_stop_calls = 0;

  mock_mode = DEVICE_MODE_PIV;
  mock_set_mode_fail = false;
  mock_fp_count = 1;
  mock_fp_auth_ok = true;
  mock_ota_active = false;
  mock_ota_staged = false;
  mock_ota_written = 0;
  mock_ota_abort_calls = 0;
  memset(mock_last_pw_response, 0, sizeof(mock_last_pw_response));

  clear_ota();
  authorized_until = 0;
  authorized_epoch = 0;
  atomic_store(&ble_disconnected_event, false);
  atomic_store(&active_reply_channel, CONSOLE_CHANNEL_USB);
  memset(&usb_rx, 0, sizeof(usb_rx));
  memset(&ble_rx, 0, sizeof(ble_rx));
  enrollment_running = false;
  enrollment_disconnected = false;
  enrollment_over_ble = false;

  config_console_start();
}

static void test_interleaved_usb_and_ble_partial_lines(void) {
  reset_console_harness();
  mock_mode = DEVICE_MODE_BLE;
  mock_ble_active = true;
  mock_ble_connected = true;
  mock_ble_encrypted = true;

  // Feed partial bytes interleaved across USB and BLE.
  usb_rx_push("STA");
  console_step();
  assert(usb_tx_len == 0 && ble_tx_len == 0);

  ble_rx_push("PI");
  console_step();
  assert(usb_tx_len == 0 && ble_tx_len == 0);

  // Finish BLE line first -> BLE receives PONG 6, USB receives nothing.
  ble_rx_push("NG\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "PONG 6\r\n") == 0);
  assert(usb_tx_len == 0);

  // Finish USB line -> USB receives OK STATUS ..., BLE receives nothing new.
  clear_outputs();
  usb_rx_push("TUS\n");
  console_step();
  assert(ble_tx_len == 0);
  assert(strncmp(usb_tx_buf, "OK STATUS ", 10) == 0);
  assert(strstr(usb_tx_buf, "\r\n") != NULL);

  // LOGS over BLE replies strictly on BLE.
  clear_outputs();
  ble_rx_push("LOGS\n");
  console_step();
  assert(usb_tx_len == 0);
  assert(strstr(ble_tx_buf_cap, "LOG ms=10 event=boot value=0\r\n") != NULL);
  assert(strstr(ble_tx_buf_cap, "OK LOGS\r\n") != NULL);

  // Overflowed line on BLE replies ERR LINE strictly on BLE.
  clear_outputs();
  for (size_t i = 0; i < 6000; i++) ble_rx_push("A");
  ble_rx_push("\n");
  console_step();
  assert(usb_tx_len == 0);
  assert(strcmp(ble_tx_buf_cap, "ERR LINE\r\n") == 0);
}

static void test_set_mode_ble_and_clear_bonds_auth_gating(void) {
  reset_console_harness();
  mock_ble_active = true;
  mock_ble_connected = true;
  mock_ble_encrypted = true;
  mock_ble_bonded = true;

  // SET MODE BLE requires AUTH.
  usb_rx_push("SET MODE BLE\n");
  console_step();
  assert(strcmp(usb_tx_buf, "ERR LOCKED run=AUTH\r\n") == 0);
  assert(device_config_mode() == DEVICE_MODE_PIV);

  // BLE CLEAR_BONDS requires AUTH.
  clear_outputs();
  ble_rx_push("BLE CLEAR_BONDS\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "ERR LOCKED run=AUTH\r\n") == 0);
  assert(mock_ble_clear_bonds_calls == 0);

  // Authorize over USB -> SET MODE BLE succeeds.
  clear_outputs();
  usb_rx_push("AUTH\n");
  console_step();
  assert(strstr(usb_tx_buf, "OK AUTH\r\n") != NULL);

  clear_outputs();
  usb_rx_push("SET MODE BLE\n");
  console_step();
  assert(strcmp(usb_tx_buf, "OK SET MODE\r\n") == 0);
  assert(device_config_mode() == DEVICE_MODE_BLE);

  // BLE CLEAR_BONDS succeeds when authorized.
  clear_outputs();
  ble_rx_push("BLE CLEAR_BONDS\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "OK BLE CLEAR_BONDS\r\n") == 0);
  assert(mock_ble_clear_bonds_calls == 1);
  assert(!mock_ble_bonded);

  // Failure path when ble_transport_clear_bonds returns false.
  clear_outputs();
  mock_ble_clear_bonds_fail = true;
  ble_rx_push("BLE CLEAR_BONDS\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "ERR BLE CLEAR_BONDS\r\n") == 0);
}

static void test_ota_reboot_gating_and_stop_order(void) {
  reset_console_harness();
  mock_mode = DEVICE_MODE_BLE;
  mock_ble_active = true;
  mock_ble_connected = true;
  mock_ble_encrypted = true;

  // Rejected when no OTA update is staged.
  ble_rx_push("OTA REBOOT\n");
  console_step();
  assert(strncmp(ble_tx_buf_cap, "ERR OTA REBOOT", 14) == 0);
  assert(mock_ble_disconnect_stop_calls == 0);
  assert(mock_restart_calls == 0);

  // Succeeds when staged: replies OK OTA REBOOT, disconnects/stops BLE, then restarts.
  clear_outputs();
  mock_ota_staged = true;
  ble_rx_push("OTA REBOOT\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "OK OTA REBOOT\r\n") == 0);
  assert(mock_delay_calls >= 1);
  assert(mock_ble_disconnect_stop_calls == 1);
  assert(mock_restart_calls == 1);
  assert(mock_ble_stop_order < mock_restart_order);
}

static void test_ble_disconnect_cleanup_and_ota_channel_safety(void) {
  reset_console_harness();
  mock_mode = DEVICE_MODE_BLE;
  mock_ble_active = true;
  mock_ble_connected = true;
  mock_ble_encrypted = true;

  const char *tok = "0123456789abcdef0123456789abcdef";
  const char *sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

  // 1. Authorize over BLE -> disconnect bumps epoch & invalidates AUTH immediately.
  ble_rx_push("AUTH\n");
  console_step();
  assert(authorized());
  unsigned epoch_before = host_pairing_epoch();
  config_console_ble_disconnected();
  assert(host_pairing_epoch() > epoch_before);
  assert(!authorized());
  assert(mock_rx_signal_gives >= 1);
  console_step();

  // 2. Authorize over BLE, start BLE OTA, feed partial BLE line, then disconnect.
  clear_outputs();
  ble_rx_push("AUTH\n");
  console_step();
  assert(authorized());

  char begin_cmd[160];
  snprintf(begin_cmd, sizeof(begin_cmd), "OTA BEGIN %s 4096 %s\n", tok, sha);
  clear_outputs();
  ble_rx_push(begin_cmd);
  console_step();
  assert(strcmp(ble_tx_buf_cap, "OK OTA BEGIN next=0\r\n") == 0);
  assert(mock_ota_active);
  assert(ota_token[0] != '\0');

  // Leave a partial fragment in ble_rx before disconnect.
  ble_rx_push("SET ");
  console_step();

  // Disconnect BLE and let console_step handle the disconnect event.
  config_console_ble_disconnected();
  console_step();
  assert(mock_ota_abort_calls == 1);
  assert(!mock_ota_active);
  assert(ota_token[0] == '\0');

  // Subsequent OTA WRITE must fail with ERR OTA WRITE, and stale "SET " must be wiped.
  clear_outputs();
  char write_cmd[128];
  snprintf(write_cmd, sizeof(write_cmd), "OTA WRITE %s 0 AAAA\n", tok);
  ble_rx_push(write_cmd);
  ble_rx_push("PING\n");
  console_step();
  assert(strcmp(ble_tx_buf_cap, "ERR OTA WRITE\r\nPONG 6\r\n") == 0);

  // 3. USB-initiated OTA MUST NOT be aborted by BLE disconnect.
  clear_outputs();
  usb_rx_push("AUTH\n");
  console_step();
  assert(authorized());

  clear_outputs();
  usb_rx_push(begin_cmd);
  console_step();
  assert(strcmp(usb_tx_buf, "OK OTA BEGIN next=0\r\n") == 0);
  assert(mock_ota_active);

  int abort_before = mock_ota_abort_calls;
  config_console_ble_disconnected();
  console_step();
  assert(mock_ota_abort_calls == abort_before);
  assert(mock_ota_active);
  assert(ota_token[0] != '\0');

  clear_outputs();
  usb_rx_push(write_cmd);
  console_step();
  assert(strcmp(usb_tx_buf, "OK OTA WRITE next=3\r\n") == 0);

  // 4. Enrollment channel isolation on disconnect.
  enrollment_running = true;
  enrollment_disconnected = false;
  enrollment_over_ble = true;
  tud_cdc_line_state_cb(0, false, false);
  assert(!enrollment_disconnected);
  config_console_ble_disconnected();
  assert(enrollment_disconnected);
  console_step();

  enrollment_running = true;
  enrollment_disconnected = false;
  enrollment_over_ble = false;
  config_console_ble_disconnected();
  assert(!enrollment_disconnected);
  tud_cdc_line_state_cb(0, false, false);
  assert(enrollment_disconnected);
  console_step();
  enrollment_running = false;
}

static void test_status_fields_event_routing_and_factory_reset(void) {
  reset_console_harness();
  mock_mode = DEVICE_MODE_BLE;
  mock_ble_active = true;
  mock_ble_connected = true;
  mock_ble_encrypted = true;
  mock_ble_bonded = true;

  ble_rx_push("STATUS\n");
  console_step();
  assert(strstr(ble_tx_buf_cap, "mode=ble") != NULL);
  assert(strstr(ble_tx_buf_cap, "ble=1") != NULL);
  assert(strstr(ble_tx_buf_cap, "ble_connected=yes") != NULL);
  assert(strstr(ble_tx_buf_cap, "ble_bonded=yes") != NULL);

  // Event routing in BLE mode -> BLE TX only.
  clear_outputs();
  config_console_send_event_line("EVENT FINGER slot=1");
  assert(strcmp(ble_tx_buf_cap, "EVENT FINGER slot=1\r\n") == 0);
  assert(usb_tx_len == 0);

  // Disconnected/unbonded BLE STATUS over USB.
  clear_outputs();
  mock_ble_connected = false;
  mock_ble_encrypted = false;
  mock_ble_bonded = false;
  usb_rx_push("STATUS\n");
  console_step();
  assert(strstr(usb_tx_buf, "mode=ble") != NULL);
  assert(strstr(usb_tx_buf, "ble=1") != NULL);
  assert(strstr(usb_tx_buf, "ble_connected=no") != NULL);
  assert(strstr(usb_tx_buf, "ble_bonded=no") != NULL);

  // Event routing in PIV mode -> USB TX only.
  mock_mode = DEVICE_MODE_PIV;
  mock_ble_active = false;
  clear_outputs();
  usb_rx_push("STATUS\n");
  console_step();
  assert(strstr(usb_tx_buf, "mode=piv") != NULL);
  assert(strstr(usb_tx_buf, "ble=0") != NULL);
  assert(strstr(usb_tx_buf, "ble_connected=no") != NULL);
  assert(strstr(usb_tx_buf, "ble_bonded=no") != NULL);

  clear_outputs();
  config_console_send_event_line("EV2 nonce 1 2 3");
  assert(strcmp(usb_tx_buf, "EV2 nonce 1 2 3\r\n") == 0);
  assert(ble_tx_len == 0);

  // Factory reset clears bonds only when BLE is active.
  clear_outputs();
  usb_rx_push("AUTH\n");
  console_step();
  mock_ble_clear_bonds_calls = 0;
  usb_rx_push("RESET FACTORY\n");
  console_step();
  assert(strstr(usb_tx_buf, "OK RESET FACTORY\r\n") != NULL);
  assert(mock_ble_clear_bonds_calls == 0);
  assert(!authorized());

  mock_mode = DEVICE_MODE_BLE;
  mock_ble_active = true;
  mock_ble_bonded = true;
  clear_outputs();
  usb_rx_push("AUTH\n");
  console_step();
  usb_rx_push("RESET FACTORY\n");
  console_step();
  assert(strstr(usb_tx_buf, "OK RESET FACTORY\r\n") != NULL);
  assert(mock_ble_clear_bonds_calls == 1);
  assert(!mock_ble_bonded);

  // config_console_ble_rx_ready signals rx_signal.
  int gives_before = mock_rx_signal_gives;
  config_console_ble_rx_ready();
  assert(mock_rx_signal_gives == gives_before + 1);
}

int main(void) {
  test_interleaved_usb_and_ble_partial_lines();
  test_set_mode_ble_and_clear_bonds_auth_gating();
  test_ota_reboot_gating_and_stop_order();
  test_ble_disconnect_cleanup_and_ota_channel_safety();
  test_status_fields_event_routing_and_factory_reset();
  return 0;
}
