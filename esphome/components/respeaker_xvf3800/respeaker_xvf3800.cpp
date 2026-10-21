#include "respeaker_xvf3800.h"
#include "esphome/components/md5/md5.h"
#include <esp_http_client.h>
#include <esp_heap_caps.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include "esphome/core/application.h"
#include "esphome/core/component.h"
#include "esphome/core/defines.h"
#include "esphome/core/helpers.h"
#include "esphome/core/log.h"
#include "esphome/core/hal.h"

#include <cinttypes>
#include <cstring>

namespace esphome {
namespace respeaker_xvf3800 {

static const char *const TAG = "respeaker_xvf3800";

void RespeakerXVF3800::setup() {
  ESP_LOGCONFIG(TAG, "Setting up RespeakerXVF3800...");

  uint8_t test_data;
  i2c::ErrorCode err = this->read(&test_data, 1);
  if (err != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "Could not communicate with XVF3800 at configured I2C address");
    this->mark_failed();
    return;
  }

  // Wait for XMOS to boot...
  this->set_timeout(3000, [this]() {
    if (!this->dfu_get_version_()) {
      ESP_LOGE(TAG, "Communication with Respeaker XVF3800 failed");
      this->mark_failed();
    } else if (!this->versions_match_() && this->firmware_bin_is_valid_() && this->auto_update_ &&
               !this->auto_update_()) {
      // Ctrlable: held (USB Device mode). Never block the boot on it.
      this->update_held_ = true;
      ESP_LOGW(TAG, "XMOS %u.%u.%u differs from the bundled image; update held", this->firmware_version_major_,
               this->firmware_version_minor_, this->firmware_version_patch_);
    } else if (!this->versions_match_() && this->firmware_bin_is_valid_()) {
      ESP_LOGW(TAG, "Expected XMOS version: %u.%u.%u; found: %u.%u.%u. Updating...", this->firmware_bin_version_major_,
               this->firmware_bin_version_minor_, this->firmware_bin_version_patch_, this->firmware_version_major_,
               this->firmware_version_minor_, this->firmware_version_patch_);
      this->start_dfu_update();
    }
  });
}

void RespeakerXVF3800::dump_config() {
  ESP_LOGCONFIG(TAG, "Respeaker XVF3800:");
  LOG_I2C_DEVICE(this);
  LOG_PIN("  Reset Pin: ", this->reset_pin_);
  if (this->firmware_version_major_ || this->firmware_version_minor_ || this->firmware_version_patch_) {
    ESP_LOGCONFIG(TAG, "  XMOS firmware version: %u.%u.%u", this->firmware_version_major_,
                  this->firmware_version_minor_, this->firmware_version_patch_);
  }
}

void RespeakerXVF3800::loop() {
  if (this->usb_fetch_state_ == 2) {
    this->usb_fetch_state_ = 0;
    this->begin_usb_write_();
  } else if (this->usb_fetch_state_ == 3) {
    this->usb_fetch_state_ = 0;
  }
  switch (this->dfu_update_status_) {
    case UPDATE_IN_PROGRESS: {
      // Ctrlable: one block per loop pass made the 0.93 MB USB image take ~6
      // minutes inside the full firmware (7,296 blocks at the loop's pace).
      // Send blocks for up to 20 ms per pass; a not-ready XMOS returns at once.
      const uint32_t t0 = millis();
      do {
        this->dfu_update_status_ = this->dfu_update_send_block_();
      } while (this->dfu_update_status_ == UPDATE_IN_PROGRESS && millis() - t0 < 20 &&
               this->bytes_written_ < this->firmware_bin_length_);
      break;
    }
    case UPDATE_REBOOT_PENDING:
    case UPDATE_VERIFY_NEW_VERSION:
      this->dfu_update_status_ = this->dfu_update_send_block_();
      break;

    case UPDATE_COMMUNICATION_ERROR:
    case UPDATE_TIMEOUT:
    case UPDATE_FAILED:
    case UPDATE_BAD_STATE:
#ifdef USE_RESPEAKER_XVF3800_STATE_CALLBACK
      this->state_callback_.call(DFU_ERROR, this->bytes_written_ * 100.0f / this->firmware_bin_length_,
                                 this->dfu_update_status_);
#endif
      this->mark_failed();
      break;

    default:
      // Normal operation - no additional logic needed here
      // Mute state is handled by the MuteSwitch component using GPO methods
      break;
  }
}

uint8_t RespeakerXVF3800::read_vnr() {
  if (this->off_bus_) return 0;

  const uint8_t vnr_req[] = {CONFIGURATION_SERVICER_RESID,
                             CONFIGURATION_SERVICER_RESID_VNR_VALUE | CONFIGURATION_COMMAND_READ_BIT, 2};
  uint8_t vnr_resp[2];

  auto error_code = this->write(vnr_req, sizeof(vnr_req));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "Request status failed");
    return 0;
  }
  error_code = this->read(vnr_resp, sizeof(vnr_resp));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "Failed to read VNR");
    return 0;
  }
  return vnr_resp[1];
}

