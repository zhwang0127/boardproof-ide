#include "sensor.h"

void sensor_on_disconnect(struct sensor_link *link)
{
    link->peer_ready = false;
    link->subscribed = false;
}

void sensor_on_peer_ready(struct sensor_link *link)
{
    link->peer_ready = true;
#ifdef SENSOR_RECONNECT
    link->subscribed = true;
#endif
}
