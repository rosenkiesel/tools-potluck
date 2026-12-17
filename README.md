# remotefs

Einzelnes Verzeichnis von einem Host über TCP ( durch einen SSH-Tunnel ) auf einem
anderen Host per FUSE einbinden. Vollzugriff (lesen + schreiben).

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
werden pro Pfad serialisiert. Zusätzlich gibt es kooperative Sperren für kurze
gemeinsame Bearbeitung kleiner Dateien:

```python
client.lock("/notiz.txt", owner="alice", timeout=5)   # exklusiv, wirft RemoteError("locked") bei Timeout
client.call("write", path="/notiz.txt", offset=0, data=...)  # blockiert serverseitig, bis alice unlockt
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
