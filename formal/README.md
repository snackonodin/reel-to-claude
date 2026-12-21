# The rules, as math

`Messages.tla` describes everything that may happen to a reel shared with the bot, and two rules: it is never answered twice, and never silently lost. TLA+ tries every order of events.

Download `tla2tools.jar` from the [TLA+ releases](https://github.com/tlaplus/tlaplus/releases), then run this here (needs Java):

```
java -cp tla2tools.jar tlc2.TLC -config Messages.cfg Messages.tla       # no error
java -cp tla2tools.jar tlc2.TLC -config PlantedLost.cfg Messages.tla    # must find a lost reel
java -cp tla2tools.jar tlc2.TLC -config PlantedTwice.cfg Messages.tla   # must find a double answer
```

This checks a model of the bot. `tests/every_order.py` does the same with the bot's real code.
