#include "touch_pin_hid.h"

#include <stdio.h>
#include <string.h>

#include "ble_transport.h"
#include "class/hid/hid_device.h"
#include "config_console.h"
#include "device_config.h"
#include "esp_log.h"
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
#include "usb_descriptors.h"
#include "usb_ccid.h"

static const char *TAG = "touch_hid";
static const uint8_t ascii_to_keycode[128][2] = {HID_ASCII_TO_KEYCODE};
static QueueHandle_t password_responses;
static SemaphoreHandle_t hid_signal;
static esp_timer_handle_t hid_pacing_timer;
typedef enum { HID_IDLE, HID_PENDING, HID_COMPLETE, HID_FAILED } hid_transfer_t;
static hid_transfer_t hid_transfer;
static portMUX_TYPE hid_transfer_lock = portMUX_INITIALIZER_UNLOCKED;
static uint32_t hid_session;
static char password_request_nonce[33];
static uint32_t event_counter;
static volatile bool usb_sensor_probe_pending;
static volatile TickType_t usb_sensor_probe_at;

#define DEVICE_LOG_CAPACITY 32
typedef struct {
  uint32_t milliseconds;
  const char *event;
  int value;
} device_log_entry_t;
static device_log_entry_t device_log[DEVICE_LOG_CAPACITY];
static size_t device_log_next;
static size_t device_log_count;
static portMUX_TYPE device_log_lock = portMUX_INITIALIZER_UNLOCKED;

void touch_pin_hid_log_event(const char *event, int value) {
  taskENTER_CRITICAL(&device_log_lock);
  device_log[device_log_next] = (device_log_entry_t) {
    .milliseconds = (uint32_t)(esp_timer_get_time() / 1000),
    .event = event,
    .value = value,
  };
  device_log_next = (device_log_next + 1) % DEVICE_LOG_CAPACITY;
  if (device_log_count < DEVICE_LOG_CAPACITY) device_log_count++;
  taskEXIT_CRITICAL(&device_log_lock);
}

void touch_pin_hid_send_logs(void) {
  device_log_entry_t entries[DEVICE_LOG_CAPACITY];
  size_t count;
  taskENTER_CRITICAL(&device_log_lock);
  count = device_log_count;
  size_t first = (device_log_next + DEVICE_LOG_CAPACITY - count) % DEVICE_LOG_CAPACITY;
  for (size_t i = 0; i < count; i++) entries[i] = device_log[(first + i) % DEVICE_LOG_CAPACITY];
  taskEXIT_CRITICAL(&device_log_lock);
  char line[96];
  for (size_t i = 0; i < count; i++) {
    snprintf(line, sizeof(line), "LOG ms=%lu event=%s value=%d",
             (unsigned long)entries[i].milliseconds, entries[i].event, entries[i].value);
    config_console_send_line(line);
  }
  config_console_send_line("OK LOGS");
}

// The helper reports whether macOS expects a password: the screen is locked,
// the login window is showing, or a secure (password) field has focus. Reports
// are advisory. Without a helper, such as at the startup login window, PIV
// entry keeps working as before.
static host_screen_t host_screen;
static int64_t host_screen_at;
static portMUX_TYPE host_screen_lock = portMUX_INITIALIZER_UNLOCKED;

bool touch_pin_hid_set_host_screen(const char *state) {
  host_screen_t next;
  if (strcmp(state, "LOCKED") == 0 || strcmp(state, "SECURE") == 0) next = HOST_SCREEN_PASSWORD;
  else if (strcmp(state, "UNLOCKED") == 0) next = HOST_SCREEN_UNLOCKED;
  else return false;
  taskENTER_CRITICAL(&host_screen_lock);
  bool changed = host_screen != next;
  host_screen = next;
  host_screen_at = esp_timer_get_time();
  taskEXIT_CRITICAL(&host_screen_lock);
  // Log changes only. The helper repeats its report every 2 s.
  if (changed) touch_pin_hid_log_event("host_screen", next);
  return true;
}

static host_screen_t host_screen_report(int64_t *reported_at) {
  taskENTER_CRITICAL(&host_screen_lock);
  host_screen_t state = host_screen;
  *reported_at = host_screen_at;
  taskEXIT_CRITICAL(&host_screen_lock);
  return state;
}

static void secure_wipe(void *data, size_t length) {
  volatile uint8_t *cursor = data;
  while (length--) *cursor++ = 0;
}

static hid_transfer_t hid_transfer_status(void) {
  taskENTER_CRITICAL(&hid_transfer_lock);
  hid_transfer_t state = hid_transfer;
  taskEXIT_CRITICAL(&hid_transfer_lock);
  return state;
}

static void hid_set_transfer(hid_transfer_t state) {
  taskENTER_CRITICAL(&hid_transfer_lock);
  hid_transfer = state;
  taskEXIT_CRITICAL(&hid_transfer_lock);
}

static uint32_t hid_session_id(void) {
  taskENTER_CRITICAL(&hid_transfer_lock);
  uint32_t session = hid_session;
  taskEXIT_CRITICAL(&hid_transfer_lock);
  return session;
}

static void hid_wake(void *arg) {
  (void)arg;
  if (hid_signal) xSemaphoreGive(hid_signal);
}

static void hid_finish_report(bool success) {
  taskENTER_CRITICAL(&hid_transfer_lock);
  if (hid_transfer == HID_PENDING) hid_transfer = success ? HID_COMPLETE : HID_FAILED;
  taskEXIT_CRITICAL(&hid_transfer_lock);
  hid_wake(NULL);
}

#define BLE_HID_MIN_TYPING_DELAY_MS 10

static bool active_ble_mode(void) {
  return device_config_mode() == DEVICE_MODE_BLE;
}

