#ifndef BOARDPROOF_SENSOR_H
#define BOARDPROOF_SENSOR_H

#include <stdbool.h>

struct sensor_link {
    bool peer_ready;
    bool subscribed;
};

void sensor_on_disconnect(struct sensor_link *link);
void sensor_on_peer_ready(struct sensor_link *link);

#endif