void RespeakerXVF3800::start_dfu_update() {
  if (this->firmware_bin_ == nullptr || !this->firmware_bin_length_) {
    ESP_LOGE(TAG, "Firmware invalid");
    return;
  }

  ESP_LOGI(TAG, "Starting update from %u.%u.%u...", this->firmware_version_major_, this->firmware_version_minor_,
           this->firmware_version_patch_);
#ifdef USE_RESPEAKER_XVF3800_STATE_CALLBACK
  this->state_callback_.call(DFU_START, 0, UPDATE_OK);
#endif

  if (!this->dfu_set_alternate_()) {
    ESP_LOGE(TAG, "Set alternate request failed");
    this->dfu_update_status_ = UPDATE_COMMUNICATION_ERROR;
    return;
  }

  this->bytes_written_ = 0;
  this->last_progress_ = 0;
  this->last_ready_ = millis();
  this->update_start_time_ = millis();
  this->dfu_update_status_ = this->dfu_update_send_block_();
}

RespeakerXVF3800UpdaterStatus RespeakerXVF3800::dfu_update_send_block_() {
  i2c::ErrorCode error_code = i2c::NO_ERROR;
  uint8_t dfu_dnload_req[MAX_XFER + 6] = {240, 1, 130,  // resid, cmd_id, payload length,
                                          0, 0};        // additional payload length (set below)
                                                        // followed by payload data with null terminator
  if (millis() > this->last_ready_ + DFU_TIMEOUT_MS) {
    if (this->flashing_usb_ && this->bytes_written_ >= this->firmware_bin_length_ &&
        this->dfu_update_status_ != UPDATE_VERIFY_NEW_VERSION) {
      // Ctrlable: every block is in and the XMOS stopped answering -- it booted
      // the USB image on its own, which has no I2C (2026-10-20: this path timed
      // out and marked the component failed while the board was already on
      // USB). Judge it by absence, below.
      ESP_LOGI(TAG, "XMOS left the bus after the last block; checking it is on USB");
      this->last_progress_ = millis();
      this->last_ready_ = millis();
      return UPDATE_VERIFY_NEW_VERSION;
    }
    ESP_LOGE(TAG, "DFU timed out");
    return UPDATE_TIMEOUT;
  }

  if (this->bytes_written_ < this->firmware_bin_length_) {
    if (!this->dfu_check_if_ready_()) {
      return UPDATE_IN_PROGRESS;
    }

    // read a maximum of MAX_XFER bytes into buffer (real read size is returned)
    auto bufsize = this->load_buf_(&dfu_dnload_req[5], MAX_XFER, this->bytes_written_);
    ESP_LOGVV(TAG, "size = %u, bytes written = %u, bufsize = %u", this->firmware_bin_length_, this->bytes_written_,
              bufsize);

    if (bufsize > 0 && bufsize <= MAX_XFER) {
      // write bytes to XMOS
      dfu_dnload_req[3] = (uint8_t) bufsize;
      error_code = this->write(dfu_dnload_req, sizeof(dfu_dnload_req) - 1);
      if (error_code != i2c::ERROR_OK) {
        ESP_LOGE(TAG, "DFU download request failed");
        return UPDATE_COMMUNICATION_ERROR;
      }
      this->bytes_written_ += bufsize;
    }

    uint32_t now = millis();
    if ((now - this->last_progress_ > 1000) or (this->bytes_written_ == this->firmware_bin_length_)) {
      this->last_progress_ = now;
      float percentage = this->bytes_written_ * 100.0f / this->firmware_bin_length_;
      ESP_LOGD(TAG, "Progress: %0.1f%%", percentage);
      if (this->flashing_usb_)
        this->usb_status_ = "writing " + to_string((int) percentage) + "%";
#ifdef USE_RESPEAKER_XVF3800_STATE_CALLBACK
      this->state_callback_.call(DFU_IN_PROGRESS, percentage, UPDATE_IN_PROGRESS);
#endif
    }
    return UPDATE_IN_PROGRESS;
  } else {  // writing the main payload is done; work out what to do next
    switch (this->dfu_update_status_) {
      case UPDATE_IN_PROGRESS:
        if (!this->dfu_check_if_ready_()) {
          return UPDATE_IN_PROGRESS;
        }
        memset(&dfu_dnload_req[3], 0, MAX_XFER + 2);
        // send empty download request to conclude DFU download
        error_code = this->write(dfu_dnload_req, sizeof(dfu_dnload_req) - 1);
        if (error_code != i2c::ERROR_OK) {
          if (this->flashing_usb_) {
            this->last_progress_ = millis();
            this->last_ready_ = millis();
            return UPDATE_VERIFY_NEW_VERSION;  // judged by absence
          }
          ESP_LOGE(TAG, "Final DFU download request failed");
          return UPDATE_COMMUNICATION_ERROR;
        }
        return UPDATE_REBOOT_PENDING;

      case UPDATE_REBOOT_PENDING:
        if (!this->dfu_check_if_ready_()) {
          return UPDATE_REBOOT_PENDING;
        }
        ESP_LOGI(TAG, "Done in %.0f seconds -- rebooting XMOS SoC...",
                 float(millis() - this->update_start_time_) / 1000);
        if (!this->dfu_reboot_() && !this->flashing_usb_) {
          return UPDATE_COMMUNICATION_ERROR;
        }
        this->last_progress_ = millis();
        return UPDATE_VERIFY_NEW_VERSION;

      case UPDATE_VERIFY_NEW_VERSION:
        if (this->flashing_usb_) {
          // The USB firmware has no I2C control, so success is the XMOS
          // LEAVING the bus. Still answering after 8 s means it booted an I2S
          // image instead (a rejected upload), which is a failure.
          if (millis() < this->last_progress_ + 8000)
            return UPDATE_VERIFY_NEW_VERSION;
          this->firmware_bin_ = this->main_bin_;
          this->firmware_bin_length_ = this->main_len_;
          this->flashing_usb_ = false;
          if (this->xmos_present()) {
            ESP_LOGE(TAG, "USB image written but the XMOS still answers on I2C -- not on USB firmware");
            this->usb_status_ = "write failed (XMOS still on I2C)";
            this->off_bus_ = false;
            return UPDATE_FAILED;
          }
          ESP_LOGI(TAG, "XMOS is on its USB firmware now (off the I2C bus)");
          this->usb_status_ = "on USB firmware";
          this->off_bus_ = true;
          heap_caps_free(this->usb_bin_);
          this->usb_bin_ = nullptr;
#ifdef USE_RESPEAKER_XVF3800_STATE_CALLBACK
          this->state_callback_.call(DFU_COMPLETE, 100.0f, UPDATE_OK);
#endif
          return UPDATE_OK;
        }
        if (millis() > this->last_progress_ + 500) {
          this->last_progress_ = millis();
          if (!this->dfu_get_version_()) {
            return UPDATE_VERIFY_NEW_VERSION;
          }
        } else {
          return UPDATE_VERIFY_NEW_VERSION;
        }
        if (!this->versions_match_()) {
          ESP_LOGE(TAG, "Update failed");
          return UPDATE_FAILED;
        }
        ESP_LOGI(TAG, "Update complete");
#ifdef USE_RESPEAKER_XVF3800_STATE_CALLBACK
        this->state_callback_.call(DFU_COMPLETE, 100.0f, UPDATE_OK);
#endif
        return UPDATE_OK;

      default:
        ESP_LOGW(TAG, "Unknown state");
        return UPDATE_BAD_STATE;
    }
  }
  return UPDATE_BAD_STATE;
}