static uint32_t active_hid_session_id(void) {
  return active_ble_mode() ? ble_transport_session_id() : hid_session_id();
}

static bool active_hid_ready(void) {
  return active_ble_mode() ? ble_transport_hid_ready() : tud_hid_ready();
}

static uint16_t effective_typing_delay_ms(void) {
  uint16_t configured = device_config_typing_delay_ms();
  if (active_ble_mode() && configured < BLE_HID_MIN_TYPING_DELAY_MS) {
    return BLE_HID_MIN_TYPING_DELAY_MS;
  }
  return configured;
}

static bool wait_hid_ready(uint32_t session) {
  TickType_t started = xTaskGetTickCount();
  while (!tud_hid_ready() || hid_transfer_status() == HID_PENDING) {
    if (hid_session_id() != session) return false;
    TickType_t elapsed = xTaskGetTickCount() - started;
    if (elapsed >= pdMS_TO_TICKS(2000)) return false;
    xSemaphoreTake(hid_signal, pdMS_TO_TICKS(2000) - elapsed);
  }
  return hid_session_id() == session;
}

static bool wait_after_hid_report(int64_t deadline, uint32_t session) {
  int64_t remaining;
  while ((remaining = deadline - esp_timer_get_time()) > 0) {
    if (esp_timer_start_once(hid_pacing_timer, remaining) != ESP_OK) return false;
    xSemaphoreTake(hid_signal, pdMS_TO_TICKS(2000));
    (void)esp_timer_stop(hid_pacing_timer);
    if (active_ble_mode()) {
      if (!ble_transport_hid_ready() || ble_transport_session_id() != session) return false;
    } else if (hid_transfer_status() != HID_COMPLETE || hid_session_id() != session) {
      return false;
    }
  }
  return true;
}

static bool send_hid_report(uint8_t modifier, const uint8_t *keys, uint32_t session) {
  if (active_ble_mode()) {
    if (!ble_transport_hid_ready() || ble_transport_session_id() != session) return false;
    static const uint8_t zero_keys[6] = {0};
    if (!ble_transport_hid_send_report(modifier, keys ? keys : zero_keys)) return false;
    if (!ble_transport_hid_ready() || ble_transport_session_id() != session) return false;
    int64_t earliest_next = esp_timer_get_time() + effective_typing_delay_ms() * 1000LL;
    return wait_after_hid_report(earliest_next, session);
  }
  if (!wait_hid_ready(session)) return false;
  int64_t earliest_next = esp_timer_get_time() + effective_typing_delay_ms() * 1000LL;
  hid_set_transfer(HID_PENDING);
  if (!tud_hid_keyboard_report(0, modifier, keys)) {
    hid_set_transfer(HID_FAILED);
    return false;
  }
  TickType_t started = xTaskGetTickCount();
  while (hid_transfer_status() == HID_PENDING) {
    TickType_t elapsed = xTaskGetTickCount() - started;
    if (elapsed >= pdMS_TO_TICKS(2000)) return false;
    xSemaphoreTake(hid_signal, pdMS_TO_TICKS(2000) - elapsed);
  }
  if (hid_transfer_status() != HID_COMPLETE || hid_session_id() != session) return false;

  // USB completion and the configured minimum spacing are independent. A
  // high-resolution timer honors 1–9 ms settings without rounding to zero or
  // adding a 10 ms scheduler tick after every keyboard report.
  return wait_after_hid_report(earliest_next, session);
}

static bool send_key(uint8_t modifier, uint8_t key, uint32_t session) {
  uint8_t report[6] = {key, 0, 0, 0, 0, 0};
  return send_hid_report(modifier, report, session) && send_hid_report(0, NULL, session);
}

static bool type_ascii_in_session(const uint8_t *data, size_t length, uint32_t session) {
  if (active_hid_session_id() != session) return false;
  // Validate the complete payload before emitting any key. A malformed helper
  // response must never leave a password prefix in the focused field.
  for (size_t i = 0; i < length; i++) {
    if (data[i] >= 128 || ascii_to_keycode[data[i]][1] == 0) return false;
  }
  for (size_t i = 0; i < length; i++) {
    uint8_t modifier = ascii_to_keycode[data[i]][0] ? KEYBOARD_MODIFIER_LEFTSHIFT : 0;
    if (!send_key(modifier, ascii_to_keycode[data[i]][1], session)) goto failed;
  }
  if (device_config_submit_enter() && !send_key(0, HID_KEY_ENTER, session)) goto failed;
  return true;

failed:
  // Never submit Enter after a partial password. Release any pressed key if
  // the transport can still accept it; a pending transfer must finish first.
  if (active_hid_session_id() == session && active_hid_ready() &&
      (active_ble_mode() || hid_transfer_status() != HID_PENDING)) {
    (void)send_hid_report(0, NULL, session);
  }
  return false;
}

static void bytes_to_hex(const uint8_t *data, size_t length, char *output) {
  static const char digits[] = "0123456789abcdef";
  for (size_t i = 0; i < length; i++) {
    output[i * 2] = digits[data[i] >> 4];
    output[i * 2 + 1] = digits[data[i] & 0x0f];
  }
  output[length * 2] = '\0';
}

static int hex_value(char value) {
  if (value >= '0' && value <= '9') return value - '0';
  if (value >= 'a' && value <= 'f') return value - 'a' + 10;
  if (value >= 'A' && value <= 'F') return value - 'A' + 10;
  return -1;
}

static bool hex_to_bytes(const char *hex, uint8_t *output, size_t output_length) {
  if (strlen(hex) != output_length * 2) return false;
  for (size_t i = 0; i < output_length; i++) {
    int high = hex_value(hex[i * 2]);
    int low = hex_value(hex[i * 2 + 1]);
    if (high < 0 || low < 0) return false;
    output[i] = (uint8_t)((high << 4) | low);
  }
  return true;
}

