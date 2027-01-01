#pragma once
// OSDP control-panel loop over an ESP32 UART + RS-485 transceiver
// (bench-tested hardware: a MAX3485 module - 3.3 V, so it wires straight to
// the ESP32; its DE and /RE are tied together on the "EN" pin, which this
// class drives).
//
// Non-blocking: call service() as often as possible. It sends one command,
// waits up to replyTimeoutMs for the answer, then moves on - one exchange
// in flight at a time, as OSDP requires. With nothing queued it sends
// osdp_POLL every pollIntervalMs, which is how card reads and keypresses
// come back (as the POLL's reply).
//
// Direction control (DE): by default the UART drives it in hardware
// (UART_MODE_RS485_HALF_DUPLEX, the RTS signal on dePin), which releases
// the bus the instant the last stop bit leaves. manualDirection = true
// drives it with digitalWrite instead, as a fallback if the hardware mode
// misbehaves on a given board.

#include <Arduino.h>
#include <functional>
#include "osdp.h"

class OsdpControlPanel {
public:
  struct Config {
    HardwareSerial* port = &Serial2;
    int rxPin = -1;
    int txPin = -1;
    int dePin = -1;          // -1 only for a transceiver that switches direction itself
    bool manualDirection = false;
    uint32_t baud = 9600;
    uint8_t address = 0;
    uint32_t pollIntervalMs = 100;
    uint32_t replyTimeoutMs = 200;  // OSDP's limit for a PD to start replying
    uint32_t offlineAfterMs = 8000; // OSDP's standard PD-offline time
  };

  struct Stats {
    uint32_t sent = 0, replies = 0, timeouts = 0, badCheck = 0, badLength = 0, wrongSeq = 0, naks = 0, otherAddress = 0;
  };

  // Every valid reply addressed to us, after the loop has handled sequencing.
  std::function<void(const osdp::Packet&)> onReply;
  // online <-> offline transitions.
  std::function<void(bool online)> onOnlineChange;

  void begin(const Config& cfg) {
    _cfg = cfg;
    openPort();
    restartSession();
  }

  // Change line speed or address on the fly (used by the probe's scan).
  void reconfigure(uint32_t baud, uint8_t address) {
    _cfg.baud = baud;
    _cfg.address = address;
    _cfg.port->updateBaudRate(baud);
    restartSession();
  }

  // Queue a command to go out ahead of the next POLL. Returns false when
  // the queue is full.
  bool queueCommand(uint8_t cmd, const uint8_t* data = nullptr, size_t len = 0) {
    if (_qCount >= QUEUE_SIZE || len > sizeof(_queue[0].data)) return false;
    Queued& q = _queue[(_qHead + _qCount) % QUEUE_SIZE];
    q.cmd = cmd;
    q.len = len;
    if (len) memcpy(q.data, data, len);
    _qCount++;
    return true;
  }

  void service() {
    uint32_t now = millis();

    if (_awaiting) {
      while (_cfg.port->available()) {
        osdp::Parser::Result r = _parser.feed((uint8_t)_cfg.port->read());
        if (r == osdp::Parser::BAD_CHECK) _stats.badCheck++;
        else if (r == osdp::Parser::BAD_LENGTH) _stats.badLength++;
        else if (r == osdp::Parser::PACKET) {
          const osdp::Packet& p = _parser.packet();
          // Our own transmission echoed back (a transceiver with /RE not
          // tied to DE) is a command, not a reply - ignore it.
          if (!p.isReply()) continue;
          if (p.pdAddress() != _cfg.address && _cfg.address != osdp::ADDR_BROADCAST) {
            _stats.otherAddress++;
            continue;
          }
          handleReply(p, now);
          return;
        }
      }
      if (now - _sentAt >= _cfg.replyTimeoutMs) {
        _awaiting = false;
        _stats.timeouts++;
        // Same command, same sequence number on retry; after a few misses
        // start over from sequence 0, which also resets the reader's side.
        if (++_retries >= 3) {
          _retries = 0;
          _sqn = 0;
        }
        _lastAttemptAt = now;
      }
    } else if (now - _lastAttemptAt >= _cfg.pollIntervalMs) {
      sendNext(now);
    }

    bool online = _everReplied && (now - _lastReplyAt < _cfg.offlineAfterMs);
    if (online != _online) {
      _online = online;
      if (onOnlineChange) onOnlineChange(online);
    }
  }