void RespeakerXVF3800::start_usb_update() {
  if (!this->has_usb_firmware()) {
    ESP_LOGE(TAG, "No USB image source (usb_firmware: not configured)");
    this->usb_status_ = "not configured";
    return;
  }
  if (this->is_updating() || this->usb_fetch_state_ == 1) {
    ESP_LOGW(TAG, "An XMOS update is already running");
    return;
  }
  this->usb_status_ = "downloading";
  this->usb_fetch_state_ = 1;
  // Off the main loop: a ~1 MB download would stall it for seconds.
  xTaskCreatePinnedToCore(&RespeakerXVF3800::usb_fetch_task_, "xvf_usb_fetch", 6144, this, 2, nullptr, 0);
}

void RespeakerXVF3800::usb_fetch_task_(void *arg) {
  auto *self = static_cast<RespeakerXVF3800 *>(arg);
  bool ok = false;
  esp_http_client_config_t cfg{};
  cfg.url = self->usb_url_.c_str();
  cfg.timeout_ms = 15000;
  esp_http_client_handle_t c = esp_http_client_init(&cfg);
  if (c != nullptr && esp_http_client_open(c, 0) == ESP_OK) {
    int64_t len = esp_http_client_fetch_headers(c);
    int status = esp_http_client_get_status_code(c);
    if (status == 200 && len > 0 && len < 2 * 1024 * 1024) {
      if (self->usb_bin_ != nullptr)
        heap_caps_free(self->usb_bin_);
      self->usb_bin_ = static_cast<uint8_t *>(heap_caps_malloc(len, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
      uint32_t got = 0;
      while (self->usb_bin_ != nullptr && got < (uint32_t) len) {
        int n = esp_http_client_read(c, reinterpret_cast<char *>(self->usb_bin_) + got, len - got);
        if (n <= 0)
          break;
        got += n;
      }
      if (self->usb_bin_ != nullptr && got == (uint32_t) len) {
        md5::MD5Digest md;
        md.init();
        md.add(self->usb_bin_, got);
        md.calculate();
        char hex[33];
        md.get_hex(hex);
        hex[32] = 0;
        if (self->usb_md5_ == hex) {
          self->usb_len_ = got;
          ok = true;
        } else {
          ESP_LOGE(TAG, "USB image md5 %s, expected %s -- not writing it", hex, self->usb_md5_.c_str());
          self->usb_status_ = "md5 mismatch";
        }
      } else {
        ESP_LOGE(TAG, "USB image download short: %u of %lld bytes", got, len);
        self->usb_status_ = "download failed";
      }
    } else {
      ESP_LOGE(TAG, "USB image fetch: HTTP %d, length %lld", status, len);
      self->usb_status_ = "download failed (HTTP " + to_string(status) + ")";
    }
  } else {
    ESP_LOGE(TAG, "USB image fetch: could not connect to %s", self->usb_url_.c_str());
    self->usb_status_ = "download failed (no connection)";
  }
  if (c != nullptr) {
    esp_http_client_close(c);
    esp_http_client_cleanup(c);
  }
  if (!ok && self->usb_bin_ != nullptr) {
    heap_caps_free(self->usb_bin_);
    self->usb_bin_ = nullptr;
  }
  self->usb_fetch_state_ = ok ? 2 : 3;
  vTaskDelete(nullptr);
}

void RespeakerXVF3800::begin_usb_write_() {
  this->usb_status_ = "writing";
  // Nothing else talks to the XMOS from here on: an LED frame between DFU
  // blocks is not something to find out about mid-flash.
  this->off_bus_ = true;
  this->main_bin_ = this->firmware_bin_;
  this->main_len_ = this->firmware_bin_length_;
  this->firmware_bin_ = this->usb_bin_;
  this->firmware_bin_length_ = this->usb_len_;
  this->flashing_usb_ = true;
  ESP_LOGW(TAG, "Writing the USB image (%u bytes); the XMOS leaves the I2C bus when done", this->usb_len_);
  this->start_dfu_update();
}

bool RespeakerXVF3800::xmos_present() {
  uint8_t b;
  return this->read(&b, 1) == i2c::ERROR_OK;
}

uint32_t RespeakerXVF3800::load_buf_(uint8_t *buf, const uint8_t max_len, const uint32_t offset) {
  if (offset > this->firmware_bin_length_) {
    ESP_LOGE(TAG, "Invalid offset");
    return 0;
  }

  uint32_t buf_len = this->firmware_bin_length_ - offset;
  if (buf_len > max_len) {
    buf_len = max_len;
  }

  for (uint32_t i = 0; i < buf_len; i++) {
    buf[i] = this->firmware_bin_[offset + i];
  }
  return buf_len;
}

bool RespeakerXVF3800::version_read_() {
  return this->firmware_version_major_ || this->firmware_version_minor_ || this->firmware_version_patch_;
}

bool RespeakerXVF3800::versions_match_() {
  return this->firmware_bin_version_major_ == this->firmware_version_major_ &&
         this->firmware_bin_version_minor_ == this->firmware_version_minor_ &&
         this->firmware_bin_version_patch_ == this->firmware_version_patch_;
}

bool RespeakerXVF3800::dfu_get_status_() {
  const uint8_t status_req[] = {DFU_CONTROLLER_SERVICER_RESID,
                                DFU_CONTROLLER_SERVICER_RESID_DFU_GETSTATUS | DFU_COMMAND_READ_BIT, 6};
  uint8_t status_resp[6];

  auto error_code = this->write(status_req, sizeof(status_req));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "Request status failed");
    return false;
  }

  error_code = this->read(status_resp, sizeof(status_resp));
  if (error_code != i2c::ERROR_OK || status_resp[0] != CTRL_DONE) {
    ESP_LOGE(TAG, "Read status failed");
    return false;
  }
  this->status_last_read_ms_ = millis();
  this->dfu_status_next_req_delay_ = encode_uint24(status_resp[4], status_resp[3], status_resp[2]);
  this->dfu_state_ = status_resp[5];
  this->dfu_status_ = status_resp[1];
  ESP_LOGVV(TAG, "status_resp: %u %u - %ums", status_resp[1], status_resp[5], this->dfu_status_next_req_delay_);
  return true;
}