static bool hmac_sha256(const uint8_t key[32], const char *message, uint8_t output[32]) {
  const mbedtls_md_info_t *info = mbedtls_md_info_from_type(MBEDTLS_MD_SHA256);
  return info && mbedtls_md_hmac(info, key, 32, (const uint8_t *)message,
                                 strlen(message), output) == 0;
}

static bool constant_time_equal(const uint8_t *left, const uint8_t *right, size_t length) {
  uint8_t difference = 0;
  for (size_t i = 0; i < length; i++) difference |= left[i] ^ right[i];
  return difference == 0;
}

static bool decrypt_password(const uint8_t pairing_key[32], const char *expected_nonce,
                             char *response, uint8_t *password, size_t *password_length) {
  char *save = NULL;
  char *kind = strtok_r(response, " ", &save);
  char *nonce = strtok_r(NULL, " ", &save);
  char *iv_hex = strtok_r(NULL, " ", &save);
  char *ciphertext_hex = strtok_r(NULL, " ", &save);
  char *mac_hex = strtok_r(NULL, " ", &save);
  if (!kind || !nonce || !iv_hex || !ciphertext_hex || !mac_hex ||
      strtok_r(NULL, " ", &save) || strcmp(kind, "PW") != 0 ||
      strcmp(nonce, expected_nonce) != 0) return false;

  size_t ciphertext_length = strlen(ciphertext_hex) / 2;
  if ((strlen(ciphertext_hex) & 1) || ciphertext_length > *password_length) return false;

  uint8_t got_mac[32];
  uint8_t expected_mac[32];
  uint8_t iv[16];
  uint8_t ciphertext[160];
  char material[512];
  if (!hex_to_bytes(mac_hex, got_mac, sizeof(got_mac)) ||
      !hex_to_bytes(iv_hex, iv, sizeof(iv)) ||
      !hex_to_bytes(ciphertext_hex, ciphertext, ciphertext_length)) return false;
  if (snprintf(material, sizeof(material), "PW|%s|%s|%s", nonce, iv_hex,
               ciphertext_hex) >= sizeof(material) ||
      !hmac_sha256(pairing_key, material, expected_mac) ||
      !constant_time_equal(got_mac, expected_mac, sizeof(got_mac))) return false;

  char session_material[64];
  uint8_t session_key[32];
  snprintf(session_material, sizeof(session_material), "SESSION|%s", nonce);
  if (!hmac_sha256(pairing_key, session_material, session_key)) return false;

  mbedtls_aes_context aes;
  mbedtls_aes_init(&aes);
  size_t offset = 0;
  uint8_t stream_block[16] = {0};
  int result = mbedtls_aes_setkey_enc(&aes, session_key, 256);
  if (result == 0) {
    result = mbedtls_aes_crypt_ctr(&aes, ciphertext_length, &offset, iv,
                                   stream_block, ciphertext, password);
  }
  mbedtls_aes_free(&aes);
  secure_wipe(session_key, sizeof(session_key));
  secure_wipe(ciphertext, sizeof(ciphertext));
  secure_wipe(stream_block, sizeof(stream_block));
  if (result != 0) return false;
  *password_length = ciphertext_length;
  return true;
}

static bool decrypt_password_v2(const char *expected_nonce, char *response,
                                const device_hid_host_t *hosts, size_t host_count,
                                uint8_t *password, size_t *password_length) {
  char *save = NULL;
  char *kind = strtok_r(response, " ", &save);
  char *key_id_hex = strtok_r(NULL, " ", &save);
  char *nonce = strtok_r(NULL, " ", &save);
  char *iv_hex = strtok_r(NULL, " ", &save);
  char *ciphertext_hex = strtok_r(NULL, " ", &save);
  char *mac_hex = strtok_r(NULL, " ", &save);
  if (!kind || !key_id_hex || !nonce || !iv_hex || !ciphertext_hex || !mac_hex ||
      strtok_r(NULL, " ", &save) || strcmp(kind, "PW2") != 0 ||
      strcmp(nonce, expected_nonce) != 0) return false;

  uint8_t key_id[DEVICE_CONFIG_HID_KEY_ID_SIZE];
  device_hid_host_t host = {0};
  bool found = false;
  if (!hex_to_bytes(key_id_hex, key_id, sizeof(key_id))) return false;
  for (size_t i = 0; i < host_count; i++) {
    if (constant_time_equal(hosts[i].id, key_id, sizeof(key_id))) {
      host = hosts[i];
      found = true;
      break;
    }
  }
  secure_wipe(key_id, sizeof(key_id));
  if (!found) {
    secure_wipe(&host, sizeof(host));
    return false;
  }

  size_t ciphertext_length = strlen(ciphertext_hex) / 2;
  uint8_t got_mac[32];
  uint8_t expected_mac[32];
  uint8_t iv[16];
  uint8_t ciphertext[160];
  uint8_t session_key[32];
  uint8_t stream_block[16] = {0};
  char material[544];
  char session_material[64];
  bool ok = false;
  if ((strlen(ciphertext_hex) & 1) || ciphertext_length > *password_length ||
      !hex_to_bytes(mac_hex, got_mac, sizeof(got_mac)) ||
      !hex_to_bytes(iv_hex, iv, sizeof(iv)) ||
      !hex_to_bytes(ciphertext_hex, ciphertext, ciphertext_length) ||
      snprintf(material, sizeof(material), "PW2|%s|%s|%s|%s", key_id_hex, nonce,
               iv_hex, ciphertext_hex) >= sizeof(material) ||
      !hmac_sha256(host.key, material, expected_mac) ||
      !constant_time_equal(got_mac, expected_mac, sizeof(got_mac))) goto done;

  snprintf(session_material, sizeof(session_material), "SESSION|%s", nonce);
  if (!hmac_sha256(host.key, session_material, session_key)) goto done;
  mbedtls_aes_context aes;
  mbedtls_aes_init(&aes);
  size_t offset = 0;
  int result = mbedtls_aes_setkey_enc(&aes, session_key, 256);
  if (result == 0) {
    result = mbedtls_aes_crypt_ctr(&aes, ciphertext_length, &offset, iv,
                                   stream_block, ciphertext, password);
  }
  mbedtls_aes_free(&aes);
  if (result == 0) {
    *password_length = ciphertext_length;
    ok = true;
  }

done:
  secure_wipe(&host, sizeof(host));
  secure_wipe(got_mac, sizeof(got_mac));
  secure_wipe(expected_mac, sizeof(expected_mac));
  secure_wipe(ciphertext, sizeof(ciphertext));
  secure_wipe(session_key, sizeof(session_key));
  secure_wipe(stream_block, sizeof(stream_block));
  return ok;
}

