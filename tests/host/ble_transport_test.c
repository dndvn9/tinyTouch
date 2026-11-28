#define TINYTOUCH_BLE_HOST_TEST 1

#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "led_stubs.h"

static int64_t mock_now_us;
static int mock_mutexes[32];
static int mock_mutex_count;
static int mock_delay_calls;
static int mock_pairing_resets;

int64_t esp_timer_get_time(void) { return mock_now_us; }

SemaphoreHandle_t xSemaphoreCreateMutex(void) {
  assert(mock_mutex_count < (int)(sizeof(mock_mutexes) / sizeof(mock_mutexes[0])));
  return &mock_mutexes[mock_mutex_count++];
}

int xSemaphoreTake(SemaphoreHandle_t mutex, TickType_t ticks) {
  (void)ticks;
  assert(*mutex == 0);
  *mutex = 1;
  return pdTRUE;
}

int xSemaphoreGive(SemaphoreHandle_t mutex) {
  assert(*mutex == 1);
  *mutex = 0;
  return pdTRUE;
}

TickType_t xTaskGetTickCount(void) { return (TickType_t)(mock_now_us / 1000); }

void vTaskDelay(TickType_t ticks) {
  mock_delay_calls++;
  mock_now_us += (int64_t)ticks * 1000LL;
}

const char *tiny_touch_serial_string(void) { return "TT-AABBCCDDEEFF"; }

void host_pairing_usb_reset(void) { mock_pairing_resets++; }

#include "ble_transport.c"

typedef struct {
  uint16_t conn_handle;
  uint16_t attr_handle;
  size_t len;
  uint8_t data[256];
} emitted_packet_t;

static emitted_packet_t emitted[64];
static size_t emitted_count;
static int inject_enomem_count;
static int inject_other_error;
static int rx_cb_count;
static int disconnect_cb_count;

static void reset_test_harness(void) {
  mock_now_us = 1000000;
  mock_delay_calls = 0;
  mock_pairing_resets = 0;
  emitted_count = 0;
  inject_enomem_count = 0;
  inject_other_error = 0;
  rx_cb_count = 0;
  disconnect_cb_count = 0;
  memset(emitted, 0, sizeof(emitted));
  ble_test_reset();
}

static int test_notify_hook(uint16_t conn_handle, uint16_t attr_handle,
                            const uint8_t *data, size_t len) {
  if (inject_other_error != 0) {
    return inject_other_error;
  }
  if (inject_enomem_count > 0) {
    inject_enomem_count--;
    return -1; // Maps to BLE_HS_ENOMEM in host test hook
  }
  assert(emitted_count < sizeof(emitted) / sizeof(emitted[0]));
  assert(len <= sizeof(emitted[0].data));
  emitted_packet_t *pkt = &emitted[emitted_count++];
  pkt->conn_handle = conn_handle;
  pkt->attr_handle = attr_handle;
  pkt->len = len;
  if (len > 0) {
    memcpy(pkt->data, data, len);
  }
  return 0;
}

static void on_rx(void) { rx_cb_count++; }

static void on_disconnect(void) { disconnect_cb_count++; }

