#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "led_stubs.h"
#include "device_config.c"

static int mutexes[32], mutex_count;
static stored_config_t disk_config, pending_config;
static bool have_config, write_config;
static device_options_t disk_options, pending_options;
static bool have_options, write_options;
static uint8_t disk_led, pending_led;
static bool have_led, write_led;
static uint8_t disk_piv_touch, pending_piv_touch;
static bool have_piv_touch, write_piv_touch;
static uint8_t disk_ble_mode, pending_ble_mode;
static bool have_ble_mode, write_ble_mode;
static uint16_t disk_wake_delay, pending_wake_delay;
static bool have_wake_delay, write_wake_delay;
static uint16_t disk_piv_delay, pending_piv_delay;
static bool have_piv_delay, write_piv_delay;
static bool fail_save;

SemaphoreHandle_t xSemaphoreCreateMutex(void) {
  assert(mutex_count < (int)(sizeof(mutexes) / sizeof(mutexes[0])));
  return &mutexes[mutex_count++];
}

int xSemaphoreTake(SemaphoreHandle_t mutex, TickType_t ticks) {
  (void)ticks;
  if (*mutex) return 0;
  *mutex = 1;
  return pdTRUE;
}

int xSemaphoreGive(SemaphoreHandle_t mutex) {
  assert(*mutex);
  *mutex = 0;
  return pdTRUE;
}

int nvs_open(const char *name, int mode, nvs_handle_t *handle) {
  assert(strcmp(name, "tt6") == 0);
  (void)mode;
  *handle = 1;
  return ESP_OK;
}

int nvs_get_blob(nvs_handle_t handle, const char *key, void *data, size_t *length) {
  (void)handle;
  if (strcmp(key, "custom") == 0) {
    if (!have_options) return ESP_ERR_NVS_NOT_FOUND;
    assert(*length == sizeof(disk_options));
    memcpy(data, &disk_options, *length);
    return ESP_OK;
  }
  assert(strcmp(key, "config") == 0);
  if (!have_config) return ESP_ERR_NVS_NOT_FOUND;
  assert(*length == sizeof(disk_config));
  memcpy(data, &disk_config, *length);
  return ESP_OK;
}

int nvs_set_blob(nvs_handle_t handle, const char *key, const void *data, size_t length) {
  (void)handle;
  if (fail_save) return -1;
  if (strcmp(key, "custom") == 0) {
    assert(length == sizeof(pending_options));
    memcpy(&pending_options, data, length);
    write_options = true;
    return ESP_OK;
  }
  assert(strcmp(key, "config") == 0);
  assert(length == sizeof(pending_config));
  memcpy(&pending_config, data, length);
  write_config = true;
  return ESP_OK;
}

int nvs_get_u8(nvs_handle_t handle, const char *key, uint8_t *value) {
  (void)handle;
  if (strcmp(key, "ble_mode") == 0) {
    if (!have_ble_mode) return ESP_ERR_NVS_NOT_FOUND;
    *value = disk_ble_mode;
    return ESP_OK;
  }
  if (strcmp(key, "piv_touch") == 0) {
    if (!have_piv_touch) return ESP_ERR_NVS_NOT_FOUND;
    *value = disk_piv_touch;
    return ESP_OK;
  }
  assert(strcmp(key, "led_enabled") == 0);
  if (!have_led) return ESP_ERR_NVS_NOT_FOUND;
  *value = disk_led;
  return ESP_OK;
}

int nvs_set_u8(nvs_handle_t handle, const char *key, uint8_t value) {
  (void)handle;
  if (fail_save) return -1;
  if (strcmp(key, "ble_mode") == 0) {
    pending_ble_mode = value;
    write_ble_mode = true;
    return ESP_OK;
  }
  if (strcmp(key, "piv_touch") == 0) {
    pending_piv_touch = value;
    write_piv_touch = true;
    return ESP_OK;
  }
  assert(strcmp(key, "led_enabled") == 0);
  pending_led = value;
  write_led = true;
  return ESP_OK;
}

int nvs_get_u16(nvs_handle_t handle, const char *key, uint16_t *value) {
  (void)handle;
  if (strcmp(key, "piv_wake_ms") == 0) {
    if (!have_wake_delay) return ESP_ERR_NVS_NOT_FOUND;
    *value = disk_wake_delay;
    return ESP_OK;
  }
  assert(strcmp(key, "piv_delay_ms") == 0);
  if (!have_piv_delay) return ESP_ERR_NVS_NOT_FOUND;
  *value = disk_piv_delay;
  return ESP_OK;
}

