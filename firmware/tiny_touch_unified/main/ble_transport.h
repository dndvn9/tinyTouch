#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef void (*ble_transport_rx_cb_t)(void);
typedef void (*ble_transport_disconnect_cb_t)(void);

bool ble_transport_start(ble_transport_rx_cb_t rx_cb,
                         ble_transport_disconnect_cb_t disconnect_cb);
bool ble_transport_is_active(void);
bool ble_transport_is_connected(void);
bool ble_transport_is_encrypted(void);
bool ble_transport_has_bonds(void);
uint32_t ble_transport_session_id(void);
bool ble_transport_clear_bonds(void);
bool ble_transport_console_ready(void);
size_t ble_transport_console_available(void);
size_t ble_transport_console_read(char *out, size_t max_len);
bool ble_transport_console_write(const char *data, size_t len, int64_t deadline_us);
bool ble_transport_hid_ready(void);
bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]);
void ble_transport_disconnect_and_stop(void);
