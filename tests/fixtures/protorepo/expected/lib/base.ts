'use strict';
type Test = (value: unknown) => boolean;
interface Base {
  name: string;
  tests: Test[];
  add(fn: Test): this;
  run(value: unknown): boolean;
}
function Base(this: Base, name: string): Base | undefined {
  if (!(this instanceof Base)) return new (Base as ((this: Base, name: string) => Base | undefined) & (new (name: string) => Base))(name);
  this.name = name;
  this.tests = [];
}
Base.prototype = {
  constructor: Base,
  add(this: Base, fn: Test) {
    this.tests.push(fn);
    return this;
  },
  run(this: Base, value: unknown): boolean {
    return this.tests.every((t) => t(value));
  },
};
export = Base;
