# 0.2.3

- Viser læsebaseret kontrol af mediemappens sti og tilgængelighed i den private administratorvisning.

# 0.2.2

- Flyttefunktionen understøtter root-ejede mediediske uden at ændre deres ejerskab.
- Native Themerr kører fortsat som den normale bruger uden ekstra rettigheder.
- Webbrugerfladen kører fortsat uden systemrettigheder. Et HA-adminbestilt job udføres af en separat proces ved appgenstart og afsluttes efter dette ene job, højst 30 minutter.
- Sletter aldrig filer eller mapper på mediedisken, heller ikke prøvefiler, genererede NFO-filer eller tomme mapper ved tilbagerulning.

# 0.2.1

- Afprøver brugerstatus-API direkte med uændrede værdier, før filer flyttes.
- En fejl i Jellyfins Swagger-generator blokerer ikke længere forhåndsvisning.

# 0.2.0

- Tilføjer en HA-administratorfunktion til at samle film i egne mapper.
- Midlertidig adgang til medielageret. Funktionens filstier er låst til Film-mappen.
- Laver flytteliste, kontrolaftryk, journal og backup af metadata/brugerstatus.
- Kræver en verificeret prøveflytning før resten og kontrollerer alle brugeres status efter scanning.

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
