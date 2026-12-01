/*
 * PcmRecorder: a drop-in stand-in for MediaRecorder that records plain 16 kHz mono 16-bit WAV.
 *
 * Why: browsers' MediaRecorder produces compressed audio (WebM/Opus, MP4/AAC), and decoding that needs FFmpeg.
 * The Lantern Harvey edition ships without FFmpeg (its licences and patents are not worth carrying in a product
 * that only needs speech), so the page records WAV instead and the server reads it with no decoder at all.
 *
 * Same surface the page uses from MediaRecorder: new PcmRecorder(stream), .state ('inactive'|'recording'),
 * .mimeType, .start(), .stop(), .ondataavailable({data: Blob}), .onstop(). Also PcmRecorder.supported() and
 * PcmRecorder.isTypeSupported(type). Uses an AudioWorklet (module served next to this file) and falls back to
 * ScriptProcessorNode where worklets are unavailable.
 */
(function () {
  'use strict';
  var TARGET_RATE = 16000;

  // Mono Float32 at `rate` -> Float32 at 16 kHz by averaging (a box filter: simple, and good enough for speech).
  function downsample(samples, rate) {
    if (rate === TARGET_RATE) return samples;
    if (rate < TARGET_RATE) {            // upsample (rare): linear
      var up = new Float32Array(Math.floor(samples.length * TARGET_RATE / rate));
      for (var u = 0; u < up.length; u++) {
        var p = u * rate / TARGET_RATE, i0 = Math.floor(p), f = p - i0;
        up[u] = samples[i0] * (1 - f) + (samples[Math.min(i0 + 1, samples.length - 1)] * f);
      }
      return up;
    }
    var ratio = rate / TARGET_RATE, outLen = Math.floor(samples.length / ratio), out = new Float32Array(outLen);
    for (var o = 0; o < outLen; o++) {
      var start = o * ratio, end = (o + 1) * ratio, s0 = Math.floor(start), s1 = Math.min(Math.ceil(end), samples.length);
      var sum = 0, n = 0;
      for (var k = s0; k < s1; k++) { sum += samples[k]; n++; }
      out[o] = n ? sum / n : 0;
    }
    return out;
  }

  function encodeWav(float32, rate) {
    var buffer = new ArrayBuffer(44 + float32.length * 2), v = new DataView(buffer);
    function str(off, s) { for (var i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i)); }
    str(0, 'RIFF'); v.setUint32(4, 36 + float32.length * 2, true); str(8, 'WAVE'); str(12, 'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
    str(36, 'data'); v.setUint32(40, float32.length * 2, true);
    for (var i = 0; i < float32.length; i++) {
      var s = Math.max(-1, Math.min(1, float32[i]));
      v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return new Blob([buffer], { type: 'audio/wav' });
  }

  function workletUrl() {
    var me = document.currentScript && document.currentScript.src;
    return me ? me.replace(/pcm-recorder\.js(\?.*)?$/, 'pcm-worklet.js') : '/vendor/pcm-worklet.js';
  }
  var WORKLET_URL = workletUrl();

  // opts.audioContext: reuse a context the page already created and unlocked (Safari is strict about audio that
  // starts after a delay); it is left open afterwards. Without it, the recorder makes and closes its own.
  function PcmRecorder(stream, opts) {
    this.stream = stream;
    this._extCtx = (opts && opts.audioContext) || null;
    this.mimeType = 'audio/wav';
    this.state = 'inactive';
    this.ondataavailable = null;
    this.onstop = null;
    this._chunks = [];
    this._ctx = null;
    this._nodes = [];
  }

  PcmRecorder.supported = function () {
    return !!(window.AudioContext || window.webkitAudioContext);
  };
  PcmRecorder.isTypeSupported = function (t) {
    return /^audio\/(x-)?wav/i.test(String(t || ''));
  };

  PcmRecorder.prototype.start = function () {
    var self = this;
    if (self.state === 'recording') return;
    self.state = 'recording';
    self._chunks = [];
    var Ctx = window.AudioContext || window.webkitAudioContext;
    var ctx = self._ctx = self._extCtx || new Ctx();
    self._ready = (async function () {
      try { await ctx.resume(); } catch (e) { /* the page's own click already allowed audio */ }
      var source = ctx.createMediaStreamSource(self.stream);
      var sink = ctx.createGain();         // keeps the graph pulled without playing the microphone back
      sink.gain.value = 0;
      sink.connect(ctx.destination);
      self._nodes = [source, sink];
      var useWorklet = !!(ctx.audioWorklet && window.AudioWorkletNode);
      if (useWorklet) {
        try {
          if (!ctx.__pcmWorkletLoaded) ctx.__pcmWorkletLoaded = ctx.audioWorklet.addModule(WORKLET_URL);
          await ctx.__pcmWorkletLoaded;
          var node = new AudioWorkletNode(ctx, 'pcm-capture', { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1, channelCountMode: 'explicit' });
          node.port.onmessage = function (e) { if (self.state === 'recording') self._chunks.push(e.data); };
          source.connect(node); node.connect(sink);
          self._nodes.push(node);
          return;
        } catch (err) {
          console.warn('AudioWorklet unavailable, falling back to ScriptProcessor:', err);
        }
      }
      var sp = ctx.createScriptProcessor(4096, 1, 1);
      sp.onaudioprocess = function (e) { if (self.state === 'recording') self._chunks.push(new Float32Array(e.inputBuffer.getChannelData(0))); };
      source.connect(sp); sp.connect(sink);
      self._nodes.push(sp);
    })();
    self._ready.catch(function (e) { console.error('PcmRecorder could not start:', e); });
  };

  PcmRecorder.prototype.stop = function () {
    var self = this;
    if (self.state !== 'recording') return;
    self.state = 'inactive';
    var finish = function () {
      var ctx = self._ctx, rate = ctx ? ctx.sampleRate : TARGET_RATE;
      self._nodes.forEach(function (n) { try { n.disconnect(); } catch (e) { /* already gone */ } });
      self._nodes = [];
      if (ctx && !self._extCtx) { try { ctx.close(); } catch (e) { /* already closed */ } }
      self._ctx = null;
      var total = 0; self._chunks.forEach(function (c) { total += c.length; });
      var all = new Float32Array(total), off = 0;
      self._chunks.forEach(function (c) { all.set(c, off); off += c.length; });
      self._chunks = [];
      var blob = encodeWav(downsample(all, rate), TARGET_RATE);
      if (typeof self.ondataavailable === 'function') self.ondataavailable({ data: blob });
      if (typeof self.onstop === 'function') self.onstop();
    };
    // let the last audio batch arrive before closing (the worklet posts every ~2048 samples)
    setTimeout(finish, 120);
  };

  window.PcmRecorder = PcmRecorder;
  window.__pcmRecorderInternals = { downsample: downsample, encodeWav: encodeWav };
})();
