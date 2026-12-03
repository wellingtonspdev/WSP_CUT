/* Zero-dependency Pipecat Protobuf + RTVI 2.4.0 WebSocket client for VICE CUT AI. */
(function (global) {
  "use strict";

  const te = new TextEncoder();
  const td = new TextDecoder();

  function writeVarint(out, val) {
    let v = val >>> 0;
    while (v >= 0x80) {
      out.push((v & 0x7f) | 0x80);
      v >>>= 7;
    }
    out.push(v);
  }

  function writeBytesField(out, fieldNum, bytes) {
    out.push((fieldNum << 3) | 2);
    writeVarint(out, bytes.length);
    for (let i = 0; i < bytes.length; i++) out.push(bytes[i]);
  }

  function writeUintField(out, fieldNum, val) {
    out.push((fieldNum << 3) | 0);
    writeVarint(out, val);
  }

  function encodeAudioFrame(pcmArrayBuffer, sampleRate = 16000, numChannels = 1) {
    const audio = new Uint8Array(pcmArrayBuffer);
    const inner = [];
    writeBytesField(inner, 3, audio);
    writeUintField(inner, 4, sampleRate);
    writeUintField(inner, 5, numChannels);
    const frame = [];
    writeBytesField(frame, 2, new Uint8Array(inner));
    return new Uint8Array(frame).buffer;
  }

  function encodeMessageFrame(obj) {
    const jsonBytes = te.encode(JSON.stringify(obj));
    const inner = [];
    writeBytesField(inner, 1, jsonBytes);
    const frame = [];
    writeBytesField(frame, 4, new Uint8Array(inner));
    return new Uint8Array(frame).buffer;
  }

  function readVarint(u8, pos) {
    let val = 0;
    let shift = 0;
    while (pos < u8.length) {
      const b = u8[pos++];
      val += (b & 0x7f) * (2 ** shift);
      if (!(b & 0x80)) return [val, pos];
      shift += 7;
    }
    return [val, pos];
  }

  function skipField(u8, pos, wireType) {
    if (wireType === 0) {
      const [, next] = readVarint(u8, pos);
      return next;
    }
    if (wireType === 1) return pos + 8;
    if (wireType === 2) {
      const [len, start] = readVarint(u8, pos);
      return start + len;
    }
    if (wireType === 5) return pos + 4;
    return u8.length;
  }

  function parseAudioRaw(u8) {
    let pos = 0;
    let audio = null;
    let sampleRate = 24000;
    let numChannels = 1;
    while (pos < u8.length) {
      const [tag, afterTag] = readVarint(u8, pos);
      pos = afterTag;
      const fn = tag >>> 3;
      const wt = tag & 7;
      if (fn === 3 && wt === 2) {
        const [len, start] = readVarint(u8, pos);
        audio = u8.slice(start, start + len);
        pos = start + len;
      } else if (fn === 4 && wt === 0) {
        [sampleRate, pos] = readVarint(u8, pos);
      } else if (fn === 5 && wt === 0) {
        [numChannels, pos] = readVarint(u8, pos);
      } else {
        pos = skipField(u8, pos, wt);
      }
    }
    return { audio, sampleRate, numChannels };
  }

  function parseMessageFrame(u8) {
    let pos = 0;
    while (pos < u8.length) {
      const [tag, afterTag] = readVarint(u8, pos);
      pos = afterTag;
      const fn = tag >>> 3;
      const wt = tag & 7;
      if (fn === 1 && wt === 2) {
        const [len, start] = readVarint(u8, pos);
        const txt = td.decode(u8.subarray(start, start + len));
        try {
          return JSON.parse(txt);
        } catch {
          return null;
        }
      }
      pos = skipField(u8, pos, wt);
    }
    return null;
  }

  function decodeFrame(buf) {
    const u8 = new Uint8Array(buf);
    let pos = 0;
    while (pos < u8.length) {
      const [tag, afterTag] = readVarint(u8, pos);
      pos = afterTag;
      const fn = tag >>> 3;
      const wt = tag & 7;
      if (wt === 2) {
        const [len, start] = readVarint(u8, pos);
        const slice = u8.subarray(start, start + len);
        pos = start + len;
        if (fn === 2) {
          const a = parseAudioRaw(slice);
          return a.audio ? { kind: "audio", ...a } : null;
        }
        if (fn === 4) {
          const msg = parseMessageFrame(slice);
          return msg ? { kind: "message", msg } : null;
        }
        if (fn === 5) {
          return { kind: "interruption" };
        }
      } else {
        pos = skipField(u8, pos, wt);
      }
    }
    return null;
  }

  class ViceVoiceClient {
    constructor(handlers = {}) {
      this.h = handlers;
      this.ws = null;
      this.ac = null;
      this.stream = null;
      this.micNode = null;
      this.playNode = null;
      this.connected = false;
      this.ready = false;
      this.muted = false;
      this.ttsEnabled = true;
      this.closing = false;
      this.reconnects = 0;
      this.msgSeq = 0;
      this.pendingCards = null;
    }

    _nextId() {
      this.msgSeq += 1;
      return "vc_" + Date.now().toString(36) + "_" + this.msgSeq;
    }

    async connect() {
      this.closing = false;
      if (!window.isSecureContext) {
        throw new Error("Microfone exige HTTPS (túnel) ou http://127.0.0.1");
      }
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Navegador não suporta captura de áudio.");
      }

      // Create & resume AudioContext synchronously inside user gesture
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!this.ac) {
        this.ac = new AC();
      }
      if (this.ac.state === "suspended") {
        await this.ac.resume();
      }
      await this.ac.audioWorklet.addModule("/assets/voice-worklet.js");

      // Request mic permission before opening WebSocket
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });

      const sessResp = await fetch("/api/voice/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const sessData = await sessResp.json().catch(() => ({}));
      if (!sessResp.ok || !sessData.enabled || !sessData.ticket) {
        this._cleanupAudio();
        const err = new Error(sessData.detail || "Serviço de voz Pipecat indisponível.");
        err.fallback = true;
        err.status = sessResp.status;
        throw err;
      }

      await this._openSocket(sessData.ws_url, sessData.ticket);
    }

    _openSocket(wsPath, ticket) {
      return new Promise((resolve, reject) => {
        const proto = location.protocol === "https:" ? "wss:" : "ws:";
        const url = `${proto}//${location.host}${wsPath}?ticket=${encodeURIComponent(ticket)}`;
        const ws = new WebSocket(url);
        ws.binaryType = "arraybuffer";
        this.ws = ws;
        let settled = false;

        ws.onopen = () => {
          this.connected = true;
          this.reconnects = 0;
          this._setupAudioGraph();
          this._sendRtvi("client-ready", {
            version: "2.4.0",
            about: { library: "vicecut-rtvi-web", library_version: "1.0.0", platform: "browser" },
          });
          this.h.onState?.("connecting");
          settled = true;
          resolve();
        };

        ws.onmessage = (ev) => {
          if (ev.data instanceof ArrayBuffer) {
            const parsed = decodeFrame(ev.data);
            if (!parsed) return;
            if (parsed.kind === "audio") {
              if (this.ttsEnabled && this.playNode) {
                const copy = parsed.audio.buffer.slice(parsed.audio.byteOffset, parsed.audio.byteOffset + parsed.audio.byteLength);
                this.playNode.port.postMessage({ cmd: "push", pcm: copy, sampleRate: parsed.sampleRate }, [copy]);
              }
            } else if (parsed.kind === "interruption") {
              this.flushPlayback();
            } else if (parsed.kind === "message") {
              this._handleRtvi(parsed.msg);
            }
          } else if (typeof ev.data === "string") {
            try {
              this._handleRtvi(JSON.parse(ev.data));
            } catch {}
          }
        };

        ws.onerror = () => {
          if (!settled) {
            settled = true;
            reject(new Error("Falha ao conectar WebSocket de voz."));
          }
        };

        ws.onclose = (ev) => {
          const wasConnected = this.connected;
          this.connected = false;
          this.ready = false;
          if (!this.closing && wasConnected && ev.code !== 1008 && this.reconnects < 3) {
            this.reconnects += 1;
            const delay = 1000 * (2 ** (this.reconnects - 1));
            this.h.onState?.("reconnecting");
            setTimeout(() => this._reconnect(), delay);
          } else {
            this._cleanupAudio();
            this.h.onDisconnected?.(ev.reason || "");
          }
        };
      });
    }

    async _reconnect() {
      if (this.closing) return;
      try {
        const r = await fetch("/api/voice/session", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        const d = await r.json().catch(() => ({}));
        if (!r.ok || !d.enabled || !d.ticket) throw new Error(d.detail || "Falha ao reconectar");
        await this._openSocket(d.ws_url, d.ticket);
      } catch (err) {
        if (!this.closing && this.reconnects < 3) {
          this.reconnects += 1;
          const delay = 1000 * (2 ** (this.reconnects - 1));
          this.h.onState?.("reconnecting");
          setTimeout(() => this._reconnect(), delay);
          return;
        }
        this._cleanupAudio();
        this.h.onDisconnected?.(err.message || "Conexão perdida");
      }
    }

    _setupAudioGraph() {
      if (!this.ac || !this.stream) return;
      if (!this.micNode) {
        const src = this.ac.createMediaStreamSource(this.stream);
        const mic = new AudioWorkletNode(this.ac, "vicecut-mic-capture");
        const silentGain = this.ac.createGain();
        silentGain.gain.value = 0;
        mic.port.onmessage = (ev) => {
          const d = ev.data;
          if (!d) return;
          if (d.type === "rms") {
            this.h.onLevel?.("user", d.rms);
          } else if (d.type === "audio") {
            this.h.onLevel?.("user", d.rms);
            if (this.ws && this.ws.readyState === WebSocket.OPEN && this.ready && !this.muted) {
              this.ws.send(encodeAudioFrame(d.pcm, 16000, 1));
            }
          }
        };
        src.connect(mic);
        mic.connect(silentGain);
        silentGain.connect(this.ac.destination);
        this.micNode = mic;
        this._srcNode = src;
        this._silentGain = silentGain;
      }
      if (!this.playNode) {
        const player = new AudioWorkletNode(this.ac, "vicecut-pcm-player");
        player.port.onmessage = (ev) => {
          if (ev.data?.type === "bot_rms") {
            this.h.onLevel?.("bot", ev.data.rms);
          }
        };
        player.connect(this.ac.destination);
        this.playNode = player;
      }
    }

    _sendRtvi(type, data) {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
      const msg = { label: "rtvi-ai", type, id: this._nextId(), data: data || {} };
      this.ws.send(encodeMessageFrame(msg));
      return true;
    }

    _handleRtvi(msg) {
      if (!msg || msg.label !== "rtvi-ai") return;
      const d = msg.data || {};
      switch (msg.type) {
        case "bot-ready":
          this.ready = true;
          this.h.onState?.("listening");
          this.h.onReady?.(d);
          break;
        case "vad-user-started-speaking":
        case "user-started-speaking":
          this.h.onState?.("listening");
          break;
        case "user-stopped-speaking":
          this.h.onState?.("thinking");
          break;
        case "bot-llm-started":
        case "llm-function-call-started":
          this.h.onState?.("thinking");
          break;
        case "bot-started-speaking":
          this.h.onState?.("speaking");
          break;
        case "bot-stopped-speaking":
          this.h.onBotTurnEnd?.();
          this.h.onState?.("listening");
          break;
        case "bot-interrupted":
          this.flushPlayback();
          this.h.onBotTurnEnd?.();
          this.h.onState?.("listening");
          break;
        case "user-input":
        case "user-transcription":
          if (d.final !== false && (d.text || "").trim()) {
            this.h.onBotTurnEnd?.();
            this.h.onUserText?.(d.text.trim());
          }
          break;
        case "bot-output":
          if ((d.text || "").trim() && (d.spoken_status === "new" || !d.spoken_status)) {
            const txt = d.text.trim();
            const isWaitHint = /^um momento,\s*consultando/i.test(txt);
            const cards = isWaitHint ? null : this.pendingCards;
            if (cards) this.pendingCards = null;
            this.h.onBotText?.(txt, cards, { transient: isWaitHint });
          }
          break;
        case "bot-transcription":
        case "bot-llm-text":
          break;
        case "server-message":
          if (d.kind === "cards" && Array.isArray(d.cards)) {
            this.pendingCards = d.cards;
          } else if (d.kind === "pending_confirmation" && d.confirm_id) {
            this.h.onConfirmation?.(d);
          } else if (d.kind === "confirmation_resolved" && d.confirm_id) {
            this.h.onConfirmationResolved?.(d);
          } else if (d.kind === "status" && d.message) {
            this.h.onState?.("thinking", d.message);
          } else if (d.kind === "idle_warning" && d.message) {
            this.h.onSystemNote?.(d.message);
          }
          break;
        case "error":
          if (d.fatal !== false) {
            this.h.onError?.(d.error || "Erro no assistente");
          } else {
            console.debug("[ViceVoice non-fatal]", d.error);
          }
          break;
      }
    }

    sendText(text) {
      return this._sendRtvi("send-text", {
        content: String(text || "").trim(),
        options: { run_immediately: true, audio_response: true },
      });
    }

    setMuted(muted) {
      this.muted = !!muted;
      this.micNode?.port.postMessage({ cmd: "mute", value: this.muted });
    }

    setTtsEnabled(enabled) {
      this.ttsEnabled = !!enabled;
      if (!this.ttsEnabled) this.flushPlayback();
    }

    flushPlayback() {
      this.playNode?.port.postMessage({ cmd: "flush" });
    }

    _cleanupAudio() {
      try { this.micNode?.disconnect(); } catch {}
      try { this._srcNode?.disconnect(); } catch {}
      try { this._silentGain?.disconnect(); } catch {}
      try { this.playNode?.disconnect(); } catch {}
      this.micNode = null;
      this._srcNode = null;
      this._silentGain = null;
      this.playNode = null;
      try { this.stream?.getTracks().forEach((t) => t.stop()); } catch {}
      this.stream = null;
      try { this.ac?.close(); } catch {}
      this.ac = null;
    }

    disconnect() {
      this.closing = true;
      this.ready = false;
      this.connected = false;
      this.flushPlayback();
      try {
        if (this.ws && this.ws.readyState === WebSocket.OPEN) {
          this._sendRtvi("disconnect-bot", {});
          this.ws.close(1000, "User stopped");
        }
      } catch {}
      this.ws = null;
      this._cleanupAudio();
    }
  }

  global.ViceVoiceClient = ViceVoiceClient;
})(window);
