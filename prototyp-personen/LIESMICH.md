# Prototyp: Fotos nach Jahr, Monat und Person sortieren

Gruppiert die Gesichter eines Fotoordners und kopiert die Fotos jeder benannten
Person nach Jahr, Monat und Person. Ohne Namen kommen Fotos in "Ohne Person", ohne Aufnahmedatum in "Ohne Datum". Originale werden nur gelesen, nichts geht ins Netz.

Namen gelten nur bis zum Schliessen. Mit "Personen merken" (aus, bis man es einschaltet) liegen
Namen und Gesichtsmerkmale in `%APPDATA%\PhotoRenamer\personen.json`, auf dem Mac unter
`~/Library/Application Support/PhotoRenamer/`. Ausschalten loescht die Datei.

Bauen (Windows, PowerShell, in diesem Ordner):

    python -m venv .venv
    .\.venv\Scripts\python -m pip install -r requirements.txt pyinstaller
    .\.venv\Scripts\pyinstaller --noconfirm --noconsole --onefile --name PersonenPrototyp --add-data "personen.html;." --add-data "modelle;modelle" --collect-all pillow_heif personen_prototyp.py

Fuer den Mac baut `.github/workflows/build-personen-mac.yml` auf dem Zweig `personen-prototyp`.

Tests: `python -m pytest test_personen.py`
Pruefung ohne Fenster: `PersonenPrototyp.exe --selbsttest <Fotoordner> <bericht.json>`

Modelle aus https://github.com/opencv/opencv_zoo, Lizenzen liegen in `modelle/`:

- YuNet (MIT), sha256 8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4
- SFace (Apache 2.0), sha256 0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79

Die .onnx-Dateien stehen in .gitignore (SFace hat 37 MB). Vor dem Bauen dort herunterladen
und nach `modelle/` legen.
