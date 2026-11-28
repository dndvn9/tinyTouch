#include "ble_transport.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host_pairing.h"
#include "usb_descriptors.h"

#ifndef TINYTOUCH_FIRMWARE_VERSION
#define TINYTOUCH_FIRMWARE_VERSION "development"
#endif

#ifndef TINYTOUCH_BLE_HOST_TEST
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "store/config/ble_store_config.h"

void ble_store_config_init(void);
#define BLE_CONN_HANDLE_NONE BLE_HS_CONN_HANDLE_NONE
#else
#define BLE_CONN_HANDLE_NONE 0xFFFFu
#define BLE_HS_ENOMEM (-1)
#define BLE_TEST_HANDLE_TX 0x0101u
#define BLE_TEST_HANDLE_HID 0x0102u
#define BLE_TEST_HANDLE_BOOT_HID 0x0103u
#endif

static const char *TAG = "ble_transport";

#define BLE_RX_BUF_SIZE 8192u
#define BLE_ATT_OVERHEAD 3u
#define BLE_MIN_ATT_MTU 23u
#define BLE_PREFERRED_ATT_MTU 247u
#define BLE_MAX_CONSOLE_CHUNK 244u
#define BLE_HID_REPORT_LEN 8u
#define BLE_HID_RETRY_MS 50LL
#define BLE_SYNC_TIMEOUT_MS 5000u
#define BLE_CLEAR_BONDS_DISCONNECT_DELAY_US (200LL * 1000LL)
#define BLE_DISCONNECT_WAIT_MS 200u

typedef struct {
  bool active;
  bool stopping;
  bool connected;
  bool encrypted;
  bool tx_notify_enabled;
  bool hid_notify_enabled;
  bool boot_hid_notify_enabled;
  uint8_t protocol_mode;
  uint8_t control_point;
  uint8_t hid_led_output;
  uint16_t conn_handle;
  uint16_t conn_mtu;
  uint32_t session_id;
  ble_transport_rx_cb_t rx_cb;
  ble_transport_disconnect_cb_t disconnect_cb;
  uint8_t last_hid_input[BLE_HID_REPORT_LEN];
} ble_transport_state_t;

static ble_transport_state_t ble_state = {
  .protocol_mode = 1,
  .control_point = 1,
  .conn_handle = BLE_CONN_HANDLE_NONE,
  .conn_mtu = BLE_MIN_ATT_MTU,
};

static uint8_t rx_ring[BLE_RX_BUF_SIZE];
static size_t rx_head;
static size_t rx_tail;
static size_t rx_count;

static SemaphoreHandle_t state_lock;
static SemaphoreHandle_t rx_lock;

#ifndef TINYTOUCH_BLE_HOST_TEST
static uint16_t battery_level_handle;
static uint16_t hid_input_handle;
static uint16_t hid_output_handle;
static uint16_t boot_hid_input_handle;
static uint16_t boot_hid_output_handle;
static uint16_t console_rx_handle;
static uint16_t console_tx_handle;
static uint8_t own_addr_type;
static SemaphoreHandle_t sync_sem;
static volatile bool sync_succeeded;
static esp_timer_handle_t clear_bonds_timer;
#else
typedef int (*ble_test_notify_fn_t)(uint16_t conn_handle, uint16_t attr_handle,
                                    const uint8_t *data, size_t len);
static ble_test_notify_fn_t ble_test_notify_hook;
static int ble_test_bond_count;
static bool ble_test_clear_bonds_fail;
#endif

static void lock_state(void) {
  if (state_lock) {
    (void)xSemaphoreTake(state_lock, portMAX_DELAY);
  }
}

static void unlock_state(void) {
  if (state_lock) {
    (void)xSemaphoreGive(state_lock);
  }
}

static void lock_rx(void) {
  if (rx_lock) {
    (void)xSemaphoreTake(rx_lock, portMAX_DELAY);
  }
}

static void unlock_rx(void) {
  if (rx_lock) {
    (void)xSemaphoreGive(rx_lock);
  }
}

static uint16_t ble_tx_attr_handle(void) {
#ifdef TINYTOUCH_BLE_HOST_TEST
  return BLE_TEST_HANDLE_TX;
#else
  return console_tx_handle;
#endif
}

static uint16_t ble_hid_attr_handle(void) {
#ifdef TINYTOUCH_BLE_HOST_TEST
  return BLE_TEST_HANDLE_HID;
#else
  return hid_input_handle;
#endif
}

static uint16_t ble_boot_hid_attr_handle(void) {
#ifdef TINYTOUCH_BLE_HOST_TEST
  return BLE_TEST_HANDLE_BOOT_HID;
#else
  return boot_hid_input_handle;
#endif
}

static bool ble_console_ready_locked(void) {
  return ble_state.active && !ble_state.stopping && ble_state.connected &&
         ble_state.encrypted && ble_state.tx_notify_enabled &&
         ble_state.conn_handle != BLE_CONN_HANDLE_NONE;
}

static uint16_t ble_active_hid_handle_locked(void) {
  if (!ble_state.active || ble_state.stopping || !ble_state.connected ||
      !ble_state.encrypted || ble_state.conn_handle == BLE_CONN_HANDLE_NONE) {
    return 0;
  }
  if (ble_state.protocol_mode == 0) {
    return ble_state.boot_hid_notify_enabled ? ble_boot_hid_attr_handle() : 0;
  }
  if (ble_state.hid_notify_enabled) {
    return ble_hid_attr_handle();
  }
  if (ble_state.boot_hid_notify_enabled) {
    return ble_boot_hid_attr_handle();
  }
  return 0;
}

static bool ble_hid_ready_locked(void) {
  return ble_active_hid_handle_locked() != 0;
}

static void ble_delay_ms(uint32_t ms) {
  TickType_t ticks = pdMS_TO_TICKS(ms);
  vTaskDelay(ticks > 0 ? ticks : 1);
}

