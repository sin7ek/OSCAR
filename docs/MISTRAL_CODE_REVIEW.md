# MISTRAL\_CODE\_REVIEW.md — Onafhankelijke code review van OSCAR, versie 2

**Reviewer:** Vibe (Mistral), onafhankelijk van de primaire ontwikkelassistent  
**Datum:** 29 november 2026  
**Repository:** sin7ek/OSCAR @ `main`  
**Scope:** volledige codebase: 128 Python-bestanden, 20.847 regels broncode in `src/oscar/` (64 modules), 65 testbestanden, Dockerfile, compose-bestanden, CI-workflows. Statische analyse, patroon-scans en compileercheck; de testsuite kon in de review-omgeving niet worden gedraaid (geen `pip install`), maar CI (`.github/workflows/tests.yml`) dekt dit per push.  
**Karakter van de review:** uitsluitend lezen; er is niets gewijzigd in de repository.  
**Context:** tweede all-in review. De eerste review (20 november 2026, 37 bronmodules, 12.048 regels) wordt hieronder integraal opgevolgd.

## Samenvatting

De codebase is in negen dagen bijna verdubbeld (12.048 → 20.847 regels; 37 → 64 modules) met grote nieuwe onderdelen: **track recovery**, **onafhankelijke CTDB-verificatie**, **CD-Extra data-sessies**, **cover art**, **cleanup**, **DriveFit-history**, **auto-rip** en **live rip-voortgang met Stop-actie**. De codekwaliteit houdt over de hele linie het hoge, expliciet defensieve niveau van de eerste review vast, en de nieuwe destructieve module (`cleanup.py`) is veiliger gebouwd dan menig commercieel product dat soort functionaliteit doet. Er zijn **geen blokkerende problemen en geen security-problemen op fundamenteel niveau**. De enige concrete latente bug uit review 1 is helaas nog niet opgepakt, en de technische schuld concentreert zich zichtbaar in `web.py` (4.514 regels) en ontbrekende ontwikkelaarstooling.

## Opvolging van review 1 (20 november 2026)


| #   | Bevinding review 1                                                                      | Status                                                                                                                               |
| --- | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | `_atomic_json` laat deterministische `.tmp` achter die volgende schrijfacties blokkeert | **NOG OPEN** — code ongewijzigd (`ripping.py` regel 289-296), en de functie is intussen nóg criticaler: meer modules schrijven state |
| 2   | `ripping._JOBS` groeit onbeperkt in geheugen                                            | **NOG OPEN** — geen pruning, geen TTL (regel 27, 489)                                                                                |
| 3   | `staging_root()` blacklist te smal                                                      | **NOG OPEN** — nog steeds alleen `/` en `/config` geweerd (regel 186-193)                                                            |
| 4   | `web.py` te groot als Python-string                                                     | **VERERGERD** — 2.738 → 4.514 regels; `innerHTML`-gebruik 1 → 2                                                                      |
| 5   | Geen lint/type-checking geconfigureerd                                                  | **NOG OPEN** — geen `ruff`/`mypy` in `pyproject.toml` of CI                                                                          |
| 6   | Verificatie-evidence is log-parsing van één bron                                        | **Aangepakt én verbeterd** — er is nu échte onafhankelijke CTDB-verificatie naast het cyanrip-log                                    |


## Beoordeling van de nieuwe code

### `ripping.py` — live voortgang, Stop, geselecteerde tracks (goed)

De omzetting van `subprocess.run` naar `Popen` voor live voortgang/ETA is netjes gedaan: process-registratie onder `_LOCK`, `kill()` + `wait()` bij timeout, Stop-verzoek vóór start én na extractie gecontroleerd, en de fake-runner voor tests blijft dezelfde injectiecontract houden. Geselecteerde tracks (`-l`) krijgen terecht een eigen `partial_diagnostic`-status die expliciet niet publicatie-eligible is. CD-Extra-capture-falen verandert de ripstatus nooit, alleen de warning. Vlekkeloos.

