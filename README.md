# remotefs

Einzelnes Verzeichnis von einem Host über TCP ( durch einen SSH-Tunnel ) auf einem
anderen Host per FUSE einbinden. Vollzugriff (lesen + schreiben).

## Abhängigkeiten

- Server, Protokoll, Client, Tunnel, `sbind`: **nur Python-Standardbibliothek** —
  die per `tar | ssh` gestreamte Gegenseite braucht nichts installiert.
- `pyfuse3` (pip) + systemseitiges libfuse werden **nur auf der Seite gebraucht, die
  den FUSE-Mount ausführt** (`pip install -e ".[fuse]"`). Fehlt es dort, meldet der
  Mount-Prozess sauber `missing dependency pyfuse3 on host <hostname>` (definiert in
  `PROTOCOL.md`, Fehlercode `missing_dependency`) statt zu crashen.

## sbind (empfohlen)

scp-artige Pfade, eine Seite remote, wie `mount --bind` in beide Richtungen:

```bash
sbind foo@baz:~/jon /mnt/lolo    # ~/jon von baz lokal unter /mnt/lolo mounten
sbind /mnt/lolo foo@baz:~/jon    # lokales /mnt/lolo auf baz unter ~/jon mounten (Reverse-Tunnel)
```

`sbind` streamt das `remotefs`-Paket bei jedem Aufruf per `tar | ssh` in ein
zufälliges Verzeichnis `~/.cache/sbind/<hash>/pkg` auf der Gegenseite und führt das
gewünschte Kommando direkt per `&&` danach aus (ein einzelner SSH-Roundtrip) —
dort wird nur `python3` und SSH gebraucht, keine vorinstallierten Dateien. Optionen:
`--port`, `--live-reads` (tail -f-Modus).


## Komponenten

- `remotefs.server` — läuft auf dem Host mit dem echten Verzeichnis, TCP-Server auf `127.0.0.1`
- `remotefs.fuse_fs` — läuft auf dem Host, der das Verzeichnis braucht; FUSE-Mount, das
  alle Operationen per TCP an den Server delegiert
- `remotefs.tunnel` — baut bei Bedarf den SSH-Tunnel selbst auf (`ssh -N -L`)
- `remotefs.client` — wiederverwendbarer TCP-Client (auch ohne FUSE nutzbar)
- `PROTOCOL.md` — versionierte Protokoll-Spezifikation; die geplante C-Implementierung
  spricht dasselbe Protokoll

## Setup

Auf dem Server-Host (dort liegt das Verzeichnis):

```bash
pip install -e .
python -m remotefs.server --root /pfad/zum/verzeichnis --port 2222 --token geheim
```

Auf dem Client-Host (dort soll das Mount erscheinen), Variante mit SSH-Tunnel:

```bash
pip install -e ".[fuse]"
python -m remotefs.fuse_fs /mnt/remote --ssh user@server-host --port 2222 --token geheim
```

Das baut automatisch `ssh -N -L 127.0.0.1:2222:127.0.0.1:2222 user@server-host` auf.
Variante mit manuellem Tunnel:

```bash
ssh -N -L 127.0.0.1:2222:127.0.0.1:2222 user@server-host   # Terminal 1
python -m remotefs.fuse_fs /mnt/remote --port 2222 --token geheim   # Terminal 2
```

## Mehrere Clients / gemeinsames Bearbeiten

Der Server bedient jede Verbindung auf einem eigenen Thread; alle Dateioperationen
werden pro Pfad serialisiert. Die Open-Semantik ist:

- `open(path, "w")` / `open(path, "a")` lockt die Datei **exklusiv** für diesen Client
  (wirft `RemoteError("locked")`, wenn ein anderer Client sie hält); der Lock wird
  bei `close(handle)` oder Verbindungsabbruch freigegeben
- Zwei Snapshot-Arten: **Open-Time** via `open(path, "r")` — frischer Snapshot nur
  wenn niemand die Datei zum Schreiben offen hat, sonst der Lock-Zeitpunkt-Snapshot.
  **Stat-Time** via `stat(path)` — für Clients, die veränderliche Dateien
  verstehen: jeder `stat` holt den jeweils neuesten Snapshot (blockiert nie;
  ohne Write-Lock atomar konsistent mit den stat-Werten)
- `open(path, "r", live=True)` liest dagegen live: jedes Read holt den aktuellen
  Stand vom Server (atomar pro Aufruf), wartet nie auf Locks — das ist der Modus für
  `tail -f`, während ein anderer Client per `open(path, "a")` anhängt. Beim FUSE-Mount
  über die Option `--live-reads` aktivieren (dann liest `O_RDONLY` live; Attribut-Cache
  ist serverseitig immer aktuell, `attr_timeout=0`)
- Metadaten-Lesezugriffe (`stat`, `list`, `readlink`) blockieren nie auf den
  Write-Lock: während ein Writer den Lock hält, sieht `stat` trotzdem sofort die
  gewachsene Dateigröße — auch vor dem `close` des Writers
- **Lock-Zeitpunkt-Snapshot**: Beim Acquire des exklusiven Locks (`open "w"/"a"`,
  `lock`) wird prophylaktisch der damalige Content gesichert; Leser, die das
  gelockte File mit `open "r"` öffnen, erhalten genau diesen konsistenten
  Pre-Write-Stand — nie einen halb geschriebenen Zustand

```python
h = client.open("/notiz.txt", "w")          # exklusiver Lock
client.write_handle(h, 0, b"neuer inhalt")
client.close(h)                            # Lock frei

h = client.open("/notiz.txt", "r")         # Snapshot des aktuellen Stands
data = client.read_handle(h, 0, 1024)      # unveränderlich, auch wenn jemand schreibt
client.close(h)
```

Zusätzlich gibt es kooperative Sperren für kurze gemeinsame Bearbeitung:

```python
client.lock("/notiz.txt", owner="alice", timeout=5)
client.unlock("/notiz.txt", owner="alice")
```

## Sicherheit

- Server bindet nur auf `127.0.0.1`; Verschlüsselung und Authentifizierung übernimmt SSH
- Optionaler Shared-Token im Handshake
- Server löst jeden Pfad per `realpath` auf und verweigert alles außerhalb des Roots

## Tests

```bash
python -m unittest discover -s tests -v
```

## Ausblick C-Implementierung

Die C-Programme implementieren exakt `PROTOCOL.md` (4-Byte-Big-Endian-Längenpräfix +
JSON, base64 für Binärdaten) und sind damit mit den Python-Komponenten austauschbar.