static void ble_clear_rx_buffer(void) {
  lock_rx();
  rx_head = 0;
  rx_tail = 0;
  rx_count = 0;
  memset(rx_ring, 0, sizeof(rx_ring));
  unlock_rx();
}

static bool ble_attach_conn_locked(uint16_t conn_handle) {
  if (conn_handle == BLE_CONN_HANDLE_NONE || ble_state.stopping) {
    return false;
  }
  if (ble_state.connected && ble_state.conn_handle == conn_handle) {
    return true;
  }
  ble_state.connected = true;
  ble_state.encrypted = false;
  ble_state.tx_notify_enabled = false;
  ble_state.hid_notify_enabled = false;
  ble_state.boot_hid_notify_enabled = false;
  ble_state.protocol_mode = 1;
  ble_state.control_point = 1;
  ble_state.conn_handle = conn_handle;
  ble_state.conn_mtu = BLE_MIN_ATT_MTU;
  ble_state.session_id++;
  memset(ble_state.last_hid_input, 0, sizeof(ble_state.last_hid_input));
  return true;
}

static bool ble_match_or_attach_conn_locked(uint16_t conn_handle) {
  if (conn_handle == BLE_CONN_HANDLE_NONE || ble_state.stopping) {
    return false;
  }
  if (!ble_state.connected) {
    // ESP-IDF NimBLE defers BLE_GAP_EVENT_CONNECT on peripheral links until
    // remote version/feature queries finish, so bonded LTK encryption and
    // restored CCCD subscriptions can arrive before BLE_GAP_EVENT_CONNECT.
    return ble_attach_conn_locked(conn_handle);
  }
  return ble_state.conn_handle == conn_handle;
}

static void ble_transport_on_connect(uint16_t conn_handle) {
  lock_state();
  (void)ble_attach_conn_locked(conn_handle);
  unlock_state();
}

static void ble_transport_on_enc_change_for_conn(uint16_t conn_handle,
                                                 int status, bool encrypted) {
  lock_state();
  if (ble_match_or_attach_conn_locked(conn_handle)) {
    if (status == 0) {
      ble_state.encrypted = encrypted;
    } else if (!encrypted) {
      ble_state.encrypted = false;
    }
  }
  unlock_state();
}

static void ble_transport_on_subscribe_for_conn(uint16_t conn_handle,
                                                uint16_t attr_handle,
                                                bool cur_notify) {
  lock_state();
  if (ble_match_or_attach_conn_locked(conn_handle)) {
    if (attr_handle == ble_tx_attr_handle()) {
      ble_state.tx_notify_enabled = cur_notify;
    } else if (attr_handle == ble_hid_attr_handle()) {
      ble_state.hid_notify_enabled = cur_notify;
    } else if (attr_handle == ble_boot_hid_attr_handle()) {
      ble_state.boot_hid_notify_enabled = cur_notify;
    }
  }
  unlock_state();
}

static void ble_transport_on_mtu_for_conn(uint16_t conn_handle, uint16_t mtu) {
  lock_state();
  if (ble_match_or_attach_conn_locked(conn_handle)) {
    ble_state.conn_mtu = mtu >= BLE_MIN_ATT_MTU ? mtu : BLE_MIN_ATT_MTU;
  }
  unlock_state();
}

#ifdef TINYTOUCH_BLE_HOST_TEST
static void ble_transport_on_enc_change(int status, bool encrypted) {
  lock_state();
  uint16_t ch = ble_state.conn_handle;
  unlock_state();
  ble_transport_on_enc_change_for_conn(ch, status, encrypted);
}

static void ble_transport_on_subscribe(uint16_t attr_handle, bool cur_notify) {
  lock_state();
  uint16_t ch = ble_state.conn_handle;
  unlock_state();
  ble_transport_on_subscribe_for_conn(ch, attr_handle, cur_notify);
}

static void ble_transport_on_mtu(uint16_t mtu) {
  lock_state();
  uint16_t ch = ble_state.conn_handle;
  unlock_state();
  ble_transport_on_mtu_for_conn(ch, mtu);
}
#endif

static void ble_transport_on_protocol_mode_write(uint8_t mode) {
  lock_state();
  ble_state.protocol_mode = mode ? 1 : 0;
  unlock_state();
}

static void ble_transport_on_disconnect(void) {
  ble_transport_disconnect_cb_t cb = NULL;
  lock_state();
  ble_state.connected = false;
  ble_state.encrypted = false;
  ble_state.tx_notify_enabled = false;
  ble_state.hid_notify_enabled = false;
  ble_state.boot_hid_notify_enabled = false;
  ble_state.conn_handle = BLE_CONN_HANDLE_NONE;
  ble_state.conn_mtu = BLE_MIN_ATT_MTU;
  ble_state.session_id++;
  memset(ble_state.last_hid_input, 0, sizeof(ble_state.last_hid_input));
  cb = ble_state.disconnect_cb;
  unlock_state();

  ble_clear_rx_buffer();
  host_pairing_usb_reset();
  if (cb) {
    cb();
  }
}

static void ble_transport_on_rx(const uint8_t *data, size_t len) {
  if (!data || len == 0) {
    return;
  }
  size_t copied = 0;
  lock_rx();
  size_t space = BLE_RX_BUF_SIZE - rx_count;
  copied = len < space ? len : space;
  if (copied > 0) {
    size_t first = BLE_RX_BUF_SIZE - rx_head;
    if (first > copied) {
      first = copied;
    }
    memcpy(rx_ring + rx_head, data, first);
    if (copied > first) {
      memcpy(rx_ring, data + first, copied - first);
    }
    rx_head = (rx_head + copied) % BLE_RX_BUF_SIZE;
    rx_count += copied;
  }
  unlock_rx();
  if (copied < len) {
    ESP_LOGW(TAG, "BLE RX ring buffer overflow: dropped %u bytes",
             (unsigned)(len - copied));
  }

  if (copied > 0) {
    lock_state();
    ble_transport_rx_cb_t cb = ble_state.rx_cb;
    unlock_state();
    if (cb) {
      cb();
    }
  }
}

