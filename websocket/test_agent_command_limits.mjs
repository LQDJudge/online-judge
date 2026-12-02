import assert from 'node:assert/strict';
import {commandTimeout} from '../agent/docker/command-limits.mjs';
assert.equal(commandTimeout(undefined),60);
assert.equal(commandTimeout(600),120);
assert.equal(commandTimeout(5),5);
assert.equal(commandTimeout(0.1),0.1);
for (const value of [0,-1,Infinity,NaN,'600',null]) assert.throws(()=>commandTimeout(value));
console.log('Command timeout defaults, caps and validation passed.');