bool touch_pin_hid_prove(const char *request, char result[65]) {
  // Fixed-width host ID, device event nonce and a fresh host challenge.
  if (strlen(request) != 82 || request[16] != ' ' || request[49] != ' ') return false;
  for (size_t i = 0; i < 82; i++)
    if (i != 16 && i != 49 && hex_value(request[i]) < 0) return false;
  taskENTER_CRITICAL(&hid_transfer_lock);
  bool pending = password_request_nonce[0] && !memcmp(password_request_nonce, request+17, 32);
  taskEXIT_CRITICAL(&hid_transfer_lock);
  if (!pending) return false;
  device_hid_host_t hosts[DEVICE_CONFIG_MAX_HID_HOSTS];
  size_t count = device_config_copy_hid_hosts(hosts);
  char material[90], identifier[17];
  uint8_t mac[32];
  bool ok = false;
  snprintf(material, sizeof(material), "PROVE|%s", request);
  for (size_t i = 0; i < count; i++) {
    bytes_to_hex(hosts[i].id, sizeof(hosts[i].id), identifier);
    if (!memcmp(request, identifier, 16)) {
      ok = hmac_sha256(hosts[i].key, material, mac);
      if (ok) bytes_to_hex(mac, sizeof(mac), result);
      break;
    }
  }
  secure_wipe(mac, sizeof(mac));
  secure_wipe(hosts, sizeof(hosts));
  return ok;
}

static bool begin_password_request(const char *nonce, uint32_t session) {
  xQueueReset(password_responses);
  if (active_ble_mode()) {
    if (ble_transport_session_id() != session || !ble_transport_console_ready()) {
      return false;
    }
    taskENTER_CRITICAL(&hid_transfer_lock);
    memcpy(password_request_nonce, nonce, sizeof(password_request_nonce));
    taskEXIT_CRITICAL(&hid_transfer_lock);
    if (ble_transport_session_id() != session) {
      taskENTER_CRITICAL(&hid_transfer_lock);
      password_request_nonce[0] = '\0';
      taskEXIT_CRITICAL(&hid_transfer_lock);
      return false;
    }
    return true;
  }
  taskENTER_CRITICAL(&hid_transfer_lock);
  bool current = hid_session == session;
  if (current) memcpy(password_request_nonce, nonce, sizeof(password_request_nonce));
  taskEXIT_CRITICAL(&hid_transfer_lock);
  return current;
}

static void end_password_request(void) {
  taskENTER_CRITICAL(&hid_transfer_lock);
  password_request_nonce[0] = '\0';
  taskEXIT_CRITICAL(&hid_transfer_lock);
}

// An authenticated refusal completes this request without releasing a password.
static bool valid_password_skip(const char *response, const char *nonce,
                                const device_hid_host_t *hosts, size_t host_count) {
  char material[41];
  uint8_t supplied[32], expected[32];
  if (strncmp(response, "PW_SKIP ", 8) != 0 || strlen(response) != 105 ||
      memcmp(response + 8, nonce, 32) != 0 || response[40] != ' ' ||
      !hex_to_bytes(response + 41, supplied, sizeof(supplied))) return false;
  snprintf(material, sizeof(material), "PW_SKIP|%s", nonce);
  for (size_t i = 0; i < host_count; i++) {
    if (hmac_sha256(hosts[i].key, material, expected) &&
        constant_time_equal(supplied, expected, sizeof(expected))) return true;
  }
  return false;
}

static bool active_console_ready(uint32_t session) {
  if (active_ble_mode()) {
    return ble_transport_session_id() == session &&
           ble_transport_console_ready() &&
           ble_transport_hid_ready();
  }
  return hid_session_id() == session;
}

static bool wait_for_password(const char *nonce, uint32_t session,
                              const device_hid_host_t *hosts, size_t host_count,
                              bool legacy, TickType_t timeout, char response[640],
                              uint8_t *password, size_t *password_length) {
  TickType_t started = xTaskGetTickCount();
  size_t capacity = *password_length;
  while (active_console_ready(session)) {
    TickType_t elapsed = xTaskGetTickCount() - started;
    if (elapsed >= timeout) return false;
    TickType_t step = timeout - elapsed;
    if (active_ble_mode() && step > pdMS_TO_TICKS(50)) {
      step = pdMS_TO_TICKS(50);
    }
    if (xQueueReceive(password_responses, response, step) != pdTRUE) {
      continue;
    }
    if (!active_console_ready(session)) return false;
    *password_length = capacity;
    bool valid = false;
    if (valid_password_skip(response, nonce, hosts, host_count)) {
      *password_length = 0;
      return true;
    }
    if (host_count > 1 && strncmp(response, "PW2 ", 4) == 0) {
      valid = decrypt_password_v2(nonce, response, hosts, host_count, password, password_length);
    } else if (legacy && strncmp(response, "PW ", 3) == 0) {
      valid = decrypt_password(hosts[0].key, nonce, response, password, password_length);
    }
    if (valid) return true;
    // A delayed or malformed reply must not consume the current touch. Keep
    // the original deadline while waiting for an authenticated response.
    secure_wipe(response, 640);
    secure_wipe(password, capacity);
  }
  return false;
}