static int ble_send_notify(uint16_t conn_handle, uint16_t attr_handle,
                           const uint8_t *data, size_t len) {
#ifdef TINYTOUCH_BLE_HOST_TEST
  if (!ble_test_notify_hook) {
    return -1;
  }
  return ble_test_notify_hook(conn_handle, attr_handle, data, len);
#else
  struct os_mbuf *om = ble_hs_mbuf_from_flat(data, (uint16_t)len);
  if (!om) {
    return BLE_HS_ENOMEM;
  }
  return ble_gatts_notify_custom(conn_handle, attr_handle, om);
#endif
}

#ifndef TINYTOUCH_BLE_HOST_TEST

static const char ble_device_name[] = "tinyTouch";
static const char ble_manufacturer_name[] = "tinyTouch";
static const char ble_firmware_revision[] = TINYTOUCH_FIRMWARE_VERSION;
static const uint8_t ble_pnp_id[7] = {0x02, 0x3A, 0x30, 0x01, 0x40, 0x00, 0x01};
static const uint8_t ble_battery_level = 100u;
static const uint8_t ble_hid_info[4] = {0x11, 0x01, 0x00, 0x03};
static const uint8_t ble_hid_input_report_ref[2] = {0x01, 0x01};
static const uint8_t ble_hid_output_report_ref[2] = {0x01, 0x02};

// Standard boot-compatible keyboard report descriptor with Report ID 1
// (8-bit modifiers, 8-bit reserved, 5-bit LED output + 3-bit pad, 6-byte keys).
static const uint8_t ble_hid_report_map[] = {
  0x05, 0x01,       // Usage Page (Generic Desktop)
  0x09, 0x06,       // Usage (Keyboard)
  0xA1, 0x01,       // Collection (Application)
  0x85, 0x01,       //   Report ID (1)
  0x05, 0x07,       //   Usage Page (Keyboard/Keypad)
  0x19, 0xE0,       //   Usage Minimum (Left Control)
  0x29, 0xE7,       //   Usage Maximum (Right GUI)
  0x15, 0x00,       //   Logical Minimum (0)
  0x25, 0x01,       //   Logical Maximum (1)
  0x95, 0x08,       //   Report Count (8)
  0x75, 0x01,       //   Report Size (1)
  0x81, 0x02,       //   Input (Data, Var, Abs)
  0x95, 0x01,       //   Report Count (1)
  0x75, 0x08,       //   Report Size (8)
  0x81, 0x01,       //   Input (Const)
  0x05, 0x08,       //   Usage Page (LEDs)
  0x19, 0x01,       //   Usage Minimum (Num Lock)
  0x29, 0x05,       //   Usage Maximum (Kana)
  0x95, 0x05,       //   Report Count (5)
  0x75, 0x01,       //   Report Size (1)
  0x91, 0x02,       //   Output (Data, Var, Abs)
  0x95, 0x01,       //   Report Count (1)
  0x75, 0x03,       //   Report Size (3)
  0x91, 0x01,       //   Output (Const)
  0x05, 0x07,       //   Usage Page (Keyboard/Keypad)
  0x19, 0x00,       //   Usage Minimum (0)
  0x2A, 0xFF, 0x00, //   Usage Maximum (255)
  0x15, 0x00,       //   Logical Minimum (0)
  0x26, 0xFF, 0x00, //   Logical Maximum (255)
  0x95, 0x06,       //   Report Count (6)
  0x75, 0x08,       //   Report Size (8)
  0x81, 0x00,       //   Input (Data, Array, Abs)
  0xC0,             // End Collection
};

// 128-bit UUIDs are stored little-endian in NimBLE BLE_UUID128_INIT():
// Console Service: 74540001-544f-4543-8820-434f4e534f4c
// Console RX:      74540002-544f-4543-8820-434f4e534f4c
// Console TX:      74540003-544f-4543-8820-434f4e534f4c
static const ble_uuid128_t console_svc_uuid = BLE_UUID128_INIT(
    0x4c, 0x4f, 0x53, 0x4e, 0x4f, 0x43, 0x20, 0x88,
    0x43, 0x45, 0x4f, 0x54, 0x01, 0x00, 0x54, 0x74);
static const ble_uuid128_t console_rx_uuid = BLE_UUID128_INIT(
    0x4c, 0x4f, 0x53, 0x4e, 0x4f, 0x43, 0x20, 0x88,
    0x43, 0x45, 0x4f, 0x54, 0x02, 0x00, 0x54, 0x74);
static const ble_uuid128_t console_tx_uuid = BLE_UUID128_INIT(
    0x4c, 0x4f, 0x53, 0x4e, 0x4f, 0x43, 0x20, 0x88,
    0x43, 0x45, 0x4f, 0x54, 0x03, 0x00, 0x54, 0x74);
static const ble_uuid16_t hid_adv_uuid16 = BLE_UUID16_INIT(0x1812);

static int gatt_append_read(struct os_mbuf *om, const void *data, size_t len) {
  if (os_mbuf_append(om, data, (uint16_t)len) != 0) {
    return BLE_ATT_ERR_INSUFFICIENT_RES;
  }
  return 0;
}

static bool ble_conn_is_encrypted(uint16_t conn_handle) {
  struct ble_gap_conn_desc desc;
  if (ble_gap_conn_find(conn_handle, &desc) != 0) {
    return false;
  }
  return desc.sec_state.encrypted != 0;
}

