'use strict';
const inherits = require('./inherits');
const Base = require('./base');
function Num() {
  if (!(this instanceof Num)) return new Num();
  Base.call(this, 'number');
}
inherits(Num, Base, {
  min(m) {
    return this.add((v) => v >= m);
  },
});
module.exports = Num;