bool RespeakerXVF3800::dfu_get_version_() {
  const uint8_t version_req[] = {DFU_CONTROLLER_SERVICER_RESID,
                                 DFU_CONTROLLER_SERVICER_RESID_DFU_GETVERSION | DFU_COMMAND_READ_BIT, 4};
  uint8_t version_resp[4];

  auto error_code = this->write(version_req, sizeof(version_req));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGW(TAG, "Request version failed");
    return false;
  }

  error_code = this->read(version_resp, sizeof(version_resp));
  if (error_code != i2c::ERROR_OK || version_resp[0] != CTRL_DONE) {
    ESP_LOGW(TAG, "Read version failed");
    return false;
  }

  std::string version = str_sprintf("%u.%u.%u", version_resp[1], version_resp[2], version_resp[3]);
  ESP_LOGI(TAG, "DFU version: %s", version.c_str());
  this->firmware_version_major_ = version_resp[1];
  this->firmware_version_minor_ = version_resp[2];
  this->firmware_version_patch_ = version_resp[3];
  if (this->firmware_version_ != nullptr) {
    this->firmware_version_->publish_state(version);
  }

  return true;
}

bool RespeakerXVF3800::dfu_reboot_() {
  const uint8_t reboot_req[] = {DFU_CONTROLLER_SERVICER_RESID, DFU_CONTROLLER_SERVICER_RESID_DFU_REBOOT, 1, 0};

  auto error_code = this->write(reboot_req, sizeof(reboot_req));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "Reboot request failed");
    return false;
  }
  return true;
}