static int gatt_dis_access(uint16_t conn_handle, uint16_t attr_handle,
                           struct ble_gatt_access_ctxt *ctxt, void *arg) {
  (void)conn_handle;
  (void)attr_handle;
  (void)arg;
  if (ctxt->op != BLE_GATT_ACCESS_OP_READ_CHR) {
    return BLE_ATT_ERR_UNLIKELY;
  }
  uint16_t uuid16 = ble_uuid_u16(ctxt->chr->uuid);
  switch (uuid16) {
    case 0x2A29:
      return gatt_append_read(ctxt->om, ble_manufacturer_name,
                              sizeof(ble_manufacturer_name) - 1);
    case 0x2A25: {
      const char *serial = tiny_touch_serial_string();
      return gatt_append_read(ctxt->om, serial, strlen(serial));
    }
    case 0x2A26:
      return gatt_append_read(ctxt->om, ble_firmware_revision,
                              sizeof(ble_firmware_revision) - 1);
    case 0x2A50:
      return gatt_append_read(ctxt->om, ble_pnp_id, sizeof(ble_pnp_id));
    default:
      return BLE_ATT_ERR_UNLIKELY;
  }
}

static int gatt_battery_access(uint16_t conn_handle, uint16_t attr_handle,
                               struct ble_gatt_access_ctxt *ctxt, void *arg) {
  (void)conn_handle;
  (void)attr_handle;
  (void)arg;
  if (ctxt->op != BLE_GATT_ACCESS_OP_READ_CHR) {
    return BLE_ATT_ERR_UNLIKELY;
  }
  return gatt_append_read(ctxt->om, &ble_battery_level,
                          sizeof(ble_battery_level));
}

static int gatt_hid_report_ref_access(uint16_t conn_handle, uint16_t attr_handle,
                                      struct ble_gatt_access_ctxt *ctxt, void *arg) {
  (void)conn_handle;
  (void)attr_handle;
  if (ctxt->op != BLE_GATT_ACCESS_OP_READ_DSC || !arg) {
    return BLE_ATT_ERR_UNLIKELY;
  }
  return gatt_append_read(ctxt->om, arg, 2);
}

static int gatt_read_hid_input(struct os_mbuf *om) {
  uint8_t snapshot[BLE_HID_REPORT_LEN];
  lock_state();
  memcpy(snapshot, ble_state.last_hid_input, sizeof(snapshot));
  unlock_state();
  return gatt_append_read(om, snapshot, sizeof(snapshot));
}

static int gatt_read_hid_leds(struct os_mbuf *om) {
  lock_state();
  uint8_t leds = ble_state.hid_led_output;
  unlock_state();
  return gatt_append_read(om, &leds, sizeof(leds));
}

static int gatt_hid_access(uint16_t conn_handle, uint16_t attr_handle,
                           struct ble_gatt_access_ctxt *ctxt, void *arg) {
  (void)arg;
  if (!ble_conn_is_encrypted(conn_handle)) {
    return BLE_ATT_ERR_INSUFFICIENT_ENC;
  }
  uint16_t uuid16 = ble_uuid_u16(ctxt->chr->uuid);
  if (ctxt->op == BLE_GATT_ACCESS_OP_READ_CHR) {
    switch (uuid16) {
      case 0x2A4A:
        return gatt_append_read(ctxt->om, ble_hid_info, sizeof(ble_hid_info));
      case 0x2A4B:
        return gatt_append_read(ctxt->om, ble_hid_report_map,
                                sizeof(ble_hid_report_map));
      case 0x2A4E: {
        lock_state();
        uint8_t mode = ble_state.protocol_mode;
        unlock_state();
        return gatt_append_read(ctxt->om, &mode, sizeof(mode));
      }
      case 0x2A4D:
        if (attr_handle == hid_output_handle) {
          return gatt_read_hid_leds(ctxt->om);
        }
        return gatt_read_hid_input(ctxt->om);
      case 0x2A22:
        return gatt_read_hid_input(ctxt->om);
      case 0x2A32:
        return gatt_read_hid_leds(ctxt->om);
      default:
        return BLE_ATT_ERR_UNLIKELY;
    }
  } else if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR) {
    uint8_t val = 0;
    uint16_t out_len = 0;
    if (OS_MBUF_PKTLEN(ctxt->om) != 1) {
      return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }
    if (ble_hs_mbuf_to_flat(ctxt->om, &val, 1, &out_len) != 0 || out_len != 1) {
      return BLE_ATT_ERR_UNLIKELY;
    }
    switch (uuid16) {
      case 0x2A4C:
        lock_state();
        ble_state.control_point = val ? 1 : 0;
        unlock_state();
        return 0;
      case 0x2A4E:
        if (val > 1) {
          return BLE_ATT_ERR_UNLIKELY;
        }
        ble_transport_on_protocol_mode_write(val);
        return 0;
      case 0x2A4D:
        if (attr_handle != hid_output_handle) {
          return BLE_ATT_ERR_WRITE_NOT_PERMITTED;
        }
        lock_state();
        ble_state.hid_led_output = val;
        unlock_state();
        return 0;
      case 0x2A32:
        lock_state();
        ble_state.hid_led_output = val;
        unlock_state();
        return 0;
      default:
        return BLE_ATT_ERR_UNLIKELY;
    }
  }
  return BLE_ATT_ERR_UNLIKELY;
}

static int gatt_console_access(uint16_t conn_handle, uint16_t attr_handle,
                               struct ble_gatt_access_ctxt *ctxt, void *arg) {
  (void)arg;
  if (attr_handle == console_tx_handle) {
    return BLE_ATT_ERR_READ_NOT_PERMITTED;
  }
  if (attr_handle == console_rx_handle && ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR) {
    if (!ble_conn_is_encrypted(conn_handle)) {
      return BLE_ATT_ERR_INSUFFICIENT_ENC;
    }
    uint16_t pkt_len = OS_MBUF_PKTLEN(ctxt->om);
    if (pkt_len == 0) {
      return 0;
    }
    uint8_t buf[520];
    if (pkt_len > sizeof(buf)) {
      return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }
    uint16_t out_len = 0;
    if (ble_hs_mbuf_to_flat(ctxt->om, buf, sizeof(buf), &out_len) != 0) {
      return BLE_ATT_ERR_UNLIKELY;
    }
    ble_transport_on_rx(buf, out_len);
    return 0;
  }
  return BLE_ATT_ERR_UNLIKELY;
}