static bool request_and_type_password_in_session(fingerprint_match_t match,
                                               uint32_t session) {
  uint8_t pairing_key[32];
  uint8_t nonce_bytes[16];
  uint8_t event_mac[32];
  char nonce[33];
  char mac_hex[65];
  char material[128];
  char event[896];
  char response[640];
  uint8_t password[160];
  device_hid_host_t hosts[DEVICE_CONFIG_MAX_HID_HOSTS] = {0};
  size_t password_length = sizeof(password);
  bool result = false;

  size_t host_count = device_config_copy_hid_hosts(hosts);
  if (host_count == 0) return false;
  memcpy(pairing_key, hosts[0].key, sizeof(pairing_key));
  esp_fill_random(nonce_bytes, sizeof(nonce_bytes));
  bytes_to_hex(nonce_bytes, sizeof(nonce_bytes), nonce);
  event_counter++;
  if (!begin_password_request(nonce, session)) goto done;
  if (host_count == 1) {
    snprintf(material, sizeof(material), "EV|%s|%lu|%u|%u", nonce,
             (unsigned long)event_counter, match.slot, match.score);
    if (!hmac_sha256(pairing_key, material, event_mac)) goto done;
    bytes_to_hex(event_mac, sizeof(event_mac), mac_hex);
    snprintf(event, sizeof(event), "EV %s %lu %u %u %s", nonce,
             (unsigned long)event_counter, match.slot, match.score, mac_hex);
    touch_pin_hid_log_event("hid_requested", match.slot);
    config_console_send_event_line(event);
    if (!wait_for_password(nonce, session, hosts, host_count, true,
                           pdMS_TO_TICKS(6000), response, password, &password_length)) goto done;
  } else {
    int used = snprintf(event, sizeof(event), "EV2 %s %lu %u %u", nonce,
                        (unsigned long)event_counter, match.slot, match.score);
    for (size_t i = 0; i < host_count && used > 0 && (size_t)used < sizeof(event); i++) {
      const device_hid_host_t *host = &hosts[i];
      char id_hex[DEVICE_CONFIG_HID_KEY_ID_SIZE * 2 + 1];
      bytes_to_hex(host->id, sizeof(host->id), id_hex);
      snprintf(material, sizeof(material), "EV2|%s|%s|%lu|%u|%u", id_hex, nonce,
               (unsigned long)event_counter, match.slot, match.score);
      if (!hmac_sha256(host->key, material, event_mac)) goto done;
      bytes_to_hex(event_mac, sizeof(event_mac), mac_hex);
      used += snprintf(event + used, sizeof(event) - used, " %s:%s", id_hex, mac_hex);
    }
    if (used <= 0 || (size_t)used >= sizeof(event)) goto done;
    touch_pin_hid_log_event("hid_requested", match.slot);
    config_console_send_event_line(event);
    if (!wait_for_password(nonce, session, hosts, host_count, false,
                           pdMS_TO_TICKS(1500), response, password, &password_length)) {
      if (!active_console_ready(session)) goto done;
      password_length = sizeof(password);
      snprintf(material, sizeof(material), "EV|%s|%lu|%u|%u", nonce,
               (unsigned long)event_counter, match.slot, match.score);
      if (!hmac_sha256(pairing_key, material, event_mac)) goto done;
      bytes_to_hex(event_mac, sizeof(event_mac), mac_hex);
      snprintf(event, sizeof(event), "EV %s %lu %u %u %s", nonce,
               (unsigned long)event_counter, match.slot, match.score, mac_hex);
      touch_pin_hid_log_event("hid_legacy_retry", match.slot);
      config_console_send_event_line(event);
      if (!wait_for_password(nonce, session, hosts, host_count, true,
                             pdMS_TO_TICKS(4500), response, password, &password_length)) goto done;
    }
  }
  if (!password_length) {
    touch_pin_hid_log_event("hid_input_blocked", match.slot);
    goto done;
  }
  touch_pin_hid_log_event("hid_typing", match.slot);
  result = type_ascii_in_session(password, password_length, session);

done:
  end_password_request();
  secure_wipe(pairing_key, sizeof(pairing_key));
  secure_wipe(nonce_bytes, sizeof(nonce_bytes));
  secure_wipe(event_mac, sizeof(event_mac));
  secure_wipe(password, sizeof(password));
  secure_wipe(hosts, sizeof(hosts));
  secure_wipe(response, sizeof(response));
  return result;
}

static bool request_and_type_password(fingerprint_match_t match) {
  return request_and_type_password_in_session(match, active_hid_session_id());
}

typedef enum {
  AUTH_STATE_IDLE = 0,
  AUTH_STATE_CAPTURING,
  AUTH_STATE_WAITING_FOR_LIFT,
} auth_state_t;

typedef struct {
  auth_state_t state;
  TickType_t state_started;
  // A capture is allowed only after the touch line has been observed inactive.
  // GPIO2 is optional on some boards and can idle high when it is not wired.
  // Treating a static high level as a touch makes the device capture without a
  // user and can leave the sensor showing a failure result.
  bool presence_armed;
} auth_runtime_t;

