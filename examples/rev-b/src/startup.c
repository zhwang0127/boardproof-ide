/* Standalone Cortex-M4 smoke image. The result is visible in a debugger. */
#include <stdint.h>
#include "sensor.h"

static uint8_t stack[1024] __attribute__((aligned(8)));
static volatile uint32_t reconnect_observed;

void Reset_Handler(void) __attribute__((noreturn));

static __attribute__((noreturn)) void default_handler(void)
{
    for (;;) { }
}

void Reset_Handler(void)
{
    struct sensor_link sensor = { false, false };
    sensor_on_disconnect(&sensor);
    sensor_on_peer_ready(&sensor);
    reconnect_observed = sensor.peer_ready && sensor.subscribed;
    for (;;) {
        __asm volatile ("wfi");
    }
}

__extension__ static const uintptr_t vector_table[98] __attribute__((used, section("RESET"))) = {
    [0] = (uintptr_t)(stack + sizeof(stack)),
    [1] = (uintptr_t)Reset_Handler,
    [2 ... 6] = (uintptr_t)default_handler,
    [11 ... 12] = (uintptr_t)default_handler,
    [14 ... 97] = (uintptr_t)default_handler,
};