static struct ble_gatt_dsc_def hid_input_descriptors[] = {
  {
    .uuid = BLE_UUID16_DECLARE(0x2908),
    .att_flags = BLE_ATT_F_READ,
    .access_cb = gatt_hid_report_ref_access,
    .arg = (void *)ble_hid_input_report_ref,
  },
  { 0 },
};

static struct ble_gatt_dsc_def hid_output_descriptors[] = {
  {
    .uuid = BLE_UUID16_DECLARE(0x2908),
    .att_flags = BLE_ATT_F_READ,
    .access_cb = gatt_hid_report_ref_access,
    .arg = (void *)ble_hid_output_report_ref,
  },
  { 0 },
};

static struct ble_gatt_chr_def dis_chrs[] = {
  {
    .uuid = BLE_UUID16_DECLARE(0x2A29),
    .access_cb = gatt_dis_access,
    .flags = BLE_GATT_CHR_F_READ,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A25),
    .access_cb = gatt_dis_access,
    .flags = BLE_GATT_CHR_F_READ,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A26),
    .access_cb = gatt_dis_access,
    .flags = BLE_GATT_CHR_F_READ,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A50),
    .access_cb = gatt_dis_access,
    .flags = BLE_GATT_CHR_F_READ,
  },
  { 0 },
};

static struct ble_gatt_chr_def battery_chrs[] = {
  {
    .uuid = BLE_UUID16_DECLARE(0x2A19),
    .access_cb = gatt_battery_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_NOTIFY,
    .val_handle = &battery_level_handle,
  },
  { 0 },
};

static struct ble_gatt_chr_def hid_chrs[] = {
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4A),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4B),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_READ_ENC,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4C),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE_ENC,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4E),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE_NO_RSP |
             BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_WRITE_ENC,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4D),
    .access_cb = gatt_hid_access,
    .descriptors = hid_input_descriptors,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_NOTIFY |
             BLE_GATT_CHR_F_READ_ENC,
    .val_handle = &hid_input_handle,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A4D),
    .access_cb = gatt_hid_access,
    .descriptors = hid_output_descriptors,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE |
             BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_READ_ENC |
             BLE_GATT_CHR_F_WRITE_ENC,
    .val_handle = &hid_output_handle,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A22),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_NOTIFY |
             BLE_GATT_CHR_F_READ_ENC,
    .val_handle = &boot_hid_input_handle,
  },
  {
    .uuid = BLE_UUID16_DECLARE(0x2A32),
    .access_cb = gatt_hid_access,
    .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE |
             BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_READ_ENC |
             BLE_GATT_CHR_F_WRITE_ENC,
    .val_handle = &boot_hid_output_handle,
  },
  { 0 },
};

static struct ble_gatt_chr_def console_chrs[] = {
  {
    .uuid = &console_rx_uuid.u,
    .access_cb = gatt_console_access,
    .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP |
             BLE_GATT_CHR_F_WRITE_ENC,
    .val_handle = &console_rx_handle,
  },
  {
    .uuid = &console_tx_uuid.u,
    .access_cb = gatt_console_access,
    .flags = BLE_GATT_CHR_F_NOTIFY,
    .val_handle = &console_tx_handle,
  },
  { 0 },
};

static const struct ble_gatt_svc_def gatt_svcs[] = {
  {
    .type = BLE_GATT_SVC_TYPE_PRIMARY,
    .uuid = BLE_UUID16_DECLARE(0x180A),
    .characteristics = dis_chrs,
  },
  {
    .type = BLE_GATT_SVC_TYPE_PRIMARY,
    .uuid = BLE_UUID16_DECLARE(0x180F),
    .characteristics = battery_chrs,
  },
  {
    .type = BLE_GATT_SVC_TYPE_PRIMARY,
    .uuid = BLE_UUID16_DECLARE(0x1812),
    .characteristics = hid_chrs,
  },
  {
    .type = BLE_GATT_SVC_TYPE_PRIMARY,
    .uuid = &console_svc_uuid.u,
    .characteristics = console_chrs,
  },
  { 0 },
};

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg);

static bool ble_is_stopping(void) {
  lock_state();
  bool stopping = ble_state.stopping;
  unlock_state();
  return stopping;
}

static bool ble_is_active_conn(uint16_t conn_handle) {
  lock_state();
  bool match = ble_state.connected &&
               ble_state.conn_handle != BLE_CONN_HANDLE_NONE &&
               conn_handle == ble_state.conn_handle;
  unlock_state();
  return match;
}