  bool online() const { return _online; }
  const Stats& stats() const { return _stats; }
  const Config& config() const { return _cfg; }
  uint32_t lastReplyAgeMs() const { return _everReplied ? millis() - _lastReplyAt : UINT32_MAX; }

private:
  static constexpr size_t QUEUE_SIZE = 6;
  struct Queued {
    uint8_t cmd;
    uint8_t data[32];
    size_t len;
  };

  void openPort() {
    _cfg.port->end();
    _cfg.port->setRxBufferSize(1024);
    _cfg.port->begin(_cfg.baud, SERIAL_8N1, _cfg.rxPin, _cfg.txPin);
    if (_cfg.dePin >= 0) {
      if (_cfg.manualDirection) {
        pinMode(_cfg.dePin, OUTPUT);
        digitalWrite(_cfg.dePin, LOW);  // receive
      } else {
        _cfg.port->setPins(_cfg.rxPin, _cfg.txPin, -1, _cfg.dePin);
        if (!_cfg.port->setMode(UART_MODE_RS485_HALF_DUPLEX)) {
          Serial.println("[osdp] hardware RS-485 mode refused - falling back to manual DE");
          _cfg.manualDirection = true;
          pinMode(_cfg.dePin, OUTPUT);
          digitalWrite(_cfg.dePin, LOW);
        }
      }
    }
  }

  void restartSession() {
    _awaiting = false;
    _sqn = 0;
    _retries = 0;
    _parser.reset();
    _lastAttemptAt = 0;
    _qHead = _qCount = 0;  // commands meant for the old line settings
  }

  void sendNext(uint32_t now) {
    uint8_t cmd = osdp::CMD_POLL;
    const uint8_t* data = nullptr;
    size_t len = 0;
    if (_qCount) {
      const Queued& q = _queue[_qHead];
      cmd = q.cmd;
      data = q.data;
      len = q.len;
    }
    uint8_t pkt[64];
    size_t n = osdp::buildCommand(pkt, sizeof(pkt), _cfg.address, _sqn, cmd, data, len);
    if (!n) {  // can't happen with the 32-byte queue limit; drop it
      if (_qCount) popQueue();
      return;
    }
    _sentCmd = cmd;
    _sentFromQueue = _qCount > 0;

    while (_cfg.port->available()) _cfg.port->read();  // stale bytes
    _parser.reset();

    bool manual = _cfg.dePin >= 0 && _cfg.manualDirection;
    if (manual) digitalWrite(_cfg.dePin, HIGH);
    _cfg.port->write(pkt, n);
    if (manual) {
      _cfg.port->flush();  // waits until the last bit is on the wire
      digitalWrite(_cfg.dePin, LOW);
    }
    _stats.sent++;
    _awaiting = true;
    _sentAt = millis();
    (void)now;
  }

  void popQueue() {
    _qHead = (_qHead + 1) % QUEUE_SIZE;
    _qCount--;
  }

  void handleReply(const osdp::Packet& p, uint32_t now) {
    _awaiting = false;
    _lastAttemptAt = now;

    if (p.sqn != _sqn) {
      // Not the answer to what we just sent; resend it.
      _stats.wrongSeq++;
      return;
    }

    _stats.replies++;
    _retries = 0;
    _everReplied = true;
    _lastReplyAt = now;

    if (p.code == osdp::REPLY_BUSY) {
      // The reader wants the same command again, same sequence number.
      if (onReply) onReply(p);
      return;
    }
    if (p.code == osdp::REPLY_NAK) {
      _stats.naks++;
      uint8_t reason = p.dataLen ? p.data[0] : 0;
      if (reason == 0x04) {
        // Sequence out of step: start over from 0.
        _sqn = 0;
        if (onReply) onReply(p);
        return;
      }
    }

    // The exchange is complete: advance the sequence, drop the command.
    _sqn = osdp::nextSqn(_sqn);
    if (_sentFromQueue && _qCount) popQueue();
    if (onReply) onReply(p);
  }

  Config _cfg;
  Stats _stats;
  osdp::Parser _parser;
  Queued _queue[QUEUE_SIZE];
  size_t _qHead = 0, _qCount = 0;
  uint8_t _sqn = 0;
  uint8_t _retries = 0;
  uint8_t _sentCmd = 0;
  bool _sentFromQueue = false;
  bool _awaiting = false;
  bool _everReplied = false;
  bool _online = false;
  uint32_t _sentAt = 0, _lastAttemptAt = 0, _lastReplyAt = 0;
};