bool RespeakerXVF3800::dfu_set_alternate_() {
  const uint8_t setalternate_req[] = {DFU_CONTROLLER_SERVICER_RESID, DFU_CONTROLLER_SERVICER_RESID_DFU_SETALTERNATE, 1,
                                      DFU_INT_ALTERNATE_UPGRADE};  // resid, cmd_id, payload length, payload data

  auto error_code = this->write(setalternate_req, sizeof(setalternate_req));
  if (error_code != i2c::ERROR_OK) {
    ESP_LOGE(TAG, "SetAlternate request failed");
    return false;
  }
  return true;
}

bool RespeakerXVF3800::dfu_check_if_ready_() {
  if (millis() >= this->status_last_read_ms_ + this->dfu_status_next_req_delay_) {
    if (!this->dfu_get_status_()) {
      return false;
    }
    ESP_LOGVV(TAG, "DFU state: %u, status: %u, delay: %" PRIu32, this->dfu_state_, this->dfu_status_,
              this->dfu_status_next_req_delay_);

    if ((this->dfu_state_ == DFU_INT_DFU_IDLE) || (this->dfu_state_ == DFU_INT_DFU_DNLOAD_IDLE) ||
        (this->dfu_state_ == DFU_INT_DFU_MANIFEST_WAIT_RESET)) {
      this->last_ready_ = millis();
      return true;
    }
  }
  return false;
}