static bool ble_start_advertising(bool fast) {
  if (ble_is_stopping()) {
    return false;
  }

  struct ble_hs_adv_fields fields;
  memset(&fields, 0, sizeof(fields));
  fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
  fields.appearance = 0x03C1;
  fields.appearance_is_present = 1;
  fields.uuids16 = &hid_adv_uuid16;
  fields.num_uuids16 = 1;
  fields.uuids16_is_complete = 1;

  int rc = ble_gap_adv_set_fields(&fields);
  if (rc != 0) {
    ESP_LOGE(TAG, "ble_gap_adv_set_fields failed: rc=%d", rc);
    return false;
  }

  struct ble_hs_adv_fields rsp_fields;
  memset(&rsp_fields, 0, sizeof(rsp_fields));
  rsp_fields.name = (const uint8_t *)ble_device_name;
  rsp_fields.name_len = (uint8_t)(sizeof(ble_device_name) - 1);
  rsp_fields.name_is_complete = 1;
  rsp_fields.uuids128 = &console_svc_uuid;
  rsp_fields.num_uuids128 = 1;
  rsp_fields.uuids128_is_complete = 1;

  rc = ble_gap_adv_rsp_set_fields(&rsp_fields);
  if (rc != 0) {
    ESP_LOGE(TAG, "ble_gap_adv_rsp_set_fields failed: rc=%d", rc);
    return false;
  }

  struct ble_gap_adv_params adv_params;
  memset(&adv_params, 0, sizeof(adv_params));
  adv_params.conn_mode = BLE_GAP_CONN_MODE_UND;
  adv_params.disc_mode = BLE_GAP_DISC_MODE_GEN;

  adv_params.itvl_min = fast ? BLE_GAP_ADV_ITVL_MS(20) : BLE_GAP_ADV_ITVL_MS(760);
  adv_params.itvl_max = adv_params.itvl_min;

  rc = ble_gap_adv_start(own_addr_type, NULL, fast ? 30000 : BLE_HS_FOREVER, &adv_params,
                         ble_gap_event_cb, NULL);
  if (rc != 0 && rc != BLE_HS_EALREADY) {
    ESP_LOGE(TAG, "ble_gap_adv_start failed: rc=%d", rc);
    return false;
  }
  return true;
}

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg) {
  (void)arg;
  switch (event->type) {
    case BLE_GAP_EVENT_CONNECT:
      if (event->connect.status == 0) {
        uint16_t ch = event->connect.conn_handle;
        ble_transport_on_connect(ch);
        uint16_t current_mtu = ble_att_mtu(ch);
        if (current_mtu > BLE_MIN_ATT_MTU) {
          ble_transport_on_mtu_for_conn(ch, current_mtu);
        }
        bool already_encrypted = ble_conn_is_encrypted(ch);
        if (already_encrypted) {
          ble_transport_on_enc_change_for_conn(ch, 0, true);
        } else {
          (void)ble_gap_security_initiate(ch);
        }
        struct ble_gap_upd_params upd = {
          .itvl_min = 12,
          .itvl_max = 24,
          .latency = 4,  // Permit up to 150 ms between idle events at the 30 ms maximum.
          .supervision_timeout = 400,
          .min_ce_len = 0,
          .max_ce_len = 0,
        };
        (void)ble_gap_update_params(ch, &upd);
      } else if (!ble_is_stopping()) {
        (void)ble_start_advertising(true);
      }
      return 0;

    case BLE_GAP_EVENT_DISCONNECT:
      if (ble_is_active_conn(event->disconnect.conn.conn_handle)) {
        ble_transport_on_disconnect();
      }
      if (!ble_is_stopping()) {
        (void)ble_start_advertising(true);
      }
      return 0;

    case BLE_GAP_EVENT_ADV_COMPLETE:
      if (!ble_is_stopping() && !ble_transport_is_connected()) {
        (void)ble_start_advertising(event->adv_complete.reason != BLE_HS_ETIMEOUT);
      }
      return 0;

    case BLE_GAP_EVENT_ENC_CHANGE: {
      uint16_t ch = event->enc_change.conn_handle;
      bool enc = ble_conn_is_encrypted(ch);
      ble_transport_on_enc_change_for_conn(ch, event->enc_change.status, enc);
      return 0;
    }

    case BLE_GAP_EVENT_SUBSCRIBE:
      ble_transport_on_subscribe_for_conn(event->subscribe.conn_handle,
                                          event->subscribe.attr_handle,
                                          event->subscribe.cur_notify != 0);
      return 0;

    case BLE_GAP_EVENT_MTU:
      ble_transport_on_mtu_for_conn(event->mtu.conn_handle, event->mtu.value);
      return 0;

    case BLE_GAP_EVENT_REPEAT_PAIRING: {
      struct ble_gap_conn_desc desc;
      if (ble_gap_conn_find(event->repeat_pairing.conn_handle, &desc) == 0) {
        (void)ble_store_util_delete_peer(&desc.peer_id_addr);
      }
      return BLE_GAP_REPEAT_PAIRING_RETRY;
    }

    default:
      return 0;
  }
}

static void ble_on_reset(int reason) {
  (void)reason;
  ESP_LOGW(TAG, "NimBLE host reset: reason=%d", reason);
  if (ble_transport_is_connected()) {
    ble_transport_on_disconnect();
  }
}

static void ble_on_sync(void) {
  int rc = ble_hs_util_ensure_addr(0);
  if (rc == 0) {
    rc = ble_hs_id_infer_auto(0, &own_addr_type);
  }
  bool ok = (rc == 0) && ble_start_advertising(true);
  sync_succeeded = ok;
  if (sync_sem) {
    (void)xSemaphoreGive(sync_sem);
  }
}

static void ble_host_task(void *param) {
  (void)param;
  nimble_port_run();
  nimble_port_freertos_deinit();
}

static void ble_clear_bonds_disconnect_cb(void *arg) {
  (void)arg;
  lock_state();
  bool should_term = ble_state.active && !ble_state.stopping &&
                     ble_state.connected &&
                     ble_state.conn_handle != BLE_CONN_HANDLE_NONE;
  uint16_t ch = ble_state.conn_handle;
  unlock_state();
  if (should_term) {
    (void)ble_gap_terminate(ch, BLE_ERR_REM_USER_CONN_TERM);
  }
}

#endif // !TINYTOUCH_BLE_HOST_TEST

