# green-code

Måler hvor mye energi og CO₂ et program bruker, og finner hvor i koden energien går.

- **Vercel** kjører API-et (FastAPI) og dashboardet.
- **Neon PostgreSQL** (via Vercel Marketplace) lagrer analyser og fungerer som jobbkø.
- **Workere** på egne maskiner henter jobber fra API-et, måler med RAPL og laster opp resultatene. De trenger ingen åpne porter.

```
Dashboard / CLI ──► Vercel (FastAPI) ──► Neon Postgres
                          ▲
                          │ henter jobber, laster opp målinger (HTTPS)
                          │
                   Intel-laptop (RAPL-worker)
```

## Mappestruktur

| Sti | Innhold |
|---|---|
| `api/index.py` | Hele API-et. Vercel ruter `/api/*` hit |
| `public/index.html` | Dashboard (statisk) |
| `worker/` | Python-pakken `greencode-worker`, uten eksterne avhengigheter |
| `deploy/` | systemd-filer for laptopen |

## API

| Metode | Sti | Token |
|---|---|---|
| GET | `/api/health` | – |
| POST | `/api/v1/analyses` | admin |
| GET | `/api/v1/analyses` | admin |
| GET | `/api/v1/analyses/{id}` | admin |
| GET | `/api/v1/workers` | admin |
| POST | `/api/v1/worker/claim` | worker |
| POST | `/api/v1/worker/heartbeat` | worker |
| POST | `/api/v1/worker/analyses/{id}/result` | worker |

Interaktiv dokumentasjon ligger på `/api/docs`.

Jobbkøen er tabellen `analyses`. `claim` bruker `FOR UPDATE SKIP LOCKED`, så flere workere kan spørre samtidig uten å få samme jobb. Tabellene opprettes automatisk ved første forespørsel.

Hvert `claim`-kall er også et livstegn: det oppdaterer `workers.last_seen_at`, og dashboardet viser tiden siden sist. Mens workeren måler, sender den `heartbeat` høyst én gang i minuttet, alltid mellom kjøringene og aldri mens målevinduet er åpent. En jobb i `running` uten livstegn i over en time settes tilbake i kø ved neste `claim`, og det skrives i `error`-feltet. Feiler opplastingen av et resultat, prøver workeren igjen med økende pause.

## API-tester

Testene kjører mot ekte Postgres og tømmer tabellene, så pek `DATABASE_URL` på en egen testdatabase (aldri produksjon eller en annen database du bruker):

```bash
docker run -d --rm --name greencode-testdb -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:5433:5432 postgres:17
pip install -r requirements-dev.txt
DATABASE_URL=postgresql://postgres@localhost:5433/postgres pytest tests
```

## Oppsett på Vercel

1. **Database:** I prosjektet på Vercel, gå til *Storage* → *Create Database* → *Neon*. Velg region Frankfurt (samme som funksjonene i `vercel.json`). Vercel legger inn `DATABASE_URL` automatisk.
2. **Tokens:** Lag to tilfeldige tokens og legg dem inn under *Settings* → *Environment Variables*:
   ```bash
   openssl rand -hex 32   # ADMIN_TOKEN: for deg og dashboardet
   openssl rand -hex 32   # WORKER_TOKEN: for laptopen
   ```
3. Valgfritt: `CARBON_G_PER_KWH` (standard 21) og `CARBON_ZONE` (standard `NO5`).
4. Deploy på nytt, og sjekk at `/api/health` viser `true` på alle tre.

## Oppsett på laptopen (Ubuntu Server)

```bash
# Bruker og installasjon
sudo useradd --system --create-home --home-dir /opt/greencode greencode
sudo -u greencode git clone https://github.com/eskmag/green-code /opt/greencode/src
sudo -u greencode python3 -m venv /opt/greencode/venv
sudo -u greencode /opt/greencode/venv/bin/pip install /opt/greencode/src/worker

# RAPL-tilgang og tjenester
sudo cp /opt/greencode/src/deploy/*.service /etc/systemd/system/
sudo mkdir -p /etc/greencode
sudo cp /opt/greencode/src/deploy/worker.env.example /etc/greencode/worker.env
sudo chown root:root /etc/greencode/worker.env && sudo chmod 600 /etc/greencode/worker.env
sudo nano /etc/greencode/worker.env      # lim inn WORKER_TOKEN og adressen
sudo systemctl enable --now greencode-rapl greencode-worker

# Sjekk
sudo -u greencode /opt/greencode/venv/bin/greencode-worker info
journalctl -u greencode-worker -f
systemd-analyze security greencode-worker   # bør gi en lav risikoscore
```

Tjenesten stenger privat nettverk (`IPAddressDeny`), så koden som måles ikke når ruteren eller andre maskiner hjemme. DNS må gå via systemd-resolved (`127.0.0.53`), som er standard på Ubuntu Server. Sjekk med `resolvectl status`.

For stabile målinger:

```bash
sudo apt install linux-tools-common linux-tools-$(uname -r)
sudo cpupower frequency-set -g performance
# Lokket kan lukkes: sett HandleLidSwitch=ignore i /etc/systemd/logind.conf
```

## Måle lokalt uten API (fase 1)

```bash
pip install -e worker
greencode-worker info
greencode-worker measure "python3 -c 'sum(range(10**7))'" -n 5 --idle 5
```

På Mac og andre maskiner uten RAPL brukes et grovt estimat (CPU-tid × watt per kjerne). Det er bare ment for utvikling.

## Sikkerhet

Workeren kjører kode fra repoene du legger i køen. Derfor:

- Bare den som har `ADMIN_TOKEN` kan legge inn analyser. Bare `WORKER_TOKEN` kan hente jobber og laste opp resultater, og bare til jobber den selv har.
- Bare offentlige `https://`-repoer godtas, uten brukernavn eller passord i adressen. `ref` må være et vanlig gren- eller tagnavn. Workeren sjekker begge på nytt og kloner med bare https, uten undermoduler.
- Koden som måles får et renset miljø uten tokens. Workerprosessen er ikke-dumpbar, så tokenet kan ikke leses fra `/proc` av koden den starter. `worker.env` eies av root og leses bare av systemd.
- Tidsavbrudd dreper hele prosessgruppen, så ingen prosesser blir hengende igjen og bruker strøm under neste måling.
- Workeren følger aldri HTTP-videresendinger (de ville tatt med tokenet) og nekter `http://` utenom localhost.
- systemd-tjenesten kjører som egen bruker uten capabilities, med skrivebeskyttet system, filtrerte systemkall, minnegrense og uten tilgang til privat nettverk.
- API-et mellomlagrer aldri svar, sender ikke innsendte verdier tilbake i feilmeldinger, og har `/api/docs` av i produksjon (`ENABLE_API_DOCS=1` slår det på lokalt).
- Dashboardet har en streng Content-Security-Policy, så et XSS-hull ikke kan sende admin-tokenet ut.

**Kjent begrensning fram til fase 2:** koden som måles kjører som samme bruker som workeren. Den kan dermed nå internett og lese det workeren kan lese. Docker med `--network none` og egen bruker løser dette. Fram til da: legg bare inn kode du stoler på.

## Veikart

- [x] Måling med RAPL, tomgangsfratrekk, median og spredning
- [x] API, jobbkø og dashboard på Vercel
- [ ] Docker-sandkasse
- [ ] Profilering med py-spy og energi per funksjon
- [ ] Semgrep-regler og forbedringsforslag
- [ ] Karbonintensitet fra Electricity Maps
- [ ] Trend per commit og GitHub Action

## Tester

```bash
cd worker && pip install -e '.[dev]' && pytest
```
