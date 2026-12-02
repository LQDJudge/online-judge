const assert = require('node:assert/strict');
const Ledger = require('../resources/agent-stream');
const ledger = new Ledger();
assert.equal(ledger.accept({message_key:'reply', revision:1}), true);
assert.equal(ledger.accept({message_key:'reply', revision:1}), false);
assert.equal(ledger.accept({message_key:'reply', revision:3}), true);
assert.equal(ledger.accept({message_key:'reply', revision:2}), false);
assert.equal(ledger.record({id:42, kind:'assistant', message_key:'reply'}), true);
assert.equal(ledger.record({id:42, kind:'assistant', message_key:'reply'}), false);
assert.equal(ledger.accept({message_key:'reply', revision:4}), false);
assert.equal(ledger.accept({message_key:'second', revision:1}), true);
// Reordered socket delivery does not prevent older durable events being added.
assert.equal(ledger.record({id:50, kind:'tool'}), true);
assert.equal(ledger.record({id:49, kind:'tool'}), true);
assert.equal(ledger.record({id:49, kind:'tool'}), false);
console.log('Agent stream ordering tests passed.');
