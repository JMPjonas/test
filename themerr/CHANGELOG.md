# 0.1.2

- Bevarer Themerrs oprindelige same-origin-referrerpolitik i HTML-dokumentet,
  så browserens navigationsformularer fungerer gennem Home Assistant.
- Tilføjer en læsebaseret forbindelseskontrol uden kontofelter eller hemmeligheder.
- Normal SIGTERM ved stop/backup rapporteres som normal afslutning.

# 0.1.1

- Retter kontoopsætning og andre formularer gennem Home Assistant Cloud.
- Håndterer Home Assistants `Referrer-Policy: no-referrer` med streng kontrol af
  browserens Origin og ingress-værten. Native CSRF og sessionskontrol bevares.
- Bruger den videresendte offentlige vært til native HTTPS-adressekontrol.

# 0.1.0

- Første ARM64/AMD64-app med officiel Themerr, vedvarende opsætning og HA-ingress.