int nvs_set_u16(nvs_handle_t handle, const char *key, uint16_t value) {
  (void)handle;
  if (fail_save) return -1;
  if (strcmp(key, "piv_wake_ms") == 0) {
    pending_wake_delay = value;
    write_wake_delay = true;
    return ESP_OK;
  }
  assert(strcmp(key, "piv_delay_ms") == 0);
  pending_piv_delay = value;
  write_piv_delay = true;
  return ESP_OK;
}

int nvs_commit(nvs_handle_t handle) {
  (void)handle;
  if (fail_save) return -1;
  if (write_config) {
    disk_config = pending_config;
    have_config = true;
    write_config = false;
  }
  if (write_options) {
    disk_options = pending_options;
    have_options = true;
    write_options = false;
  }
  if (write_led) {
    disk_led = pending_led;
    have_led = true;
    write_led = false;
  }
  if (write_piv_touch) {
    disk_piv_touch = pending_piv_touch;
    have_piv_touch = true;
    write_piv_touch = false;
  }
  if (write_ble_mode) {
    disk_ble_mode = pending_ble_mode;
    have_ble_mode = true;
    write_ble_mode = false;
  }
  if (write_wake_delay) {
    disk_wake_delay = pending_wake_delay;
    have_wake_delay = true;
    write_wake_delay = false;
  }
  if (write_piv_delay) {
    disk_piv_delay = pending_piv_delay;
    have_piv_delay = true;
    write_piv_delay = false;
  }
  return ESP_OK;
}

void nvs_close(nvs_handle_t handle) {
  (void)handle;
  write_config = false;
  write_options = false;
  write_led = false;
  write_piv_touch = false;
  write_ble_mode = false;
  write_wake_delay = false;
  write_piv_delay = false;
}

int mbedtls_sha256(const unsigned char *data, size_t length, unsigned char output[32], int is224) {
  (void)is224;
  assert(length == 32);
  memcpy(output, data, 32);
  return ESP_OK;
}

int main(void) {
  defaults(&disk_config);
  have_config = true;
  have_ble_mode = false;
  disk_ble_mode = 0;

  device_config_init();
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(strcmp(device_config_mode_name(), "piv") == 0);

  // Switch to BLE mode: schema-6 blob keeps DEVICE_MODE_HID, separate key stores ble_mode=1.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(strcmp(device_config_mode_name(), "ble") == 0);
  assert(disk_config.mode == DEVICE_MODE_HID);
  assert(have_ble_mode && disk_ble_mode == 1);

  // Invalid mode values are rejected without mutating live or persisted state.
  assert(!device_config_set_mode((device_mode_t)99));
  assert(device_config_mode() == DEVICE_MODE_BLE);

  // Reboot reloads DEVICE_MODE_BLE while keeping schema-6 config valid.
  device_config_init();
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(strcmp(device_config_mode_name(), "ble") == 0);

  // Add one HID host, then remove it in BLE mode -> falls back to PIV and clears ble_mode.
  uint8_t key[32];
  memset(key, 0x42, sizeof(key));
  uint8_t id[DEVICE_CONFIG_HID_KEY_ID_SIZE];
  derive_key_id(key, id);
  assert(device_config_add_hid_host(id, key));
  assert(device_config_mode() == DEVICE_MODE_BLE);
  assert(device_config_remove_hid_host(id));
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(disk_ble_mode == 0);

  // Switch back to BLE, then to HID -> ble_mode cleared.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_set_mode(DEVICE_MODE_HID));
  assert(device_config_mode() == DEVICE_MODE_HID);
  assert(disk_ble_mode == 0);

  // Corrupt/unsupported ble_mode NVS value falls back to schema-6 mode.
  disk_ble_mode = 99;
  device_config_init();
  assert(device_config_mode() == DEVICE_MODE_HID);

  // Factory reset clears ble_mode.
  assert(device_config_set_mode(DEVICE_MODE_BLE));
  assert(device_config_factory_reset());
  assert(device_config_mode() == DEVICE_MODE_PIV);
  assert(disk_ble_mode == 0);

  return 0;
}