// One verified touch must wake a sleeping Mac, light its display and insert
// the card, like a built-in Touch ID sensor. A Mac waking from sleep may reset
// or remount USB, so follow the current connection instead of abandoning it.
static bool prepare_piv_touch(void) {
  const TickType_t wake_timeout = pdMS_TO_TICKS(20000);
  const TickType_t wake_retry = pdMS_TO_TICKS(2000);
  if (!usb_ccid_touch_enabled()) return true;
  if (!tud_mounted() && !tud_suspended()) return false;
  usb_ccid_defer_reconnect_for_touch();
  TickType_t start = xTaskGetTickCount();
  TickType_t wake_requested_at = 0;
  bool wake_requested = false;
  while (device_config_mode() == DEVICE_MODE_PIV &&
         xTaskGetTickCount() - start < wake_timeout) {
    TickType_t now = xTaskGetTickCount();
    if (tud_suspended()) {
      // macOS can miss a resume signal while it is still entering sleep.
      if (!wake_requested || now - wake_requested_at >= wake_retry) {
        if (!tud_remote_wakeup() && tud_suspended()) return false;
        wake_requested = true;
        wake_requested_at = now;
      }
    } else if (tud_mounted() && tud_hid_ready()) {
      uint32_t session = hid_session_id();
      // Even a visible card on an active bus can have a sleeping login screen.
      if (!send_key(KEYBOARD_MODIFIER_LEFTSHIFT, 0, session)) {
        if (session == hid_session_id()) return false;
        continue;
      }
      touch_pin_hid_log_event("piv_wake_sent", 0);
      int64_t card_due = esp_timer_get_time() + device_config_piv_wake_delay_ms() * 1000LL;
      if (!wait_after_hid_report(card_due, session)) {
        if (session == hid_session_id()) return false;
        continue;
      }
      if (session == hid_session_id() && tud_mounted() && !tud_suspended() &&
          device_config_mode() == DEVICE_MODE_PIV) {
        usb_ccid_touch_begin();
        return true;
      }
      // The host replaced the connection while waking. Retry on the new one.
      continue;
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  return false;
}

static bool wait_for_piv_pin(uint32_t session, bool *auto_type) {
  if (!usb_ccid_touch_enabled()) {
    *auto_type = device_config_options().piv_auto_type;
    return true;
  }
  int64_t pin_due = esp_timer_get_time() + (int64_t)device_config_piv_delay_ms() * 1000;
  while (hid_session_id() == session && device_config_mode() == DEVICE_MODE_PIV &&
         !tud_suspended() && usb_ccid_touch_ready() && !fingerprint_prompted_authorization_active()) {
    *auto_type = device_config_options().piv_auto_type;
    if (!*auto_type) return true;
    if (esp_timer_get_time() < pin_due) {
      vTaskDelay(1);
    } else if (fingerprint_present_hint()) {
      // macOS does not report focus over USB. A held finger lets the user wait for the PIN field.
      fingerprint_wait_for_touch();
    } else {
      return true;
    }
  }
  return false;
}

// The helper reports every 2 s while connected. A recent report means it is
// running and its answer must be awaited after the card reconnects USB.
#define HOST_SCREEN_ACTIVE_US (6LL * 1000000)
#define HOST_SCREEN_WAIT_US (3LL * 1000000)

static bool host_screen_unlocked_now(int64_t touched_at, bool *reporter_active) {
  int64_t reported_at;
  host_screen_t screen = host_screen_report(&reported_at);
  *reporter_active = screen != HOST_SCREEN_NONE &&
                     touched_at - reported_at <= HOST_SCREEN_ACTIVE_US;
  return *reporter_active && screen == HOST_SCREEN_UNLOCKED;
}

// Type only into a password field. Waking the Mac or inserting the card can
// change its state, so require a report made after this touch began.
static bool piv_entry_allowed(int64_t touched_at, bool reporter_active, uint32_t session) {
  int64_t deadline = esp_timer_get_time() + HOST_SCREEN_WAIT_US;
  while (hid_session_id() == session) {
    int64_t reported_at;
    host_screen_t screen = host_screen_report(&reported_at);
    if (screen == HOST_SCREEN_NONE) return true;
    if (reported_at >= touched_at) return screen == HOST_SCREEN_PASSWORD;
    // A helper that was silent before the touch may have exited, such as after
    // logout. A helper that was reporting must confirm the current state.
    if (esp_timer_get_time() >= deadline) return !reporter_active;
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  return false;
}

static void handle_fingerprint_match(fingerprint_match_t match) {
  device_mode_t mode = device_config_mode();
  if (mode == DEVICE_MODE_HID) {
    ESP_LOGI(TAG, "finger matched; requesting HID password");
    bool success = request_and_type_password(match);
    touch_pin_hid_log_event(success ? "hid_typed" : "hid_failed", match.slot);
    if (!success) ESP_LOGW(TAG, "HID helper request failed");
  } else if (mode == DEVICE_MODE_BLE) {
    if (!ble_transport_hid_ready() || !ble_transport_console_ready()) {
      touch_pin_hid_log_event("ble_disconnected", match.slot);
      ESP_LOGW(TAG, "BLE transport not ready for unlock");
      return;
    }
    uint32_t session = ble_transport_session_id();
    bool reporter_active;
    if (!host_screen_unlocked_now(esp_timer_get_time(), &reporter_active)) {
      if (!send_key(KEYBOARD_MODIFIER_LEFTSHIFT, 0, session)) {
        if (ble_transport_session_id() == session && ble_transport_hid_ready()) {
          (void)send_hid_report(0, NULL, session);
        }
        touch_pin_hid_log_event("ble_wake_failed", match.slot);
        ESP_LOGW(TAG, "BLE wake key failed");
        return;
      }
      touch_pin_hid_log_event("ble_wake_sent", match.slot);
      if (ble_transport_session_id() != session ||
          !ble_transport_hid_ready() || !ble_transport_console_ready()) {
        touch_pin_hid_log_event("ble_disconnected", match.slot);
        ESP_LOGW(TAG, "BLE disconnected during wake key");
        return;
      }
    }
    ESP_LOGI(TAG, "finger matched; requesting BLE HID password");
    bool success = request_and_type_password_in_session(match, session);
    touch_pin_hid_log_event(success ? "hid_typed" : "hid_failed", match.slot);
    if (!success) ESP_LOGW(TAG, "BLE HID helper request failed");
  } else {
    // The PIV applet accepts this PIN. Emit it only after a verified background
    // fingerprint match, so the macOS smart-card PIN field can complete login.
    static const uint8_t piv_pin[] = {'1', '1', '1', '1', '1', '1'};
    int64_t touched_at = esp_timer_get_time();
    bool reporter_active;
    if (host_screen_unlocked_now(touched_at, &reporter_active)) {
      // An unlocked Mac has no login PIN field. Wake the display like Touch ID,
      // but never insert the card or type into the focused app.
      if (usb_ccid_touch_enabled()) (void)send_key(KEYBOARD_MODIFIER_LEFTSHIFT, 0, hid_session_id());
      else piv_note_user_presence();
      touch_pin_hid_log_event("piv_touch_unlocked", match.slot);
      return;
    }
    bool discovered = prepare_piv_touch() && usb_ccid_wait_for_piv();
    // Showing the card can reconnect USB. Bind PIN entry to the session after discovery.
    uint32_t session = hid_session_id();
    bool auto_type;
    if (!discovered || !wait_for_piv_pin(session, &auto_type)) {
      usb_ccid_touch_cancel();
      touch_pin_hid_log_event(discovered ? "piv_entry_cancelled" : "piv_discovery_timeout", match.slot);
      return;
    }
    if (auto_type && !piv_entry_allowed(touched_at, reporter_active, session)) {
      // The focused field is not a password field. Hide the card and type nothing.
      usb_ccid_touch_cancel();
      touch_pin_hid_log_event("piv_entry_blocked", match.slot);
      return;
    }
    ESP_LOGI(TAG, "finger matched; authorizing and completing PIV login");
    // Re-enumeration resets transport authorization. Grant presence only
    // after enumeration and discovery have completed.
    piv_note_user_presence();
    if (!auto_type) {
      touch_pin_hid_log_event("piv_presence_granted", match.slot);
      return;
    }
    bool typed = type_ascii_in_session(piv_pin, sizeof(piv_pin), session);
    touch_pin_hid_log_event(typed ? "piv_pin_typed" : "piv_pin_failed", match.slot);
    if (!typed) ESP_LOGW(TAG, "PIV PIN typing failed");
  }
}

static void auth_wait_for_lift(auth_runtime_t *runtime, TickType_t now) {
  runtime->state = AUTH_STATE_WAITING_FOR_LIFT;
  runtime->state_started = now;
}

static void touch_hid_task(void *arg) {
  (void)arg;
  auth_runtime_t runtime = {
    .state = AUTH_STATE_IDLE,
    .state_started = xTaskGetTickCount(),
    .presence_armed = false,
  };
  TickType_t next_recovery = 0;
  touch_pin_hid_log_event("task_started", 0);

  while (true) {
    // Console commands such as PIV setup own the fingerprint session. Do not
    // let background HID/PIV handling capture the same finger or type into
    // macOS while that command is awaiting its explicit authorization.
    if (fingerprint_prompted_authorization_active()) {
      // The foreground command may finish while its authorization finger is
      // still touching the sensor. Disarm that touch until a lift is observed
      // so it cannot become a second background match and type into the CLI.
      runtime.presence_armed = false;
      fingerprint_take_lift();
      if (runtime.state == AUTH_STATE_CAPTURING) usb_ccid_touch_cancel();
      auth_wait_for_lift(&runtime, xTaskGetTickCount());
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    TickType_t now = xTaskGetTickCount();
    if (usb_sensor_probe_pending && now >= usb_sensor_probe_at) {
      // Match the helper's successful post-enumeration STATUS probe. The
      // sensor may finish booting after USB, so retry only until it responds.
      int count = fingerprint_count();
      touch_pin_hid_log_event(
          count >= 0 ? "sensor_probe_ok" : "sensor_probe_failed", count);
      if (count >= 0) {
        usb_sensor_probe_pending = false;
      } else {
        usb_sensor_probe_at = now + pdMS_TO_TICKS(1000);
      }
    }
    bool present = fingerprint_present_hint();
    // Prioritize a fresh touch, but keep retrying failed lighting cleanup while
    // idle or waiting for lift, including after a foreground AUTH finishes.
    if (runtime.state != AUTH_STATE_IDLE || !present || !runtime.presence_armed)
      fingerprint_led_service();

    // Require an observed release before accepting the next asserted level.
    // This turns the touch signal into an edge, rather than continuously
    // trusting its level. It also makes an unwired or floating GPIO harmless.
    if (!present) runtime.presence_armed = true;

    if (runtime.state == AUTH_STATE_WAITING_FOR_LIFT) {
      if (fingerprint_take_lift()) runtime.presence_armed = true;
      // A lift during cooldown still arms the next touch, even if it is already held.
      if (!runtime.presence_armed || (TickType_t)(now - runtime.state_started) <
                                        pdMS_TO_TICKS(device_config_touch_cooldown_ms())) {
        vTaskDelay(pdMS_TO_TICKS(10));
        continue;
      }
      runtime.state = AUTH_STATE_IDLE;
    }

    // Retry only while the same finger is present, for at most 750 ms. A
    // missing touch wire or a completed mismatch cannot start another scan.
    if (runtime.state == AUTH_STATE_CAPTURING &&
        (!present || (TickType_t)(now - runtime.state_started) >= pdMS_TO_TICKS(750))) {
      usb_ccid_touch_cancel();
      touch_pin_hid_log_event("finger_capture_cancelled", 0);
      auth_wait_for_lift(&runtime, now);
      continue;
    }

    // Presence is the sole trigger for a capture. Idle lighting maintenance
    // never captures or matches a fingerprint.
    if (!fingerprint_is_ready()) {
      // Recover in the background after a transient UART error. Throttle this
      // path so a disconnected sensor cannot monopolize the task.
      if (now >= next_recovery) {
        next_recovery = now + pdMS_TO_TICKS(2000);
        touch_pin_hid_log_event(
            fingerprint_recover() ? "sensor_recovered" : "sensor_recover_failed", 0);
      }
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }

    // Fingerprint capture must not depend on macOS having polled the HID
    // endpoint. A fresh USB connection can delay that poll until a serial
    // command runs; wait_hid_ready() handles delivery only after a match.
    if (runtime.state == AUTH_STATE_IDLE) {
      if (!present || !runtime.presence_armed) {
        fingerprint_wait_for_touch();
        continue;
      }
      runtime.presence_armed = false;
      fingerprint_take_lift();
      runtime.state = AUTH_STATE_CAPTURING;
      runtime.state_started = now;
      touch_pin_hid_log_event("touch_detected", 0);
    }

    fingerprint_match_t match;
    if (!fingerprint_try_poll_match(&match)) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    if (match.slot == 0) {
      usb_ccid_touch_cancel();
      touch_pin_hid_log_event("finger_no_match", 0);
      runtime.state = AUTH_STATE_WAITING_FOR_LIFT;
      continue;
    }

    touch_pin_hid_log_event("finger_matched", match.slot);
    // LED feedback runs independently, including its bounded return to idle.
    handle_fingerprint_match(match);
    runtime.state = AUTH_STATE_WAITING_FOR_LIFT;
  }
}

void touch_pin_hid_start(void) {
  hid_signal = xSemaphoreCreateBinary();
  configASSERT(hid_signal != NULL);
  const esp_timer_create_args_t pacing = {.callback = hid_wake, .name = "hid_pace"};
  ESP_ERROR_CHECK(esp_timer_create(&pacing, &hid_pacing_timer));
  password_responses = xQueueCreate(1, 640);
  configASSERT(password_responses != NULL);
  BaseType_t created = xTaskCreate(touch_hid_task, "touch_hid", 6144, NULL, 4, NULL);
  configASSERT(created == pdPASS);
}

void touch_pin_hid_usb_attached(void) {
  // A bus reset can remount without an unmount callback. Abandon the old
  // transfer so its missing completion cannot wedge the next login.
  touch_pin_hid_usb_detached();
  touch_pin_hid_log_event("usb_attached", 0);
  usb_sensor_probe_pending = true;
  usb_sensor_probe_at = xTaskGetTickCount() + pdMS_TO_TICKS(500);
}

void touch_pin_hid_usb_detached(void) {
  bool ble_mode = active_ble_mode();
  taskENTER_CRITICAL(&hid_transfer_lock);
  hid_session++;
  if (!ble_mode) password_request_nonce[0] = '\0';
  hid_transfer = HID_FAILED;
  taskEXIT_CRITICAL(&hid_transfer_lock);
  if (!ble_mode) {
    // Wake a pending helper request immediately. The empty item cannot pass
    // password authentication, and a new request resets the single-item queue.
    static const char cancelled[640] = {0};
    if (password_responses) xQueueOverwrite(password_responses, cancelled);
    hid_wake(NULL);
  }
}

void tud_hid_report_complete_cb(uint8_t instance, uint8_t const *report, uint16_t len) {
  (void)report;
  if (instance == 0) hid_finish_report(len == sizeof(hid_keyboard_report_t));
}

void tud_hid_report_failed_cb(uint8_t instance, hid_report_type_t type,
                             uint8_t const *report, uint16_t len) {
  (void)report;
  (void)len;
  if (instance == 0 && type == HID_REPORT_TYPE_INPUT) hid_finish_report(false);
}

bool touch_pin_hid_submit_response(const char *response) {
  if (!password_responses ||
      (strncmp(response, "PW ", 3) != 0 && strncmp(response, "PW2 ", 4) != 0 &&
       strncmp(response, "PW_SKIP ", 8) != 0) ||
      strlen(response) >= 640) {
    return false;
  }
  const char *nonce = response + (strncmp(response, "PW_SKIP ", 8) == 0 ? 8 : 3);
  if (strncmp(response, "PW2 ", 4) == 0) {
    const char *separator = strchr(response + 4, ' ');
    if (!separator || separator - (response + 4) != DEVICE_CONFIG_HID_KEY_ID_SIZE * 2)
      return false;
    nonce = separator + 1;
  }
  if (strcspn(nonce, " ") != 32 || nonce[32] != ' ') return false;
  taskENTER_CRITICAL(&hid_transfer_lock);
  bool expected = password_request_nonce[0] &&
                  memcmp(nonce, password_request_nonce, 32) == 0;
  taskEXIT_CRITICAL(&hid_transfer_lock);
  if (!expected) return false;
  char queued[640] = {0};
  memcpy(queued, response, strlen(response) + 1);
  touch_pin_hid_log_event("hid_response", 0);
  bool accepted = xQueueSend(password_responses, queued, 0) == pdTRUE;
  secure_wipe(queued, sizeof(queued));
  return accepted;
}

uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
  (void)instance;
  return tiny_touch_hid_report_descriptor;
}

uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id,
                               hid_report_type_t report_type, uint8_t *buffer,
                               uint16_t reqlen) {
  (void)instance;
  (void)report_id;
  (void)report_type;
  (void)buffer;
  (void)reqlen;
  return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id,
                           hid_report_type_t report_type,
                           uint8_t const *buffer, uint16_t bufsize) {
  (void)instance;
  (void)report_id;
  (void)report_type;
  (void)buffer;
  (void)bufsize;
}
