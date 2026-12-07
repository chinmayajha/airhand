idf_component_register(
    SRCS
        "main.c"
        "proto.c"
        "frame.c"
        "uart_link.c"
        "bt_hid.c"
        "bt_audio.c"
    INCLUDE_DIRS "."
    REQUIRES bt esp_hid nvs_flash driver esp_driver_uart esp_event esp_timer esp_hw_support
)

target_compile_definitions(${COMPONENT_LIB} PRIVATE PROTO_VERSION="${PROJECT_VER}")
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra)
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=smp_check_auth_req" "-Wl,--wrap=btm_sec_clear_ble_keys")
