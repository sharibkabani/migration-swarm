'use strict';
function inherits(ctor: Function, superCtor: Function, spec: object): void {
  ctor.prototype = Object.create(superCtor.prototype, {
    constructor: { value: ctor, enumerable: false, writable: true, configurable: true },
  });
  Object.assign(ctor.prototype, spec);
}
export = inherits;