static void test_inactive_and_unencrypted_gating(void) {
  reset_test_harness();
  ble_test_notify_hook = test_notify_hook;

  // Before start, all readiness checks and writes must fail cleanly.
  assert(!ble_transport_is_active());
  assert(!ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_has_bonds());
  assert(!ble_transport_clear_bonds());
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
  assert(!ble_transport_console_write("PING\r\n", 6, mock_now_us + 100000));
  uint8_t key_a[6] = {0x04, 0, 0, 0, 0, 0};
  assert(!ble_transport_hid_send_report(0, key_a));
  assert(emitted_count == 0);

  assert(ble_transport_start(on_rx, on_disconnect));
  assert(ble_transport_is_active());
  assert(!ble_transport_is_connected());

  // Connect without encryption: subscribing early before ENC_CHANGE must STILL
  // keep readiness false and refuse sends while unencrypted (Review Focus #3).
  uint32_t s0 = ble_transport_session_id();
  ble_transport_on_connect(7);
  assert(ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(ble_transport_session_id() == s0 + 1);

  ble_transport_on_subscribe(BLE_TEST_HANDLE_TX, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_HID, true);
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
  assert(!ble_transport_console_write("OK PONG 6\r\n", 11, mock_now_us + 50000));
  assert(!ble_transport_hid_send_report(0x02, key_a));
  assert(emitted_count == 0);

  // Failed encryption change must keep encrypted=false and readiness false.
  ble_transport_on_enc_change(5, true);
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());

  // Once ENC_CHANGE succeeds, prior CCCD subscriptions become ready
  // immediately without requiring a second CCCD write.
  ble_transport_on_enc_change(0, true);
  assert(ble_transport_is_encrypted());
  assert(ble_transport_console_ready());
  assert(ble_transport_hid_ready());

  // Even with forced notify flags, dropping encryption MUST gate readiness
  // and refuse emissions immediately.
  ble_transport_on_enc_change(0, false);
  ble_test_set_notify_flags(true, true, false);
  assert(ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
  assert(!ble_transport_console_write("OK PONG 6\r\n", 11, mock_now_us + 50000));
  assert(!ble_transport_hid_send_report(0x02, key_a));
  assert(emitted_count == 0);
}

static void test_encrypted_without_cccd_and_with_cccd_chunking(void) {
  reset_test_harness();
  ble_test_notify_hook = test_notify_hook;
  assert(ble_transport_start(on_rx, on_disconnect));

  ble_transport_on_connect(12);
  ble_transport_on_enc_change(0, true);
  assert(ble_transport_is_encrypted());

  // Encrypted link without CCCD subscription MUST return false.
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
  assert(!ble_transport_console_write("HELLO\r\n", 7, mock_now_us + 50000));
  uint8_t key_b[6] = {0x05, 0, 0, 0, 0, 0};
  assert(!ble_transport_hid_send_report(0, key_b));
  assert(emitted_count == 0);

  // Subscribe Console TX and HID Input while encrypted.
  ble_transport_on_subscribe(BLE_TEST_HANDLE_TX, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_HID, true);
  assert(ble_transport_console_ready());
  assert(ble_transport_hid_ready());

  // With default mtu=23 (payload 20 bytes), 55 bytes splits into 20 + 20 + 15.
  ble_transport_on_mtu(23);
  const char *msg55 = "0123456789abcdefghijABCDEFGHIJKLMNOPQRST0123456789abc\r\n";
  assert(strlen(msg55) == 55);
  assert(ble_transport_console_write(msg55, 55, mock_now_us + 100000));
  assert(emitted_count == 3);
  assert(emitted[0].conn_handle == 12 && emitted[0].attr_handle == BLE_TEST_HANDLE_TX);
  assert(emitted[0].len == 20);
  assert(emitted[1].len == 20);
  assert(emitted[2].len == 15);

  char reassembled[64] = {0};
  memcpy(reassembled, emitted[0].data, 20);
  memcpy(reassembled + 20, emitted[1].data, 20);
  memcpy(reassembled + 40, emitted[2].data, 15);
  assert(memcmp(reassembled, msg55, 55) == 0);

  // Large MTU (517) caps chunk size at 244 bytes.
  emitted_count = 0;
  ble_transport_on_mtu(517);
  uint8_t big[500];
  for (size_t i = 0; i < sizeof(big); i++) {
    big[i] = (uint8_t)('A' + (i % 26));
  }
  assert(ble_transport_console_write((const char *)big, sizeof(big), mock_now_us + 100000));
  assert(emitted_count == 3);
  assert(emitted[0].len == 244);
  assert(emitted[1].len == 244);
  assert(emitted[2].len == 12);

  uint8_t big_out[500];
  memcpy(big_out, emitted[0].data, 244);
  memcpy(big_out + 244, emitted[1].data, 244);
  memcpy(big_out + 488, emitted[2].data, 12);
  assert(memcmp(big_out, big, sizeof(big)) == 0);
}

static void test_enomem_retry_and_deadline_expiry(void) {
  reset_test_harness();
  ble_test_notify_hook = test_notify_hook;
  assert(ble_transport_start(on_rx, on_disconnect));
  ble_transport_on_connect(3);
  ble_transport_on_enc_change(0, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_TX, true);
  ble_transport_on_mtu(23);

  // Transient ENOMEM retries cleanly and completes the line.
  inject_enomem_count = 2;
  assert(ble_transport_console_write("1234567890123456789012345", 25, mock_now_us + 100000));
  assert(mock_delay_calls == 2);
  assert(emitted_count == 2);
  assert(emitted[0].len == 20 && memcmp(emitted[0].data, "12345678901234567890", 20) == 0);
  assert(emitted[1].len == 5 && memcmp(emitted[1].data, "12345", 5) == 0);

  // Sustained ENOMEM beyond deadline fails without looping forever.
  emitted_count = 0;
  inject_enomem_count = 100;
  assert(!ble_transport_console_write("FAIL", 4, mock_now_us + 12000));
  assert(emitted_count == 0);
}

static void test_hid_reports_and_protocol_mode(void) {
  reset_test_harness();
  ble_test_notify_hook = test_notify_hook;
  assert(ble_transport_start(on_rx, on_disconnect));
  ble_transport_on_connect(4);
  ble_transport_on_enc_change(0, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_HID, true);

  uint8_t keys[6] = {0x04, 0x05, 0, 0, 0, 0};
  assert(ble_transport_hid_send_report(0x02, keys));
  assert(emitted_count == 1);
  assert(emitted[0].attr_handle == BLE_TEST_HANDLE_HID);
  assert(emitted[0].len == 8);
  uint8_t expected_report[8] = {0x02, 0x00, 0x04, 0x05, 0, 0, 0, 0};
  assert(memcmp(emitted[0].data, expected_report, 8) == 0);

  // Switch to Boot Protocol mode (0): requires Boot Keyboard Input Report subscription.
  ble_transport_on_protocol_mode_write(0);
  assert(!ble_transport_hid_ready());
  ble_transport_on_subscribe(BLE_TEST_HANDLE_BOOT_HID, true);
  assert(ble_transport_hid_ready());

  emitted_count = 0;
  assert(ble_transport_hid_send_report(0x00, NULL));
  assert(emitted_count == 1);
  assert(emitted[0].attr_handle == BLE_TEST_HANDLE_BOOT_HID);
  assert(emitted[0].len == 8);
  uint8_t zero_report[8] = {0};
  assert(memcmp(emitted[0].data, zero_report, 8) == 0);
}

static void test_rx_ring_buffer_fifo_and_wrap(void) {
  reset_test_harness();
  assert(ble_transport_start(on_rx, on_disconnect));

  ble_transport_on_rx((const uint8_t *)"PI", 2);
  ble_transport_on_rx((const uint8_t *)"NG\nSTA", 6);
  ble_transport_on_rx((const uint8_t *)"TUS\r\n", 5);
  assert(rx_cb_count == 3);
  assert(ble_transport_console_available() == 13);

  char first[5] = {0};
  assert(ble_transport_console_read(first, sizeof(first)) == 5);
  assert(memcmp(first, "PING\n", 5) == 0);
  assert(ble_transport_console_available() == 8);

  char rest[32] = {0};
  assert(ble_transport_console_read(rest, sizeof(rest)) == 8);
  assert(memcmp(rest, "STATUS\r\n", 8) == 0);
  assert(ble_transport_console_available() == 0);

  // Force ring buffer wrap-around across 8192 boundary.
  uint8_t block[6000];
  for (size_t i = 0; i < sizeof(block); i++) {
    block[i] = (uint8_t)(i & 0xFF);
  }
  ble_transport_on_rx(block, sizeof(block));
  assert(ble_transport_console_available() == 6000);
  uint8_t drain[4000];
  assert(ble_transport_console_read((char *)drain, sizeof(drain)) == 4000);
  assert(memcmp(drain, block, 4000) == 0);

  ble_transport_on_rx(block, sizeof(block));
  assert(ble_transport_console_available() == 8000);
  uint8_t tail[2000];
  assert(ble_transport_console_read((char *)tail, sizeof(tail)) == 2000);
  assert(memcmp(tail, block + 4000, 2000) == 0);
  uint8_t wrapped[6000];
  assert(ble_transport_console_read((char *)wrapped, sizeof(wrapped)) == 6000);
  assert(memcmp(wrapped, block, 6000) == 0);
  assert(ble_transport_console_available() == 0);
}

static void test_disconnect_bonds_and_stop(void) {
  reset_test_harness();
  assert(ble_transport_start(on_rx, on_disconnect));
  ble_transport_on_connect(9);
  ble_transport_on_enc_change(0, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_TX, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_HID, true);
  uint32_t session_connected = ble_transport_session_id();

  ble_test_bond_count = 2;
  assert(ble_transport_has_bonds());

  // Partial RX bytes from the disconnected session must be purged on disconnect.
  ble_transport_on_rx((const uint8_t *)"STALE", 5);
  assert(ble_transport_console_available() == 5);

  ble_transport_on_disconnect();
  assert(ble_transport_session_id() == session_connected + 1);
  assert(!ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
  assert(ble_transport_console_available() == 0);
  assert(disconnect_cb_count == 1);

  assert(ble_transport_clear_bonds());
  assert(!ble_transport_has_bonds());

  ble_transport_on_connect(10);
  ble_transport_on_enc_change(0, true);
  ble_transport_on_subscribe(BLE_TEST_HANDLE_TX, true);
  ble_transport_disconnect_and_stop();
  assert(!ble_transport_is_active());
  assert(!ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_console_ready());
  assert(!ble_transport_hid_ready());
}

static void test_preconnect_enc_and_subscribe_preserved(void) {
  reset_test_harness();
  ble_test_notify_hook = test_notify_hook;
  assert(ble_transport_start(on_rx, on_disconnect));

  // ESP-IDF NimBLE can emit ENC_CHANGE, bonding-restored SUBSCRIBE, and MTU
  // before BLE_GAP_EVENT_CONNECT arrives on peripheral links.
  uint32_t s0 = ble_transport_session_id();
  ble_transport_on_enc_change_for_conn(1, 0, true);
  ble_transport_on_subscribe_for_conn(1, BLE_TEST_HANDLE_HID, true);
  ble_transport_on_mtu_for_conn(1, 247);
  assert(ble_transport_is_connected());
  assert(ble_transport_is_encrypted());
  assert(ble_transport_hid_ready());
  assert(!ble_transport_console_ready());
  assert(ble_transport_session_id() == s0 + 1);

  // Subsequent BLE_GAP_EVENT_CONNECT for the same handle must preserve
  // encryption, restored CCCD subscriptions, MTU, and session ID.
  ble_transport_on_connect(1);
  assert(ble_transport_is_connected());
  assert(ble_transport_is_encrypted());
  assert(ble_transport_hid_ready());
  assert(ble_transport_session_id() == s0 + 1);

  // A stray non-zero SMP status while the link remains encrypted must not
  // tear down encrypted readiness.
  ble_transport_on_enc_change_for_conn(1, 13, true);
  assert(ble_transport_is_encrypted());
  assert(ble_transport_hid_ready());

  // Events for a mismatched handle must be ignored while handle 1 is active.
  ble_transport_on_enc_change_for_conn(2, 0, false);
  ble_transport_on_subscribe_for_conn(2, BLE_TEST_HANDLE_HID, false);
  assert(ble_transport_is_encrypted());
  assert(ble_transport_hid_ready());

  // Console subscribe after connect works and uses preserved MTU (247 -> 244).
  ble_transport_on_subscribe_for_conn(1, BLE_TEST_HANDLE_TX, true);
  assert(ble_transport_console_ready());
  uint8_t msg[300];
  memset(msg, 'Z', sizeof(msg));
  assert(ble_transport_console_write((const char *)msg, sizeof(msg), mock_now_us + 100000));
  assert(emitted_count == 2);
  assert(emitted[0].len == 244 && emitted[1].len == 56);

  // Connecting with a new handle after disconnect resets state cleanly.
  ble_transport_on_disconnect();
  assert(!ble_transport_is_connected());
  assert(!ble_transport_is_encrypted());
  assert(!ble_transport_hid_ready());
  assert(!ble_transport_console_ready());
}

int main(void) {
  test_inactive_and_unencrypted_gating();
  test_encrypted_without_cccd_and_with_cccd_chunking();
  test_enomem_retry_and_deadline_expiry();
  test_hid_reports_and_protocol_mode();
  test_rx_ring_buffer_fifo_and_wrap();
  test_disconnect_bonds_and_stop();
  test_preconnect_enc_and_subscribe_preserved();
  return 0;
}