bool RespeakerXVF3800::read_gpo_values(uint8_t *buffer, uint8_t *status) {
  if (this->off_bus_) return false;

  const uint8_t request[] = {GPO_SERVICER_RESID, 
                            GPO_SERVICER_RESID_GPO_READ_VALUES | 0x80, 
                            GPO_GPO_READ_NUM_BYTES + 1};

  uint8_t data[6] = {0};
  i2c::ErrorCode err = this->write_read(request, sizeof(request), data, sizeof(data));
  
  if (err != i2c::ERROR_OK) {
    ESP_LOGW(TAG, "Failed to read GPO statuses, error=%d", (int)err);
    return false;
  }

  *status = data[0];
  for (uint8_t i = 0; i < GPO_GPO_READ_NUM_BYTES; i++) {
    buffer[i] = data[i + 1];
  }

  return true;
}

bool RespeakerXVF3800::read_mute_status() {
  if (this->off_bus_) return false;

  uint8_t gpo_values[5] = {0};
  uint8_t status = 0xFF;
  
  if (this->read_gpo_values(gpo_values, &status)) {
    ESP_LOGD(TAG, "GPO Status: %02X, GPO data: %02X %02X %02X %02X %02X", 
             status, gpo_values[0], gpo_values[1], gpo_values[2], gpo_values[3], gpo_values[4]);
    
    bool gpio30 = (gpo_values[1] & 0x01) != 0;
    ESP_LOGD(TAG, "GPIO30 (mute): %s", gpio30 ? "MUTED" : "UNMUTED");
    return gpio30;
  }
  return false;
}

void RespeakerXVF3800::write_mute_status(bool value) {
  if (this->off_bus_) return;

  uint8_t payload[] = {GPO_SERVICER_RESID, GPO_SERVICER_RESID_GPO_WRITE_VALUE, 2, 30, (uint8_t)(value ? 1 : 0)};
  
  ESP_LOGD(TAG, "Writing mute status %s to GPIO 30: [0x%02X, 0x%02X, 0x%02X, %d, %d]", 
           value ? "MUTE" : "UNMUTE", payload[0], payload[1], payload[2], payload[3], payload[4]);
  
  i2c::ErrorCode err = this->write(payload, sizeof(payload));

  if (err != i2c::ERROR_OK) {
    ESP_LOGW(TAG, "Error writing mute status to GPIO 30. Error code: %d", (int)err);
  }
}

bool RespeakerXVF3800::read_azimuth_radians_(float &out_radians, uint8_t beam_index) {
  if (this->off_bus_) return false;

  if (beam_index > 3) {
    ESP_LOGW(TAG, "read_azimuth_radians_: invalid beam index %u", beam_index);
    return false;
  }

  const uint8_t aec_req[] = {AEC_SERVICER_RESID,
                             AEC_AZIMUTH_VALUES_CMD | 0x80,
                             17};  // 16 bytes (4 floats) + 1 status byte

  uint8_t aec_resp[17];

  // Single attempt. The XMOS transport protocol can return CTRL_WAIT (1) when the
  // servicer is busy, and the host is expected to retry — but this runs in the
  // ESPHome main loop, so the 10 Hz beam poll is the retry mechanism. A blocking
  // retry loop here stalls every other component's loop().
  i2c::ErrorCode err = this->write_read(aec_req, sizeof(aec_req), aec_resp, sizeof(aec_resp));
  if (err != i2c::ERROR_OK) {
    ESP_LOGW(TAG, "Failed to read AEC azimuth values, error=%d", (int)err);
    return false;
  }

  uint8_t status = aec_resp[0];
  if (status == CTRL_DONE) {
    // 4 floats follow at bytes [1..16]: beam 1, beam 2, free-running, auto-select.
    const uint8_t offset = 1 + beam_index * sizeof(float);
    float radians;
    memcpy(&radians, &aec_resp[offset], sizeof(float));
    ESP_LOGD(TAG, "AEC azimuth (beam %u, raw radians): %f", beam_index, radians);
    out_radians = radians;
    // Cache only the auto-select beam. That is the slot lock_beam() wants, and
    // the pinned slots would otherwise feed the lock back its own value.
    if (beam_index == 3) {
      this->last_azimuth_rad_ = radians;
      this->last_azimuth_ms_ = millis();
    }
    return true;
  }

  if (status != CTRL_WAIT && status != SERVICER_COMMAND_RETRY) {
    ESP_LOGW(TAG, "AEC azimuth read returned unexpected status 0x%02X", status);
    return false;
  }

  // Servicer busy. Normal during silence (no source to localize → no fresh
  // azimuth), hence DEBUG not WARN. The next poll picks it up.
  ESP_LOGD(TAG, "AEC azimuth read busy (status 0x%02X, no fresh data)", status);
  return false;
}

