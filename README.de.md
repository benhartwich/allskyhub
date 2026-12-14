# allskyhub

[English](README.md) · **Deutsch**

**Eine Allsky-Kamera, die einfach funktioniert.** Image aufspielen, einschalten, mit dem
Handy koppeln, fertig. Kein Installer, kein SSH, kein FTP, keine Portfreigabe. Die Kamera
fotografiert den Nachthimmel, findet Meteore, Polarlichter und Blitze selbst und zeigt
alles in der App und auf dem Hub.

<p align="center">
  <img src="app/store/appstore/screenshots/de-DE/01-kameras.png" width="180" alt="App: meine Kameras">
  <img src="app/store/appstore/screenshots/de-DE/03-nacht.png" width="180" alt="App: eine Nacht mit Keogramm, Startrails und Meteoren">
  <img src="app/store/appstore/screenshots/de-DE/04-meteor.png" width="180" alt="App: ein Meteor">
  <img src="app/store/appstore/screenshots/de-DE/05-himmel.png" width="180" alt="App: Himmelskarte">
</p>

<p align="center">
  <a href="https://play.google.com/store/apps/details?id=org.allskyhub.app">Android-App (Google Play)</a> ·
  <a href="https://apps.apple.com/app/id6826841463">iPhone-App (App Store)</a> ·
  <a href="https://allskyhub.org/sky/-IkuI-Udd6mM"><b>Live-Demo-Kamera</b></a>
</p>

Die Kameras fotografieren seit Oktober 2026 jede Nacht. Konto anlegen auf
[allskyhub.org](https://allskyhub.org) oder einen eigenen Hub betreiben. Fragen und Ideen gern in den
[Diskussionen](https://github.com/benhartwich/allskyhub/discussions).

[![Die Demo-Kamera auf dem Hub](docs/img/hub-de.jpg)](https://allskyhub.org/sky/-IkuI-Udd6mM)

## Was sie kann

**Jede Nacht, von selbst**
- Automatische Belichtung und Tag/Nacht-Wechsel, Darks, Hotpixel, Flatfield, Himmelsmaske,
  Nacht-Weißabgleich und Entrauschen: gute Bilder ohne Feintuning
- Keogramm, Startrails, Zeitraffer und ein **Milchstraßen-Stack** im Morgengrauen
- „Heute Nacht“: Wolkenvorhersage, Dunkelheit und Mond für deinen Standort
- Eine öffentliche Seite deiner Kamera zum Teilen, wenn du möchtest

**Erkennung**
- Meteore und Feuerkugeln, Polarlichter, Blitze, Leuchtende Nachtwolken
- Bewölkung und Himmelsqualität (SQM), Satelliten und Flugzeuge (ADS-B) zur Unterscheidung von Spuren
- Benachrichtigung per E-Mail, wenn etwas passiert (Push in der App folgt)

**Läuft unbeaufsichtigt**
- Nur ausgehende Verbindung: Die Kamera meldet sich beim Hub, zu Hause wird nichts geöffnet
- Nimmt ohne Internet weiter auf und holt später nach
- Signierte Updates, die sich selbst zurückrollen, wenn die neue Version nicht läuft
- Überwacht die Kamera und meldet sich, wenn sie ausfällt oder ein Problem hat

**Für die Sternwarte**
- ASCOM Alpaca, MQTT und Home Assistant, Wetter-, Regen- und Blitzsensor, Taukappenheizung

**Andere Kameras willkommen**
- indi-allsky, Allsky und andere Software können ohne Installation am Netz teilnehmen,
  für gemeinsame Messungen wie die Bahnbestimmung von Feuerkugeln

## Loslegen

| Du brauchst | |
|---|---|
| Rechner | Raspberry Pi 5 oder 4 (ab 2 GB RAM) |
| Kamera | ZWO ASI678MC (getestet); Raspberry Pi HQ Camera (noch nicht getestet) |
| Objektiv | Allsky-Fisheye, z.B. 1,55–2,5 mm |
| Netz | WLAN oder Ethernet, keine Portfreigabe |

1. Das Image aus dem [neuesten Release](https://github.com/benhartwich/allskyhub/releases/latest) auf eine microSD-Karte schreiben.
2. Kamera einschalten und in der App koppeln ([Android](https://play.google.com/store/apps/details?id=org.allskyhub.app), [iPhone](https://apps.apple.com/app/id6826841463)) oder im Browser mit einem Kopplungscode.
3. Fertig: Livebild, Galerie und Erkennungen erscheinen auf dem Hub.

Ausführliche Anleitung (Englisch): **[docs/install.md](docs/install.md)**. Ein eigener Hub ist auch möglich.

## Links

- Website und gehosteter Hub: [allskyhub.org](https://allskyhub.org)
- Spezifikation: [docs/SPEC.md](docs/SPEC.md) · Roadmap: [docs/roadmap.md](docs/roadmap.md)
- Warum es das gibt: [docs/research.md](docs/research.md)

Für Entwickler: siehe den Abschnitt „For developers“ im [englischen README](README.md#for-developers).
