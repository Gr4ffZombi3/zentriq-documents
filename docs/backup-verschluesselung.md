# Verschlüsselte Datensicherung

Die tägliche Sicherung (`zentriq-backup.timer` → `deploy/backup.sh`, 02:30 UTC) verschlüsselt
Datenbank-Dump, Upload-Archiv und `.env`-Kopie mit [age](https://age-encryption.org)
(Public-Key-Verfahren).

| Was                       | Wo                                                        |
|---------------------------|-----------------------------------------------------------|
| Sicherungen               | `backups/auto/<Zeitstempel>/` (`*.age`, `SHA256SUMS`)      |
| Öffentlicher Schlüssel    | `/etc/zentriq/backup-recipients.txt` (nur Verschlüsseln)   |
| Privater Schlüssel        | **nicht** auf dem Backup-Pfad – offline aufbewahren (Passwort-Manager, USB-Stick im Tresor) |

Mit dem öffentlichen Schlüssel kann der Server Sicherungen erstellen, aber nicht lesen. Wer
den Server oder eine Sicherungskopie erbeutet, kommt ohne den privaten Schlüssel nicht an
die Daten. **Geht der private Schlüssel verloren, sind alle Sicherungen unbrauchbar** – daher
mindestens zwei getrennte Kopien aufbewahren.

Ohne gültige Empfänger-Datei bricht die Sicherung ab (Dienst `zentriq-backup` erscheint als
fehlgeschlagen). Unverschlüsselt sichert sie nur mit `BACKUP_ALLOW_PLAINTEXT=1`.

## Wiederherstellen

1. Privaten Schlüssel vorübergehend auf den Server kopieren (z. B. `/root/restore-key.txt`,
   Rechte 600) – nicht in `backups/`.
2. Entschlüsseln und prüfen (spielt nichts ein):

   ```
   deploy/backup-restore.sh backups/auto/<Zeitstempel> /root/restore-key.txt /root/restore-<datum>
   ```

3. Bewusst von Hand einspielen, was gebraucht wird – vorher eine aktuelle Sicherung anlegen:
   - Datenbank: `zcat /root/restore-<datum>/database.sql.gz | mariadb <datenbank>`
     (der Dump enthält kein `USE` – er landet in der angegebenen Datenbank; zum Prüfen zuerst in
     eine leere Testdatenbank einspielen)
   - Uploads: `tar -C storage -xzf /root/restore-<datum>/uploads.tar.gz`, danach
     `chown -R zentriq:zentriq storage/uploads`
   - `.env`: nur nach Rücksprache ersetzen, danach Dienste neu starten
4. Entschlüsselte Dateien und den kopierten Schlüssel wieder löschen.

## Neuer Schlüssel

```
age-keygen -o neuer-schluessel.txt          # offline erzeugen, privat aufbewahren
age-keygen -y neuer-schluessel.txt > /etc/zentriq/backup-recipients.txt
```

Mehrere Zeilen in `backup-recipients.txt` = mehrere Empfänger (jeder kann allein entschlüsseln),
praktisch für einen Ersatzschlüssel. Ältere Sicherungen bleiben mit dem alten Schlüssel lesbar.
