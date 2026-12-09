/* Real-time voice controller (browser-native ASR + TTS).
 *
 * Conversation behaviours implemented here (the part that makes voice feel natural):
 *  - continuous listening; the mic stays open while the assistant thinks and speaks
 *  - end-of-turn detection: waits ~1 s of silence after a phrase before answering, so the customer
 *    can pause mid-thought; anything said in that window is merged into the same turn
 *  - barge-in: as soon as the customer starts talking over the assistant, speech stops (<100 ms)
 *    and the next final utterance pre-empts the in-flight turn on the server (change of intent)
 *  - echo guard: ignores recognition results that are just the assistant's own voice
 *  - streaming TTS: speaks sentence-by-sentence as tokens arrive, not after the whole answer
 *  - progressive fillers: if no answer within ~700 ms, says what it's doing ("Checking your payment history")
 *  - measures speech-end -> first audio and posts it to the backend metrics
 *  - greets the customer as soon as voice starts, and speaks at a calm, unhurried pace
 */
(function () {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  // Pacing: slightly slower than default, with a short breath between sentences, so amounts,
  // dates and tenures are easy to follow over audio.
  const SPEECH_RATE = 0.92;
  const SENTENCE_PAUSE_MS = 220;
  // End-of-turn detection: after the recogniser finalises a phrase, wait this long for more speech
  // before answering, so a natural pause mid-thought doesn't end the customer's turn.
  const END_OF_TURN_MS = 1000;
  // While words are still arriving (interim results), allow a longer gap before forcing the turn.
  const STILL_TALKING_MS = 1800;
  const STOP_WORDS = /^(stop|wait|hold on|cancel( that)?|never ?mind|one sec(ond)?|shut up|quiet)[.!]?$/i;

  function words(s) { return (s || '').toLowerCase().replace(/[^a-z0-9₹ ]/g, ' ').split(/\s+/).filter(Boolean); }

  function speakable(t) {
    return t.replace(/\*\*/g, '').replace(/^\s*[-•]\s+/gm, '').replace(/[#_`>]/g, '')
      .replace(/₹\s?([\d,]+(?:\.\d+)?)/g, (m, n) => `${n} rupees`)
      .replace(/\bLN(\d{5})\b/g, (m, n) => `loan ending ${n.slice(-4).split('').join(' ')}`)
      .replace(/\bSR-(\d+)\b/g, (m, n) => `S R ${n.split('').join(' ')}`)
      .replace(/\bEMI(s?)\b/g, 'E M I$1').replace(/\bEBLR\b/g, 'E B L R').replace(/\bNACH\b/g, 'NACH')
      .replace(/\s+/g, ' ').trim();
  }

  class VoiceController {
    constructor(h) {
      this.h = h; this.active = false; this.rec = null; this.queue = []; this.speaking = false;
      this.buffer = ''; this.recent = []; this.lastSpokeAt = 0; this.voice = null;
      this.turn = null; // {tFinal, firstAudio, firstAnswer}
      this.gen = 0;     // bumped on stopSpeaking() so a pending inter-sentence pause can't resume old speech
      this.pending = []; this.commitTimer = null; // finalised phrases waiting for end-of-turn silence
      this.supported = !!SR && 'speechSynthesis' in window;
      if ('speechSynthesis' in window) {
        const pick = () => {
          const vs = speechSynthesis.getVoices();
          this.voice = vs.find(v => /en-IN/i.test(v.lang) && /google|neural|online/i.test(v.name)) || vs.find(v => /en-IN/i.test(v.lang))
            || vs.find(v => /en-GB/i.test(v.lang) && /google|neural|online/i.test(v.name)) || vs.find(v => /^en/i.test(v.lang)) || null;
        };
        pick(); speechSynthesis.onvoiceschanged = pick;
      }
    }

    start() {
      if (!this.supported) { this.h.onError('Live voice needs Chrome or Edge (Web Speech API).'); return false; }
      this.active = true;
      const rec = new SR();
      rec.lang = 'en-IN'; rec.continuous = true; rec.interimResults = true; rec.maxAlternatives = 1;
      rec.onresult = (e) => this._onResult(e);
      rec.onerror = (e) => {
        if (e.error === 'not-allowed' || e.error === 'service-not-allowed') { this.h.onError('Microphone permission was denied.'); this.stop(); }
      };
      rec.onend = () => { if (this.active) { try { rec.start(); } catch (_) {} } };
      this.rec = rec;
      try { rec.start(); } catch (_) {}
      this.setState('listening');
      return true;
    }

    stop() {
      this.active = false;
      this._clearPending();
      if (this.rec) { try { this.rec.onend = null; this.rec.abort(); } catch (_) {} }
      this.rec = null; this.stopSpeaking(); this.setState('off');
    }

    setState(s) { this.state = s; this.h.onState(s); }

    _isEcho(text) {
      if (!this.speaking && performance.now() - this.lastSpokeAt > 1200) return false;
      const w = words(text); if (!w.length) return true;
      const spoken = new Set(words(this.recent.join(' ')));
      const hit = w.filter(x => spoken.has(x)).length / w.length;
      return hit >= 0.6;
    }

    _onResult(e) {
      let interim = '', finals = [];
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) finals.push(r[0].transcript); else interim += r[0].transcript;
      }
      if (interim) {
        if (this._isEcho(interim)) return;
        this.h.onInterim(this.pending.concat(interim).join(' '));
        // Customer is still talking: hold the turn open.
        if (this.pending.length) this._scheduleCommit(STILL_TALKING_MS);
        // Barge-in: customer is talking over the assistant -> stop speaking immediately.
        if ((this.speaking || this.queue.length || this.state === 'thinking') && words(interim).length >= 2) {
          const t0 = performance.now();
          this.stopSpeaking();
          this.h.onBargeIn(performance.now() - t0);
          this.setState('listening');
        }
      }
      for (const f of finals) {
        const text = f.trim();
        if (!text || this._isEcho(text)) continue;
        this.stopSpeaking();
        if (STOP_WORDS.test(text)) { this._clearPending(); this.h.onInterim(''); this.h.onCancelOnly(); this.setState('listening'); continue; }
        // Don't answer yet: collect the phrase and wait for a short silence in case there's more.
        this.pending.push(text);
        this.h.onInterim(this.pending.join(' '));
        this.setState('listening');
        this._scheduleCommit(END_OF_TURN_MS);
      }
    }

    _scheduleCommit(ms) {
      clearTimeout(this.commitTimer);
      this.commitTimer = setTimeout(() => this._commit(), ms);
    }

    _clearPending() { clearTimeout(this.commitTimer); this.commitTimer = null; this.pending = []; }

    /** End of the customer's turn: send everything they said as one utterance. */
    _commit() {
      const text = this.pending.join(' ').trim();
      this._clearPending();
      if (!text || !this.active) return;
      this.h.onInterim('');
      // Latency is measured from here (turn committed), so the deliberate wait isn't counted as processing time.
      this.turn = { tFinal: performance.now(), firstAudio: null, firstAnswer: null, fillerTimer: null, answered: false, label: null };
      this.setState('thinking');
      this.h.onFinal(text);
      this.turn.fillerTimer = setTimeout(() => {
        if (this.turn && !this.turn.answered) this.filler(this.turn.label ? this.turn.label + '…' : 'One moment.');
      }, 700);
    }

    /** Speak an opening line before the customer says anything (interruptible like any answer). */
    greet(text) {
      if (!this.active || !text) return;
      this.speakDelta(text + ' '); this.flush();   // sentence-split so the greeting gets natural pauses
    }

    toolStarted(label) {
      if (this.turn && !this.turn.label) this.turn.label = label;
    }

    filler(text) { this._enqueue(text, true); }

    speakDelta(t) {
      if (!this.active) return;
      if (this.turn) { this.turn.answered = true; clearTimeout(this.turn.fillerTimer); }
      this.buffer += t;
      let m;
      while ((m = this.buffer.match(/^([\s\S]*?(?:[.!?](?=\s)|\n))/))) {
        const s = m[1]; this.buffer = this.buffer.slice(s.length);
        if (s.trim()) this._enqueue(s, false);
      }
    }

    flush() {
      if (this.buffer.trim()) this._enqueue(this.buffer, false);
      this.buffer = '';
      if (this.turn) clearTimeout(this.turn.fillerTimer);
    }

    _enqueue(text, isFiller) {
      const s = speakable(text);
      if (!s) return;
      this.queue.push({ s, isFiller });
      if (!this.speaking) this._next();
    }

    _next() {
      const item = this.queue.shift();
      if (!item) { this.speaking = false; this.lastSpokeAt = performance.now(); if (this.active && this.state !== 'thinking') this.setState('listening'); return; }
      this.speaking = true;
      this.recent.push(item.s); if (this.recent.length > 4) this.recent.shift();
      const u = new SpeechSynthesisUtterance(item.s);
      if (this.voice) u.voice = this.voice;
      u.lang = (this.voice && this.voice.lang) || 'en-IN'; u.rate = SPEECH_RATE; u.pitch = 1;
      u.onstart = () => {
        this.setState('speaking');
        const t = this.turn;
        if (t && t.firstAudio == null) { t.firstAudio = performance.now() - t.tFinal; this.h.onMetric('voice.first_audio_ms', t.firstAudio); }
        if (t && !item.isFiller && t.firstAnswer == null) { t.firstAnswer = performance.now() - t.tFinal; this.h.onMetric('voice.response_ms', t.firstAnswer); }
      };
      const gen = this.gen;
      u.onend = u.onerror = () => {
        this.lastSpokeAt = performance.now();
        if (!this.queue.length) return this._next();
        setTimeout(() => { if (gen === this.gen) this._next(); }, SENTENCE_PAUSE_MS);
      };
      speechSynthesis.speak(u);
    }

    stopSpeaking() {
      this.gen++;
      this.queue = []; this.buffer = '';
      if (this.turn) clearTimeout(this.turn.fillerTimer);
      if ('speechSynthesis' in window) speechSynthesis.cancel();
      if (this.speaking) this.lastSpokeAt = performance.now();
      this.speaking = false;
    }
  }

  window.VoiceController = VoiceController;
})();