int RespeakerXVF3800::read_led_beam_direction() {
  float radians;
  // When locked, read beam 1 (the pinned fixed beam) straight from the chip;
  // otherwise read the auto-select beam (the adaptive default).
  const uint8_t beam_index = this->beam_locked_ ? 0 : 3;
  if (!this->read_azimuth_radians_(radians, beam_index)) {
    return -1;
  }

  float degrees = radians * 180.0f / M_PI;

  // Map degrees to LED index (0-11). Each LED covers 30 degrees.
  int led_index = (int)roundf(degrees / 30.0f);
  if (led_index < 0) {
    led_index += 12;
  }
  led_index = led_index % 12;

  ESP_LOGD(TAG, "AEC azimuth: %.1f degrees -> LED %d", degrees, led_index);

  return led_index;
}

void RespeakerXVF3800::lock_beam() {
  if (this->off_bus_) return;

  // Prefer the value the 10 Hz beam poll already has. It is at most one poll
  // old, it is the direction the wake word came from, and it costs no bus time
  // on the wake-word path. Fall back to one read if the poll is off or stale.
  const uint32_t max_age_ms = 500;
  float radians;
  if (this->last_azimuth_ms_ != 0 && (millis() - this->last_azimuth_ms_) <= max_age_ms) {
    radians = this->last_azimuth_rad_;
  } else if (!this->read_azimuth_radians_(radians)) {
    // Expected when the beam poll is disabled, or when the DSP has no source to
    // localize yet. Beam lock is an opt-in enhancement, so a miss is not an error.
    ESP_LOGD(TAG, "lock_beam: no fresh azimuth (beam poll disabled or DSP busy); not locking");
    return;
  }

  // AEC_FIXEDBEAMSAZIMUTH_VALUES is 2 floats (radians): fixed beam 1, fixed beam 2.
  // We point both at the same direction so whichever beam is gated picks up the source.
  uint8_t payload[2 * sizeof(float)];
  memcpy(&payload[0], &radians, sizeof(float));
  memcpy(&payload[sizeof(float)], &radians, sizeof(float));
  this->xmos_write_bytes(AEC_SERVICER_RESID, AEC_FIXEDBEAMS_AZIMUTH_CMD, payload, sizeof(payload));

  // AEC_FIXEDBEAMSONOFF is int32 (little-endian on XS3).
  uint8_t on[4] = {0x01, 0x00, 0x00, 0x00};
  this->xmos_write_bytes(AEC_SERVICER_RESID, AEC_FIXEDBEAMS_ONOFF_CMD, on, sizeof(on));

  this->beam_locked_ = true;

  ESP_LOGI(TAG, "Beam locked at %.3f rad (%.1f deg)", radians, radians * 180.0f / (float)M_PI);
}

void RespeakerXVF3800::unlock_beam() {
  if (this->off_bus_) return;

  uint8_t off[4] = {0x00, 0x00, 0x00, 0x00};
  this->xmos_write_bytes(AEC_SERVICER_RESID, AEC_FIXEDBEAMS_ONOFF_CMD, off, sizeof(off));
  this->beam_locked_ = false;
  ESP_LOGI(TAG, "Beam lock released");
}

void RespeakerXVF3800::xmos_write_bytes(uint8_t resid, uint8_t cmd, const uint8_t *value, uint8_t write_byte_num) {
  if (this->off_bus_) return;

  uint8_t payload[3 + 255];
  payload[0] = resid;
  payload[1] = cmd;
  payload[2] = write_byte_num;

  if (write_byte_num > 0 && value != nullptr) {
    memcpy(&payload[3], value, write_byte_num);
  }

  i2c::ErrorCode err = this->write(payload, 3 + write_byte_num);
  
  if (err != i2c::ERROR_OK) {
    ESP_LOGW(TAG, "Error in xmos_write_bytes. resid=%d, cmd=%d, error=%d", resid, cmd, (int)err);
  }
}

