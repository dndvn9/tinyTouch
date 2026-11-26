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


if __name__ == "__main__":
    unittest.main()
