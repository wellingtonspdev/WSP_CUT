/* AudioWorklet processors for full-duplex 16kHz mic capture and instant-flush playback. */

class ViceCutMicCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this._muted = false;
    this._chunkSamples = 320; // 20 ms @ 16 kHz
    this._buf = new Int16Array(this._chunkSamples);
    this._pos = 0;
    this._frac = 0;
    this._lastSample = 0;
    this._rmsAcc = 0;
    this._rmsN = 0;
    this.port.onmessage = (ev) => {
      if (ev.data && ev.data.cmd === "mute") {
        this._muted = !!ev.data.value;
      }
    };
  }

  process(inputs) {
    const ch = inputs && inputs[0] && inputs[0][0];
    if (!ch || !ch.length) return true;
    if (this._muted) {
      if (this._rmsN > 0) {
        this.port.postMessage({ type: "rms", rms: 0 });
        this._rmsAcc = 0;
        this._rmsN = 0;
      }
      return true;
    }

    const ratio = sampleRate / 16000;
    let i = 0;
    const n = ch.length;
    while (i < n) {
      const s = ch[i];
      this._rmsAcc += s * s;
      this._rmsN += 1;
      i += 1;
    }

    // Linear interpolation resampler from AudioContext.sampleRate -> 16000 Hz
    let srcPos = this._frac;
    while (srcPos < n) {
      const idx = Math.floor(srcPos);
      const t = srcPos - idx;
      const s0 = idx < 0 ? this._lastSample : ch[idx];
      const s1 = idx + 1 < n ? ch[idx + 1] : ch[n - 1];
      const sample = s0 + (s1 - s0) * t;
      const clamped = Math.max(-1, Math.min(1, sample));
      this._buf[this._pos++] = clamped < 0 ? clamped * 32768 : clamped * 32767;
      if (this._pos >= this._chunkSamples) {
        const out = this._buf.slice();
        const rms = this._rmsN ? Math.sqrt(this._rmsAcc / this._rmsN) : 0;
        this._rmsAcc = 0;
        this._rmsN = 0;
        this.port.postMessage({ type: "audio", pcm: out.buffer, rms }, [out.buffer]);
        this._pos = 0;
      }
      srcPos += ratio;
    }
    this._frac = srcPos - n;
    this._lastSample = ch[n - 1];
    return true;
  }
}

class ViceCutPcmPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this._cap = 240000; // ~5s-10s ring buffer
    this._ring = new Float32Array(this._cap);
    this._r = 0;
    this._w = 0;
    this._count = 0;
    this._ticks = 0;
    this._posFrac = 0;
    this._prevSample = 0;
    this.port.onmessage = (ev) => {
      const d = ev.data;
      if (!d) return;
      if (d.cmd === "flush") {
        this._r = 0;
        this._w = 0;
        this._count = 0;
        this._posFrac = 0;
        this._prevSample = 0;
        this.port.postMessage({ type: "bot_rms", rms: 0 });
        return;
      }
      if (d.cmd === "push" && d.pcm) {
        const pcm16 = new Int16Array(d.pcm);
        const inSr = d.sampleRate || 24000;
        if (inSr === sampleRate) {
          this._pushDirect(pcm16);
        } else {
          this._pushLinear(pcm16, inSr / sampleRate);
        }
      }
    };
  }

  _pushDirect(pcm16) {
    const n = pcm16.length;
    for (let i = 0; i < n; i++) {
      if (this._count >= this._cap) {
        this._r = (this._r + 1) % this._cap;
        this._count -= 1;
      }
      this._ring[this._w] = pcm16[i] / 32768.0;
      this._w = (this._w + 1) % this._cap;
      this._count += 1;
    }
    if (n > 0) this._prevSample = pcm16[n - 1] / 32768.0;
  }

  _pushLinear(pcm16, step) {
    const n = pcm16.length;
    if (!n) return;
    let pos = this._posFrac;
    while (pos < n) {
      if (this._count >= this._cap) {
        this._r = (this._r + 1) % this._cap;
        this._count -= 1;
      }
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const a = idx < 0 ? this._prevSample : pcm16[idx] / 32768.0;
      const b = (idx + 1 < n ? pcm16[idx + 1] : pcm16[n - 1]) / 32768.0;
      this._ring[this._w] = a + (b - a) * frac;
      this._w = (this._w + 1) % this._cap;
      this._count += 1;
      pos += step;
    }
    this._posFrac = pos - n;
    this._prevSample = pcm16[n - 1] / 32768.0;
  }

  process(_inputs, outputs) {
    const out = outputs && outputs[0] && outputs[0][0];
    if (!out) return true;
    let sq = 0;
    for (let i = 0; i < out.length; i++) {
      if (this._count > 0) {
        const v = this._ring[this._r];
        this._r = (this._r + 1) % this._cap;
        this._count -= 1;
        out[i] = v;
        sq += v * v;
      } else {
        out[i] = 0;
      }
    }
    this._ticks += 1;
    if (this._ticks % 4 === 0) {
      this.port.postMessage({ type: "bot_rms", rms: Math.sqrt(sq / out.length), queued: this._count });
    }
    return true;
  }
}

registerProcessor("vicecut-mic-capture", ViceCutMicCapture);
registerProcessor("vicecut-pcm-player", ViceCutPcmPlayer);
