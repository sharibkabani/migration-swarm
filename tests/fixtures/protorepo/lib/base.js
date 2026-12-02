'use strict';
function Base(name) {
  if (!(this instanceof Base)) return new Base(name);
  this.name = name;
  this.tests = [];
}
Base.prototype = {
  constructor: Base,
  add(fn) {
    this.tests.push(fn);
    return this;
  },
  run(value) {
    return this.tests.every((t) => t(value));
  },
};
module.exports = Base;