bool ble_transport_start(ble_transport_rx_cb_t rx_cb,
                         ble_transport_disconnect_cb_t disconnect_cb) {
  if (!state_lock) {
    state_lock = xSemaphoreCreateMutex();
    if (!state_lock) {
      return false;
    }
  }
  if (!rx_lock) {
    rx_lock = xSemaphoreCreateMutex();
    if (!rx_lock) {
      return false;
    }
  }

  lock_state();
  if (ble_state.active) {
    ble_state.rx_cb = rx_cb;
    ble_state.disconnect_cb = disconnect_cb;
    unlock_state();
    return true;
  }
  ble_state = (ble_transport_state_t){
    .active = false,
    .stopping = false,
    .connected = false,
    .encrypted = false,
    .tx_notify_enabled = false,
    .hid_notify_enabled = false,
    .boot_hid_notify_enabled = false,
    .protocol_mode = 1,
    .control_point = 1,
    .hid_led_output = 0,
    .conn_handle = BLE_CONN_HANDLE_NONE,
    .conn_mtu = BLE_MIN_ATT_MTU,
    .session_id = ble_state.session_id,
    .rx_cb = rx_cb,
    .disconnect_cb = disconnect_cb,
  };
  unlock_state();
  ble_clear_rx_buffer();

#ifdef TINYTOUCH_BLE_HOST_TEST
  lock_state();
  ble_state.active = true;
  unlock_state();
  return true;
#else
  if (!sync_sem) {
    sync_sem = xSemaphoreCreateBinary();
    if (!sync_sem) {
      return false;
    }
  }
  if (!clear_bonds_timer) {
    const esp_timer_create_args_t timer_args = {
      .callback = ble_clear_bonds_disconnect_cb,
      .name = "ble_clear_bonds",
    };
    if (esp_timer_create(&timer_args, &clear_bonds_timer) != ESP_OK) {
      return false;
    }
  }

  sync_succeeded = false;
  esp_err_t err = nimble_port_init();
  if (err != ESP_OK) {
    ESP_LOGE(TAG, "nimble_port_init failed: %d", (int)err);
    return false;
  }

  ble_hs_cfg.reset_cb = ble_on_reset;
  ble_hs_cfg.sync_cb = ble_on_sync;
  ble_hs_cfg.store_status_cb = ble_store_util_status_rr;
  ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_NO_IO;
  ble_hs_cfg.sm_bonding = 1;
  ble_hs_cfg.sm_mitm = 0;
  ble_hs_cfg.sm_sc = 1;
  ble_hs_cfg.sm_our_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;
  ble_hs_cfg.sm_their_key_dist = BLE_SM_PAIR_KEY_DIST_ENC | BLE_SM_PAIR_KEY_DIST_ID;

  (void)ble_att_set_preferred_mtu(BLE_PREFERRED_ATT_MTU);
  ble_svc_gap_init();
  ble_svc_gatt_init();

  if (ble_svc_gap_device_name_set(ble_device_name) != 0 ||
      ble_svc_gap_device_appearance_set(0x03C1) != 0 ||
      ble_gatts_count_cfg(gatt_svcs) != 0 ||
      ble_gatts_add_svcs(gatt_svcs) != 0) {
    ESP_LOGE(TAG, "NimBLE GATT/GAP service registration failed");
    (void)nimble_port_deinit();
    return false;
  }

  ble_store_config_init();
  nimble_port_freertos_init(ble_host_task);

  if (xSemaphoreTake(sync_sem, pdMS_TO_TICKS(BLE_SYNC_TIMEOUT_MS)) != pdTRUE ||
      !sync_succeeded) {
    ESP_LOGE(TAG, "NimBLE host sync/advertising startup failed");
    if (nimble_port_stop() == 0) {
      (void)nimble_port_deinit();
    }
    return false;
  }

  lock_state();
  ble_state.active = true;
  unlock_state();
  return true;
#endif
}

bool ble_transport_is_active(void) {
  lock_state();
  bool active = ble_state.active;
  unlock_state();
  return active;
}

bool ble_transport_is_connected(void) {
  lock_state();
  bool connected = ble_state.active && ble_state.connected;
  unlock_state();
  return connected;
}

bool ble_transport_is_encrypted(void) {
  lock_state();
  bool encrypted = ble_state.active && ble_state.connected && ble_state.encrypted;
  unlock_state();
  return encrypted;
}

bool ble_transport_has_bonds(void) {
  if (!ble_transport_is_active()) {
    return false;
  }
#ifdef TINYTOUCH_BLE_HOST_TEST
  return ble_test_bond_count > 0;
#else
  int count = 0;
  return ble_store_util_count(BLE_STORE_OBJ_TYPE_PEER_SEC, &count) == 0 &&
         count > 0;
#endif
}

uint32_t ble_transport_session_id(void) {
  lock_state();
  uint32_t id = ble_state.session_id;
  unlock_state();
  return id;
}

bool ble_transport_clear_bonds(void) {
  if (!ble_transport_is_active()) {
    return false;
  }
#ifdef TINYTOUCH_BLE_HOST_TEST
  if (ble_test_clear_bonds_fail) {
    return false;
  }
  ble_test_bond_count = 0;
  return true;
#else
  if (ble_store_clear() != 0) {
    return false;
  }
  if (ble_transport_is_connected() && clear_bonds_timer) {
    (void)esp_timer_stop(clear_bonds_timer);
    (void)esp_timer_start_once(clear_bonds_timer,
                               BLE_CLEAR_BONDS_DISCONNECT_DELAY_US);
  }
  return true;
#endif
}

bool ble_transport_console_ready(void) {
  lock_state();
  bool ready = ble_console_ready_locked();
  unlock_state();
  return ready;
}

size_t ble_transport_console_available(void) {
  lock_rx();
  size_t available = rx_count;
  unlock_rx();
  return available;
}

size_t ble_transport_console_read(char *out, size_t max_len) {
  if (!out || max_len == 0) {
    return 0;
  }
  lock_rx();
  size_t count = rx_count < max_len ? rx_count : max_len;
  if (count > 0) {
    size_t first = BLE_RX_BUF_SIZE - rx_tail;
    if (first > count) {
      first = count;
    }
    memcpy(out, rx_ring + rx_tail, first);
    if (count > first) {
      memcpy(out + first, rx_ring, count - first);
    }
    rx_tail = (rx_tail + count) % BLE_RX_BUF_SIZE;
    rx_count -= count;
  }
  unlock_rx();
  return count;
}

