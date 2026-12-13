---
type: task
status: todo
priority: high
created: 2026-11-02
tags: zigbee
effort: M
blocked-by: homelab/k3s-cluster
---

# Zigbee bridge on the cluster

Run Zigbee2MQTT with the USB coordinator passed through to one Pi. Waits for the k3s cluster
in the parent project, named `homelab/k3s-cluster`.

- [ ] Pin the pod to the node with the coordinator
- [ ] Pair the first two sensors
