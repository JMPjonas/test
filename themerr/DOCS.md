# Themerr

Start appen, vælg **Åbn webbrugerflade** og tryk **Åbn Themerr**.
Opret din egen Themerr-administrator og tilføj din Jellyfin-server på Servers.

Brug interne Home Assistant-app-adresser til forbindelsen mellem de to apps.
Themerrs connector-katalog bruger HTTP-port 9495 på det interne netværk.
Administratorbrugerfladen bruger HTTPS-port 9494 bag Home Assistant-ingress.
Ingen af portene publiceres på hjemmenetværket som standard.

Hver film skal ligge i sin egen mappe for at kunne få sin egen temafil.
Samlinger bruger Jellyfins egne samlingsmapper. Appen flytter ingen mediefiler.
Eksisterende temamusik overskrives ikke med standardindstillingerne.

Gem en Home Assistant-backup af appen, inklusive dens private data og app-konfiguration,
før du afinstallerer eller flytter den. Forbindelser er krypteret med en nøgle i
privat app-data; nøglen skal bevares sammen med opsætningen.

Dette er en lokalt bygget app omkring officiel Themerr, ikke en officiel HA-app.