void RespeakerXVF3800::set_led_ring(uint32_t *rgb_array) {
  if (this->off_bus_) return;

  // The YAML animation interval calls this 20 times a second whether the frame
  // changed or not. Skip the bus when it did not.
  if (this->led_frame_valid_ && memcmp(this->last_led_frame_, rgb_array, sizeof(this->last_led_frame_)) == 0) {
    return;
  }
  memcpy(this->last_led_frame_, rgb_array, sizeof(this->last_led_frame_));
  this->led_frame_valid_ = true;

  uint8_t payload[48];
  
  for (int i = 0; i < 12; i++) {
    uint32_t color = rgb_array[i];
    payload[i * 4 + 0] = (uint8_t)(color & 0xFF);
    payload[i * 4 + 1] = (uint8_t)((color >> 8) & 0xFF);
    payload[i * 4 + 2] = (uint8_t)((color >> 16) & 0xFF);
    payload[i * 4 + 3] = 0x00;
  }
  
  this->xmos_write_bytes(GPO_SERVICER_RESID, GPO_SERVICER_RESID_LED_RING_VALUE, payload, 48);
}

std::string RespeakerXVF3800::read_dfu_version() {
  if (this->off_bus_) return "USB firmware";

  uint8_t data[4] = {0};
  
  const uint8_t request[] = {0xF0, 0x58 | I2C_COMMAND_READ_BIT, 4};
  
  i2c::ErrorCode err = this->write(request, sizeof(request));
  if (err == i2c::ERROR_OK) {
    err = this->read(data, 4);
    if (err == i2c::ERROR_OK && data[0] == 0) {
      ESP_LOGI(TAG, "Version request successful: %u.%u.%u", data[1], data[2], data[3]);
      return str_sprintf("%u.%u.%u", data[1], data[2], data[3]);
    }
  }
  return "Unknown";
}

// =========================================================================
//   Child Component Implementations
// =========================================================================

// --- MuteSwitch Component ---
void MuteSwitch::setup() {
  ESP_LOGCONFIG(TAG, "Setting up Mute Switch...");
}

void MuteSwitch::dump_config() {
  LOG_SWITCH("", "Respeaker Mute Switch", this);
}

void MuteSwitch::update() {
  if (this->parent_ == nullptr) {
    ESP_LOGW(TAG, "MuteSwitch parent not set");
    return;
  }

  bool mute_state = this->parent_->read_mute_status();
  
  if (this->state != mute_state) {
    this->publish_state(mute_state);
  }
}

void MuteSwitch::write_state(bool state) {
  ESP_LOGD(TAG, "MuteSwitch::write_state called with state: %s", state ? "ON" : "OFF");
  ESP_LOGD(TAG, "Parent pointer: %p", this->parent_);
  
  if (this->parent_ == nullptr) {
    ESP_LOGE(TAG, "MuteSwitch parent not set - cannot write mute status");
    return;
  }
  
  this->parent_->write_mute_status(state);
  this->publish_state(state);
}

// --- DFUVersionTextSensor Component ---
void DFUVersionTextSensor::setup() {
  ESP_LOGCONFIG(TAG, "Setting up DFU Version Text Sensor...");
}

void DFUVersionTextSensor::dump_config() {
  LOG_TEXT_SENSOR("", "Respeaker DFU Version", this);
}

void DFUVersionTextSensor::update() {
  if (this->parent_ == nullptr) {
    ESP_LOGW(TAG, "DFUVersionTextSensor parent not set");
    return;
  }
  
  std::string version = this->parent_->read_dfu_version();
  if (this->get_raw_state() != version) {
    this->publish_state(version);
  }
}

// --- LEDBeamSensor Component ---
void LEDBeamSensor::setup() {
  ESP_LOGCONFIG(TAG, "Setting up LED Beam Sensor...");
}

void LEDBeamSensor::dump_config() {
  LOG_SENSOR("", "Respeaker LED Beam Direction", this);
}

void LEDBeamSensor::update() {
  if (this->parent_ == nullptr) {
    ESP_LOGW(TAG, "LEDBeamSensor parent not set");
    return;
  }
  
  int led_index = this->parent_->read_led_beam_direction();
  if (led_index >= 0 && led_index <= 11) {
    if (!this->has_state() || this->get_raw_state() != led_index) {
      this->publish_state(led_index);
    }
  // } else {
  //   ESP_LOGW(TAG, "Invalid LED beam direction: %d", led_index);
  }
}

}  // namespace respeaker_xvf3800
}  // namespace esphome
