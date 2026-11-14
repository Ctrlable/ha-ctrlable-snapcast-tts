// Ctrlable: how much room is left for the next firmware (2026-11-01).
// See packages/ctrlable_slot_size.yaml.
#pragma once
#include <cmath>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <esp_image_format.h>

namespace ctrlable_slot {

// Size of the slot the next OTA will be written to. The two app slots are
// the same size, and the next update has to fit in this one.
inline float next_slot_kb() {
  const esp_partition_t *p = esp_ota_get_next_update_partition(nullptr);
  return p ? p->size / 1024.0f : NAN;
}

// Size of the firmware that is running now.
inline float running_image_kb() {
  const esp_partition_t *run = esp_ota_get_running_partition();
  if (run == nullptr) return NAN;
  esp_partition_pos_t pos = {.offset = run->address, .size = run->size};
  esp_image_metadata_t meta = {};
  if (esp_image_verify(ESP_IMAGE_VERIFY_SILENT, &pos, &meta) != ESP_OK) return NAN;
  return meta.image_len / 1024.0f;
}

}  // namespace ctrlable_slot