### `ctdb_verification.py` — onafhankelijke verificatie (indrukwekkend)

Strikte XML-parse met namespace-check, 1 MB-outputplafond en expliciete `<!DOCTYPE>`-blokkering (XXE afgedekt). De CUE-layout-validator voor cyanrip's split-pregaps is bijzonder grondig: volgorde-, index- en PREGAP/POSTGAP-eliminatie, en de reconstructie van de volledige fysieke CD-Extra-TOC uit de data-track-geometrie in het log (met ellenlange consistentiechecks: LSN-berekeningen, frames\*2352, pregap = leadout-150). Dit is het niveau van een verificatie-framework, niet van een hobbytool.

### `cleanup.py` — eerste echt destructieve module (zeer defensief)

Omdat OSCAR nu ook verwijderen kan, is dit het belangrijkste nieuwe risicogebied, en het is uitstekend ingedekt: `shutil.rmtree.avoids_symlink_attacks`-check als harde vereiste, tomb + `rename_noreplace` vóór elke recursieve verwijdering, fingerprint-herverificatie tegen de scan ("Selection changed since scan"), live-worker-check, en een `cleanup_events`-journaal in SQLite. `danger_remove()` beperkt doelen tot staging, `old-publications` en interrupt-tombs, en weigert expliciet alles wat het live Archive overlapt. Beide bevestigingsstrings (`CLEAN_SELECTED_OSCAR_ITEMS` / `DELETE_SELECTED_OSCAR_FOLDERS`) zijn API-vereisten, niet alleen UI-toestanden.

### `cover_art.py` (goed)

Host-whitelist (coverartarchive, archive.org, Discogs-imagehosts), redirect-validatie via dezelfde whitelist (voorkomt een redirect naar `file://` of interne hosts), 8 MB-cap, PIL-decompressionbombplafond (24 MP), EXIF-transpositie, en alleen stil beeld. Nieuwe dependency Pillow is terecht en versiegeklemd (`>=10.4,<13`).

### `track_recovery.py` en `external_verification.py` (goed)

Track recovery eist een onafhankelijke `trackverify -R`-run met geparseerde CRC-tabel, weigert symlinks en kopieert echte FLAC's; de standalone externe verificatie-CLI valideert nummering/totalen strikt en weigert symlink-albums.

### `auto_rip.py` (goed, één kanttekening)

De insertion-monitor hanteert een correct armed-state-machine (lege lade gezien → audio-twee keer stabiel waargenomen → pas dan start), respecteert de concurrency-cap en start alleen via de officiële Go-controller. De conditie dat hij *alleen* draait als `OSCAR_ENABLE_RIPPING=1` én de drive expliciet `auto_rip_on_insert` heeft én een offset heeft, is precies goed.

### API-laag (goed, één verrassing)

106 endpoints; alle rip-, publish- en cleanup-endpoints lopen door `_rip_auth` met token of de trusted-UI-checks (private IP, same-origin, `sec-fetch-site`). **Kanttekening:** `_rip_auth` heeft nu een `require_ripping`-parameter die standaard `True` is. De cleanup-endpoints erven die default: als `OSCAR_ENABLE_RIPPING` uitstaat, kan ook opruimen niet. Vermoedelijk bewust ("alles achter dezelfde vlag"), maar het is een verrassende koppeling: iemand die alleen wil opruimen zonder rip-vlag moet de rip-vlag aanzetten. Overweeg dit expliciet te documenteren of `require_ripping=False` mee te geven als cleanup onafhankelijk moet werken.

## Nieuwe bevindingen

### N1. `_atomic_json` is nog steeds de enige latente bug — en nu zwaarder wegend — Prioriteit: hoog

Zelfde code als in review 1: deterministische `.tmp`-naam, `open(..., "x")`, geen cleanup bij falen. Eén mislukte write blokkeert elke volgende statusschrijfactie van dat job met `FileExistsError`. Nieuwe relevantie: het aantal plekken dat vertrouwt op `state.json` is gegroeid (DriveFit-history, working titles, CTDB-automatic, track recovery lezen het). Fix blijft: `mkstemp`-patroon uit `settings.save_settings()` hergebruiken, of `finally: temp.unlink(missing_ok=True)`.