bool ble_transport_console_write(const char *data, size_t len,
                                 int64_t deadline_us) {
  if (len > 0 && !data) {
    return false;
  }

  lock_state();
  if (!ble_console_ready_locked()) {
    unlock_state();
    return false;
  }
  if (len == 0) {
    unlock_state();
    return true;
  }
  uint32_t start_session = ble_state.session_id;
  unlock_state();

  size_t offset = 0;
  while (offset < len) {
    lock_state();
    if (!ble_console_ready_locked() || ble_state.session_id != start_session) {
      unlock_state();
      return false;
    }
    uint16_t conn_handle = ble_state.conn_handle;
    uint16_t attr_handle = ble_tx_attr_handle();
    uint16_t mtu = ble_state.conn_mtu;
    unlock_state();

    size_t payload_max = mtu > BLE_ATT_OVERHEAD ? (size_t)(mtu - BLE_ATT_OVERHEAD) : 20u;
    if (payload_max < 20u) {
      payload_max = 20u;
    }
    if (payload_max > BLE_MAX_CONSOLE_CHUNK) {
      payload_max = BLE_MAX_CONSOLE_CHUNK;
    }
    size_t chunk_len = len - offset;
    if (chunk_len > payload_max) {
      chunk_len = payload_max;
    }

    int rc = ble_send_notify(conn_handle, attr_handle,
                             (const uint8_t *)(data + offset), chunk_len);
    if (rc == 0) {
      offset += chunk_len;
    } else if (rc == BLE_HS_ENOMEM) {
      if (esp_timer_get_time() >= deadline_us) {
        return false;
      }
      ble_delay_ms(5);
    } else {
      return false;
    }
  }
  return true;
}

bool ble_transport_hid_ready(void) {
  lock_state();
  bool ready = ble_hid_ready_locked();
  unlock_state();
  return ready;
}

bool ble_transport_hid_send_report(uint8_t modifier, const uint8_t keys[6]) {
  uint8_t report[BLE_HID_REPORT_LEN] = {modifier, 0x00, 0, 0, 0, 0, 0, 0};
  if (keys) {
    memcpy(report + 2, keys, 6);
  }

  lock_state();
  if (!ble_hid_ready_locked()) {
    unlock_state();
    return false;
  }
  uint32_t start_session = ble_state.session_id;
  unlock_state();

  int64_t deadline = esp_timer_get_time() + BLE_HID_RETRY_MS * 1000LL;
  while (true) {
    lock_state();
    uint16_t attr_handle = ble_active_hid_handle_locked();
    if (attr_handle == 0 || ble_state.session_id != start_session) {
      unlock_state();
      return false;
    }
    uint16_t conn_handle = ble_state.conn_handle;
    memcpy(ble_state.last_hid_input, report, sizeof(report));
    unlock_state();

    int rc = ble_send_notify(conn_handle, attr_handle, report, sizeof(report));
    if (rc == 0) {
      return true;
    }
    if (rc == BLE_HS_ENOMEM && esp_timer_get_time() < deadline) {
      ble_delay_ms(5);
      continue;
    }
    return false;
  }
}

void ble_transport_disconnect_and_stop(void) {
  lock_state();
  bool was_active = ble_state.active;
  if (!was_active) {
    unlock_state();
    return;
  }
  bool was_connected = ble_state.connected;
  uint16_t conn_handle = ble_state.conn_handle;
  ble_state.stopping = true;
  unlock_state();

#ifndef TINYTOUCH_BLE_HOST_TEST
  if (clear_bonds_timer) {
    (void)esp_timer_stop(clear_bonds_timer);
  }
  (void)ble_gap_adv_stop();
  if (was_connected && conn_handle != BLE_CONN_HANDLE_NONE) {
    (void)ble_gap_terminate(conn_handle, BLE_ERR_REM_USER_CONN_TERM);
    TickType_t start = xTaskGetTickCount();
    while (ble_transport_is_connected() &&
           (xTaskGetTickCount() - start) < pdMS_TO_TICKS(BLE_DISCONNECT_WAIT_MS)) {
      ble_delay_ms(10);
    }
  }
  if (nimble_port_stop() == 0) {
    (void)nimble_port_deinit();
  }
#else
  (void)was_connected;
  (void)conn_handle;
#endif

  lock_state();
  ble_state.active = false;
  ble_state.stopping = false;
  ble_state.connected = false;
  ble_state.encrypted = false;
  ble_state.tx_notify_enabled = false;
  ble_state.hid_notify_enabled = false;
  ble_state.boot_hid_notify_enabled = false;
  ble_state.conn_handle = BLE_CONN_HANDLE_NONE;
  ble_state.conn_mtu = BLE_MIN_ATT_MTU;
  memset(ble_state.last_hid_input, 0, sizeof(ble_state.last_hid_input));
  unlock_state();
  ble_clear_rx_buffer();
}

#ifdef TINYTOUCH_BLE_HOST_TEST
static void ble_test_set_notify_flags(bool tx_notify, bool hid_notify,
                                      bool boot_hid_notify) {
  lock_state();
  ble_state.tx_notify_enabled = tx_notify;
  ble_state.hid_notify_enabled = hid_notify;
  ble_state.boot_hid_notify_enabled = boot_hid_notify;
  unlock_state();
}

static void ble_test_reset(void) {
  lock_state();
  ble_state = (ble_transport_state_t){
    .protocol_mode = 1,
    .control_point = 1,
    .conn_handle = BLE_CONN_HANDLE_NONE,
    .conn_mtu = BLE_MIN_ATT_MTU,
  };
  unlock_state();
  ble_clear_rx_buffer();
  ble_test_notify_hook = NULL;
  ble_test_bond_count = 0;
  ble_test_clear_bonds_fail = false;
}
#endif
