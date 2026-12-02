'use strict';
import inherits = require('./inherits');
import Base = require('./base');
interface Num extends Base {
  min(m: number): this;
}
function Num(this: Num): Num | undefined {
  if (!(this instanceof Num)) return new (Num as ((this: Num) => Num | undefined) & (new () => Num))();
  Base.call(this, 'number');
}
inherits(Num, Base, {
  min(this: Num, m: number) {
    return this.add((v) => (v as number) >= m);
  },
});
export = Num;
