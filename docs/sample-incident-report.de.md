<!-- German draft: John reviews this text before it is published. -->
# Störungsbericht: Stripe-Webhooks nach Änderung des Signing Secrets abgelehnt

**Kunde:** Example Shop GmbH · **Referenz:** INC-1042 · **Status:** behoben · **Erstellt:** 04.12.2026

## Zusammenfassung

Am 4. Dezember 2026 zwischen 09:12 und 09:47 Uhr UTC wurden Zahlungsbenachrichtigungen von Stripe an Ihren
Webhook-Endpunkt `/webhooks/stripe` mit HTTP 400 (`signature_mismatch`) abgelehnt. Ursache war ein Signing Secret,
das bei Stripe erneuert (rotiert), in Ihrer Konfiguration aber nicht aktualisiert worden war. Nach dem Eintragen des
neuen Secrets wurden die Zustellungen wieder angenommen.

## Auswirkung

- Betroffen: `payment_intent.succeeded`-Ereignisse zu 14 Bestellungen in diesem Zeitraum. Keines wurde bei der
  ersten Zustellung verarbeitet.
- Nicht betroffen: die Zahlungen selbst. Stripe hat das Geld wie gewohnt eingezogen; nur die Benachrichtigung an
  Ihr System wurde abgewiesen.
- Es gingen keine Daten verloren und nichts wurde doppelt verarbeitet. Stripe wiederholt fehlgeschlagene
  Zustellungen, und die 14 Ereignisse wurden nach der Korrektur angenommen.

## Ursache

Stripe signiert jeden Webhook mit dem Signing Secret des jeweiligen Endpunkts (`whsec_…`). Bei Ihnen war ein älteres,
rotiertes Secret hinterlegt. Die von uns berechnete Signatur stimmte deshalb nicht mit der im Header
`Stripe-Signature` überein, und die Anfrage wurde abgewiesen, bevor ihr Inhalt verwendet wurde. Das ist das
vorgesehene, sichere Verhalten.

## Belege

Alle Zeiten in UTC. Aus dem Zustellungsprotokoll und der Diagnose des Desks (Zustellung 1, Vorfall INC-1042):

- 09:12:04: `POST /webhooks/stripe` lieferte `HTTP 400 signature_mismatch`.
- Erneute Prüfung der Signatur mit dem aktuellen Secret: keine Übereinstimmung.
- Letzte Zustellungen an `/webhooks/stripe`: Die einzige erfasste Zustellung bestand die Signaturprüfung nicht.
- Ausgeschlossen: eine geänderte Nutzlast (der Inhalt wurde nie gelesen) und ein Fehler in unserem Handler
  (wurde nie erreicht).

In diesem Beispiel begannen die Fehler zum Zeitpunkt der Secret-Rotation bei Stripe; dieser Ablauf stammt aus der
Schilderung des Kunden, nicht aus den Aufzeichnungen des Desks.

## Behebung

1. 09:41 Uhr: Sie haben das aktuelle Signing Secret dieses Endpunkts (gleicher Modus, live) aus dem
   Stripe-Dashboard in Ihre Konfiguration übernommen.
2. 09:47 Uhr: Die ausstehenden Ereignisse wurden aus dem Dashboard erneut gesendet und angenommen (HTTP 200).
   Alle 14 Bestellungen wurden verarbeitet.

## Vorbeugung

- Secrets mit der Überlappungsfrist von Stripe rotieren: zuerst das neue Secret in der Konfiguration eintragen,
  dann das alte stilllegen.
- Test- und Live-Secrets getrennt halten, jeweils eines pro Endpunkt.
- Bei mehreren HTTP-400-Antworten in Folge am Webhook-Endpunkt alarmieren, damit eine solche Änderung innerhalb
  weniger Minuten auffällt.
- Wir führen diese Prüfung in unserem Runbook, damit der nächste Fall in fünf Minuten eingegrenzt ist.

*Erstellt aus der Nachstellung einer rotierten Stripe-Signing-Secret-Änderung im Desk (Testdaten, kein
Produktivkunde).*
