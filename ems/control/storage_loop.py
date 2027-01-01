"""Speicherregler, der bestellte, aber noch nicht ausgeführte Änderungen berücksichtigt.

Speicher setzen eine Vorgabe erst nach einigen Sekunden um, und Netzzähler und Wechselrichter liefern unterschiedlich alte
Messwerte. Wer in dieser Zeit in jedem Zyklus nachlegt, bestellt dieselbe Änderung mehrfach: Die Leistung schießt über und
pendelt zwischen Bezug und Einspeisung. Dieser Regler rechnet deshalb aus, welche Speicherleistung den Zähler auf den
Zielwert bringt (gemessene Speicherleistung minus Abweichung am Zähler), und führt die Vorgabe dorthin. Was der Speicher
schon ausgeführt hat, steckt in beiden Messwerten und hebt sich auf.

Sind die beiden Messwerte verschieden alt, heben sie sich während einer Bewegung nicht ganz auf. Dieser Fehler ist höchstens
so groß wie die letzten Änderungen der Vorgabe; bis zu dieser Größe wird eine Abweichung daher nur gedämpft ausgeregelt.
Was darüber hinausgeht (Wolke, Kochfeld), wird sofort mit der vollen Verstärkung ausgeregelt.

Zieht eine Wolke auf, fällt die PV über viele Sekunden, und der Speicher käme die ganze Zeit zu spät. Darum wird der Verlauf der
PV-Leistung ein paar Sekunden weitergerechnet. Der Speicher beeinflusst sie nicht, das kann sich also nicht aufschaukeln.
"""
from __future__ import annotations

import math
from collections import deque

WINDOW_S = 15.0         # so lange kann eine Vorgabe unterwegs sein (Totzeit, Rampe, Alter der Messwerte)
DAMP_S = 4.0            # Zeitkonstante beim Nachregeln, solange sich der Speicher noch bewegt …
DAMP_MAX = 0.5          # … und höchster Anteil je Zyklus
LEARN_S = 15.0          # Zeitkonstante, mit der die bleibende Abweichung Vorgabe <-> Messung gelernt wird
LEAD_S = 5.0            # so weit wird der Verlauf der PV weitergerechnet …
TREND_S = 2.0           # … wenn sie sich zweimal so lange in dieselbe Richtung ändert (ein einzelner Sprung zählt nicht)


class StorageLoop:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.ids: frozenset[str] = frozenset()
        self.hist: deque[float] = deque()           # Vorgaben der letzten WINDOW_S
        self.pv: deque[float] = deque()             # PV-Leistung der letzten 2 × TREND_S
        self.ahead = 0.0                            # so viel mehr PV kommt voraussichtlich in LEAD_S
        self.last = self.actual = self.grid = 0.0
        self.moving = 0.0                           # Spanne der letzten Vorgaben
        self.damp = DAMP_MAX
        self.forget()

    def forget(self) -> None:
        """Gelernte Abweichung verwerfen."""
        self.bias = 0.0                             # so viel leistet der Speicher gerade dauerhaft weniger als vorgegeben
        self._learned = self._at = 0.0              # gelernt: diese Abweichung bei dieser Vorgabe

    def update(self, ordered: dict[str, float], measured: dict[str, float], grid: float, interval_s: float,
               track_w: float, pv: float | None = None) -> None:
        """Werte dieses Zyklus: letzte Vorgabe und Messung je Speicher (+ = Laden), Netz (+ = Bezug), PV-Leistung."""
        ids = frozenset(measured)
        last = sum(ordered.get(i, w) for i, w in measured.items())
        if ids != self.ids:                         # Speicher ausgefallen oder dazugekommen
            self.reset()
            self.ids = ids
        elif last * self.last < 0:
            self.forget()                           # Verluste wirken beim Laden und Entladen entgegengesetzt
        self.last, self.actual, self.grid = last, sum(measured.values()), grid
        self.hist.append(last)
        while len(self.hist) > max(3, math.ceil(WINDOW_S / interval_s)):
            self.hist.popleft()
        lo, hi = min(self.hist), max(self.hist)
        self.moving = hi - lo
        self.damp = min(DAMP_MAX, 1 - math.exp(-interval_s / DAMP_S))
        # bleibende Abweichung (Verluste, Messfehler): schrumpft mit der Leistung und ändert sich sonst nur so weit, wie keine
        # der letzten Vorgaben die Messung erklärt
        self.bias = self._learned * min(1.0, abs(last / self._at)) if self._at else 0.0
        off = min(hi - self.actual, max(lo - self.actual, self.bias))
        if off != self.bias and len(self.hist) >= 3:
            learned = self.bias + (1 - math.exp(-interval_s / LEARN_S)) * (off - self.bias)
            self.bias = self._learned = max(-track_w, min(track_w, learned))
            self._at = last

        self._trend(pv, interval_s)

    def _trend(self, pv: float | None, interval_s: float) -> None:
        self.ahead = 0.0
        if pv is None:
            self.pv.clear()
            return
        n = max(1, round(TREND_S / interval_s))
        self.pv.append(pv)
        while len(self.pv) > 2 * n + 1:
            self.pv.popleft()
        if len(self.pv) == 2 * n + 1:
            before, now = self.pv[n] - self.pv[0], self.pv[-1] - self.pv[n]
            if before * now > 0:
                self.ahead = min(before, now, key=abs) * LEAD_S / (n * interval_s)

    def steer(self, target: float, gain: float = 1.0) -> float:
        """Nächste Gesamtvorgabe, damit sich am Zähler target einstellt."""
        err = self.actual + self.bias - (self.grid - target) + self.ahead - self.last
        unsure = max(-self.moving, min(self.moving, err))       # kann noch von der laufenden Bewegung stammen
        return self.last + min(gain, self.damp) * unsure + gain * (err - unsure)
