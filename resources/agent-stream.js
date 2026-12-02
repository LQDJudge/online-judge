/* Event and stream ordering shared by the chat renderer and regression tests. */
(function (root) {
  class AgentStreamLedger {
    constructor() {
      this.events = new Set();
      this.finished = new Set();
      this.revisions = new Map();
    }
    record(event) {
      const key = String(event.id);
      if (this.events.has(key)) return false;
      this.events.add(key);
      if (event.kind === 'assistant' && event.message_key) this.finished.add(event.message_key);
      return true;
    }
    accept(stream) {
      if (!stream || !stream.message_key || this.finished.has(stream.message_key)) return false;
      const revision = Number(stream.revision);
      if (!Number.isSafeInteger(revision) || revision <= (this.revisions.get(stream.message_key) || 0)) return false;
      this.revisions.set(stream.message_key, revision);
      return true;
    }
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = AgentStreamLedger;
  else root.AgentStreamLedger = AgentStreamLedger;
})(typeof window !== 'undefined' ? window : globalThis);
