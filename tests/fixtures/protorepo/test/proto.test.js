'use strict';
const test = require('node:test');
const assert = require('node:assert');
const Num = require('../lib/num');
const Base = require('../lib/base');

test('subclass via inherits keeps base methods', () => {
  assert.strictEqual(Num().min(3).run(4), true);
  assert.strictEqual(new Num().min(3).run(2), false);
});
test('constructor works without new', () => {
  assert.strictEqual(Base('x').name, 'x');
  assert.ok(Base('x') instanceof Base);
});
test('prototype methods are enumerable (a class would change this)', () => {
  assert.ok(Object.keys(Base.prototype).includes('add'));
});