### N2. Geen dependency-lockfile of hash-pinning — Prioriteit: middel (nieuw)

`pyproject.toml` heeft alleen bereikbeperkingen (`fastapi>=0.115,<1` enz.) en de Dockerfile doet `pip install .` zonder lockfile. Voor een *archival* tool, waar de eigenlijk belofte is "over tien jaar nog reproduceerbaar", verdient de container een lockfile (bijv. `pip-compile`/`uv lock`) plus de SBOM die `docs/THIRD_PARTY.md` al aankondigt als verplichting vóór een stabiele release. Nu kan een rebuild volgende maand stilletjes andere versies bevatten dan de build die je vandaag hebt geverifieerd.

### N3. Privé-functies als de-facto publieke API — Prioriteit: laag (nieuw)

Overal worden `_`-prefix-functies over modulegrenzen hergebruikt: `ctdb_verification` roept `verification._file_readonly`, `cleanup` roept `archive_audit._sha256` en `archive_publish._rename_noreplace`, `cover_art` roept `discogs_readonly._get`. Het werkt, maar de underscore belooft "intern" terwijl het contractjuist door andere modules wordt afhankelijk. Hernoem deze grensoverstijgende helpers naar publieke namen zodra er toch een keer iets aan het bestand verandert; dit is precies het soort drift dat ruff-regels (n1 van review 1: lint-config) automatisch zichtbaar maakt.

### N4. `web.py`: 4.514 regels in één string — Prioriteit: middel (verergerd)

Het is inmiddels het grootste bestand van het project en gegroeid van 2.738 naar 4.514 regels. Het hergebruikte argument uit review 1 geldt versterkt: niet te linten, niet te testen, niet te diffen. Overweeg minimaal extractie van de JavaScript-blokken naar statische bestanden. Ook nu: 2 `innerHTML`-plaatsen terwijl de UI externe data rendert, en nog steeds geen `Content-Security-Policy`-responsheader.

### N5. Review-1-bevindingen 2, 3 en 5 onveranderd — Prioriteit: middel

`_JOBS`-pruning, `staging_root`-exclusie en lint/type-checking zijn onopgepakt. Vooral ruff/mypy is in een codebase van 21.000 regels met 65 testbestanden inmiddels goedkoper dan ochtendkoffie; het wekelijkse mergetempo waarin dit project groeit maakt automatische consistentie-controle alleen maar waardevoller.

## Positieve vermeldingen

- De race-conditie-trends die ik in review 1 nog aanstipte (stop-verzoeken, insertion-tellers, tomb-voor-verwijdering) zijn nu expliciet en correct uitgewerkt met locks en statusmachines.
- DriveFit-history schrijft bewust "een database-uitval mag een geslaagde extractie nooit tot falen maken" — de juiste prioriteit.
- `danger_remove` dwingt `path.resolve() == path` (geen symlink-paden) en beschermt het live Archive via `samefile`-vergelijking inclusief ouders.
- De trusted-UI-checks zijn met de tijd strenger geworden, niet slapper.
- De grens tussen "cyanrip-log-evidence" en "onafhankelijke verificatie" blijft door de hele keten terminologisch zuiver, ook in warnings en UI-teksten.

## Conclusie

Geen blokkades. Het project heeft in negen dagen de moeilijkste sprong gemaakt die een archival tool kan maken — van "ript en verifieert" naar "verifieert onafhankelijk, herstelt, ruimt op en automatiseert" — zonder één security-regressie die ik kan vinden. De enige echte bug (`_atomic_json`) staat er nog precies zo bij als op 20 november en is inmiddels het waard om als eerste kleine PR te fixen. Daarna: lockfile + SBOM (N2), dan lint-tooling, dan `web.py`.

*Review gemaakt met Vibe Work (Mistral). Er is bij het tot stand komen van deze review niets geschreven naar de repository.*
