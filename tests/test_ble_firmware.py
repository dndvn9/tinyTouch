"""Host C tests for BLE mode configuration, transport, console, and HID routing."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BleFirmwareTests(unittest.TestCase):
    def _compile_and_run(self, source_file: str, extra_headers: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            for name in (
                "freertos/FreeRTOS.h", "freertos/semphr.h", "freertos/task.h",
                "driver/uart.h", "driver/gpio.h", "esp_log.h", "esp_system.h",
                "nvs.h", "mbedtls/sha256.h",
            ):
                header = build / name
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text('#include "led_stubs.h"\n')
            for rel, content in (extra_headers or {}).items():
                target = build / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            executable = build / "ble_host_test"
            flags = (
                ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
                if os.environ.get("TINYTOUCH_TEST_SANITIZERS")
                else []
            )
            subprocess.run(
                [
                    os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-Wno-sign-compare", "-Wno-misleading-indentation", *flags,
                    "-I", str(build), "-I", str(ROOT / "tests/host"),
                    "-I", str(ROOT / "firmware/tiny_touch_unified/main"),
                    str(ROOT / "tests/host" / source_file), "-o", str(executable),
                ],
                check=True,
                text=True,
            )
            subprocess.run([str(executable)], check=True, timeout=10)

    def test_ble_mode_persistence_and_schema6_compatibility(self):
        self._compile_and_run("ble_config_test.c")

    def test_ble_transport_encryption_gating_and_chunking(self):
        self._compile_and_run(
            "ble_transport_test.c",
            extra_headers={
                "esp_err.h": "typedef int esp_err_t;\n",
                "esp_timer.h": "int64_t esp_timer_get_time(void);\n",
                "tusb.h": "typedef struct { int unused; } tusb_desc_device_t;\n",
                "host_pairing.h": "void host_pairing_usb_reset(void);\n",
            },
        )

    def test_ble_console_dual_channel_and_ota_reboot(self):
        self._compile_and_run(
            "ble_console_test.c",
            extra_headers={
                "esp_system.h": '#include "led_stubs.h"\nvoid esp_restart(void);\n',
                "esp_timer.h": "#pragma once\n#include <stdint.h>\nint64_t esp_timer_get_time(void);\n",
                "freertos/task.h": (
                    "#pragma once\n"
                    '#include "led_stubs.h"\n'
                    "void vTaskDelete(TaskHandle_t task);\n"
                    "static inline int ble_console_xTaskCreate(void (*task)(void *), "
                    "const char *name, int stack, void *arg, int priority, "
                    "TaskHandle_t *handle) {\n"
                    "  (void)task; (void)name; (void)stack; (void)arg; (void)priority;\n"
                    "  if (handle) *handle = (void *)1;\n"
                    "  return pdPASS;\n"
                    "}\n"
                    "#define xTaskCreate ble_console_xTaskCreate\n"
                ),
                "mbedtls/base64.h": (
                    "#pragma once\n#include <stddef.h>\n"
                    "int mbedtls_base64_decode(unsigned char *dst, size_t dlen, "
                    "size_t *olen, const unsigned char *src, size_t slen);\n"
                ),
                "mbedtls/md.h": (
                    "#pragma once\n#include <stddef.h>\n"
                    "typedef int mbedtls_md_type_t;\n"
                    "typedef struct { int unused; } mbedtls_md_info_t;\n"
                    "#define MBEDTLS_MD_SHA256 1\n"
                    "const mbedtls_md_info_t *mbedtls_md_info_from_type(mbedtls_md_type_t md_type);\n"
                    "int mbedtls_md_hmac(const mbedtls_md_info_t *md_info, "
                    "const unsigned char *key, size_t keylen, "
                    "const unsigned char *input, size_t ilen, "
                    "unsigned char *output);\n"
                ),
                "nvs_flash.h": (
                    '#pragma once\n#include "led_stubs.h"\n'
                    "esp_err_t nvs_flash_erase(void);\n"
                    "esp_err_t nvs_flash_init(void);\n"
                ),
                "tusb.h": (
                    "#pragma once\n#include <stdbool.h>\n#include <stdint.h>\n"
                    "bool tud_cdc_connected(void);\n"
                    "uint32_t tud_cdc_available(void);\n"
                    "uint32_t tud_cdc_read(void *buffer, uint32_t bufsize);\n"
                    "uint32_t tud_cdc_write(const void *buffer, uint32_t bufsize);\n"
                    "uint32_t tud_cdc_write_flush(void);\n"
                ),
            },
        )

    def test_ble_hid_routing_pacing_and_disconnect_safety(self):
        self._compile_and_run(
            "ble_hid_test.c",
            extra_headers={
                "tusb.h": (
                    "#pragma once\n#include <stdbool.h>\n#include <stdint.h>\n"
                    "typedef struct { int unused; } tusb_desc_device_t;\n"
                    "bool tud_mounted(void);\n"
                    "bool tud_suspended(void);\n"
                    "bool tud_remote_wakeup(void);\n"
                ),
                "class/hid/hid_device.h": (
                    "#pragma once\n#include <stdbool.h>\n#include <stdint.h>\n"
                    "typedef int hid_report_type_t;\n"
                    "typedef struct { uint8_t bytes[8]; } hid_keyboard_report_t;\n"
                    "#define HID_REPORT_TYPE_INPUT 1\n"
                    "#define KEYBOARD_MODIFIER_LEFTSHIFT 2\n"
                    "#define HID_KEY_ENTER 40\n"
                    "#define HID_ASCII_TO_KEYCODE "
                    "['a'] = {0, 4}, ['A'] = {1, 4}, ['b'] = {0, 5}, ['B'] = {1, 5}, ['1'] = {0, 30}\n"
                    "bool tud_hid_ready(void);\n"
                    "bool tud_hid_keyboard_report(uint8_t instance, uint8_t modifier, const uint8_t *keys);\n"
                ),
                "esp_random.h": (
                    "#pragma once\n#include <stddef.h>\n"
                    "void esp_fill_random(void *buf, size_t len);\n"
                ),
                "esp_timer.h": (
                    "#pragma once\n#include <stdint.h>\n#include \"led_stubs.h\"\n"
                    "typedef struct ble_hid_timer *esp_timer_handle_t;\n"
                    "typedef struct {\n"
                    "  void (*callback)(void *arg);\n"
                    "  const char *name;\n"
                    "} esp_timer_create_args_t;\n"
                    "esp_err_t esp_timer_create(const esp_timer_create_args_t *args, esp_timer_handle_t *out);\n"
                    "esp_err_t esp_timer_start_once(esp_timer_handle_t timer, uint64_t timeout_us);\n"
                    "esp_err_t esp_timer_stop(esp_timer_handle_t timer);\n"
                    "int64_t esp_timer_get_time(void);\n"
                ),
                "freertos/queue.h": (
                    "#pragma once\n#include \"led_stubs.h\"\n"
                    "typedef void *QueueHandle_t;\n"
                    "QueueHandle_t xQueueCreate(uint32_t length, uint32_t item_size);\n"
                    "void xQueueReset(QueueHandle_t queue);\n"
                    "BaseType_t xQueueSend(QueueHandle_t queue, const void *item, TickType_t ticks);\n"
                    "BaseType_t xQueueOverwrite(QueueHandle_t queue, const void *item);\n"
                    "BaseType_t xQueueReceive(QueueHandle_t queue, void *out, TickType_t ticks);\n"
                ),
                "freertos/task.h": (
                    "#pragma once\n#include \"led_stubs.h\"\n"
                    "#define taskENTER_CRITICAL(lock) portENTER_CRITICAL(lock)\n"
                    "#define taskEXIT_CRITICAL(lock) portEXIT_CRITICAL(lock)\n"
                    "static inline int ble_hid_xTaskCreate(void (*task)(void *), "
                    "const char *name, int stack, void *arg, int priority, "
                    "TaskHandle_t *handle) {\n"
                    "  (void)task; (void)name; (void)stack; (void)arg; (void)priority;\n"
                    "  if (handle) *handle = (void *)1;\n"
                    "  return pdPASS;\n"
                    "}\n"
                    "#define xTaskCreate ble_hid_xTaskCreate\n"
                ),
                "mbedtls/aes.h": (
                    "#pragma once\n#include <stddef.h>\n#include <stdint.h>\n"
                    "typedef struct { uint8_t key[32]; } mbedtls_aes_context;\n"
                    "void mbedtls_aes_init(mbedtls_aes_context *ctx);\n"
                    "void mbedtls_aes_free(mbedtls_aes_context *ctx);\n"
                    "int mbedtls_aes_setkey_enc(mbedtls_aes_context *ctx, const unsigned char *key, unsigned int keybits);\n"
                    "int mbedtls_aes_crypt_ctr(mbedtls_aes_context *ctx, size_t length, size_t *nc_off, "
                    "unsigned char nonce_counter[16], unsigned char stream_block[16], "
                    "const unsigned char *input, unsigned char *output);\n"
                ),
                "mbedtls/md.h": (
                    "#pragma once\n#include <stddef.h>\n"
                    "typedef int mbedtls_md_type_t;\n"
                    "typedef struct { int unused; } mbedtls_md_info_t;\n"
                    "#define MBEDTLS_MD_SHA256 1\n"
                    "const mbedtls_md_info_t *mbedtls_md_info_from_type(mbedtls_md_type_t md_type);\n"
                    "int mbedtls_md_hmac(const mbedtls_md_info_t *md_info, "
                    "const unsigned char *key, size_t keylen, "
                    "const unsigned char *input, size_t ilen, "
                    "unsigned char *output);\n"
                ),
            },
        )


if __name__ == "__main__":
    unittest.main()
