#pragma once

#define CONFIG_CONSOLE_STACK_SIZE 8192

void config_console_start(void);
void config_console_send_line(const char *line);
void config_console_send_event_line(const char *line);
void config_console_ble_rx_ready(void);
void config_console_ble_disconnected(void);
