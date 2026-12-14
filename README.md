# Themerr til Home Assistant Green

En selvstændig Home Assistant-app omkring den officielle ARM64/AMD64-udgave af
[Themerr](https://github.com/Themerr/Themerr). Der kræves ingen ekstra computer.
Appen er et privat udviklet integrationslag, ikke en officiel Home Assistant-app.

Tilføj dette lager under **Indstillinger → Apps → Appbutik → Lagre**:

```
https://github.com/JMPjonas/test#themerr-green
```

Installer **Themerr til Green**, start den, og vælg **Åbn webbrugerflade**.
Startsidens link åbner Themerr i hele browservinduet. Themerr tillader med vilje
ikke indlejring. Opret først din egen administrator i Themerr. Adgangskoden
opbevares af Themerr; skriv den ikke i GitHub, logfiler eller en chat.

## Jellyfin

Tilføj Jellyfin på Themerrs Servers-side. Brug Jellyfins interne Home Assistant
app-adresse og en API-nøgle oprettet i Jellyfins administrationspanel. Angiv
Themerrs interne app-adresse med port **9495** som connector-adresse. Det konkrete
interne værtsnavn vises af Home Assistant efter installation.

Themerr installerer sin matchende Jellyfin-connector og kan genstarte Jellyfin,
når der ikke afspilles. Den gamle Themerr-jellyfin-plugin er udfaset. Den nye
connector håndterer temafiler i Jellyfins mapper; denne app får derfor ingen
direkte adgang til HDD'en eller til Home Assistant-konfigurationen.

**Film skal ligge i hver sin mappe.** Film placeret direkte i en fælles mappe
kan ikke få hver sin `theme.mp3`. Flyt ikke automatisk et eksisterende bibliotek:
stiskift kan påvirke Jellyfin-identifikation og set-status. Samlinger kan få
temaer i Jellyfins egne samlingsmapper. Tilgængelige temaer afhænger af ThemerrDB
og den eksterne lydkilde; installation garanterer ikke musik til enhver film.

## Drift og sikkerhed

- Officielt Themerr-image er fastlåst med SHA-256 og understøtter aarch64/amd64.
- Native administratorlogin, CSRF, HTTPS og framebeskyttelse bevares.
- Home Assistants `no-referrer` håndteres med streng kontrol af browserens Origin
  mod den betroede ingress-vært, før native Themerr modtager en tilsvarende Referer.
- Home Assistant-ingress er obligatorisk; ingen porte publiceres som standard.
- Indstillinger/database/certifikater gemmes i `/config`. Krypteringsnøglen og
  den kortvarige opsætningsnøgle ligger separat i privat `/data/secrets`.
- Bevar **begge** mapper ved backup. Ellers kan gemte forbindelser ikke dekrypteres.
- Eksisterende musik overskrives ikke. Opstart udløser ikke fuld scanning;
  planlagte scanninger er aktiveret med 24 timers interval.
- Appen starter som root alene for ejerskab på sine egne mapper og kører
  derefter som uid/gid 1000 uden ekstra Linux-grupper.
- Ingen Supervisor-API, Docker-socket, værtsnetværk eller fuld adgang kræves.

## Kontrol

```
python3 -m unittest discover -s tests -v
python3 tests/smoke_native.py /absolut/sti/til/officiel/themerr
```

Den anden kontrol bruger en midlertidig testkonto og ingen rigtig Jellyfin-server.
En vellykket AMD64-kontrol erstatter ikke kontrol af opstart på den fysiske Green.

## Opdateringer

Opdater image-digest og appversion efter gennemgang/test af en ny Themerr-version.
Der hentes ikke vilkårlige nye containerudgaver ved genstart.

Wrapper-koden er MIT-licenseret. Themerr og dens image distribueres af deres egne
udviklere og beholder deres respektive licenser.
