# netmon-sonda

**Padá vám internet a operátor tvrdí, že „u nás je všechno v pořádku“?**

`netmon-sonda` je jednoduchý open-source nástroj pro Raspberry Pi (nebo jakýkoli Linux), který nepřetržitě hlídá vaši přípojku, **dokáže oddělit chybu domácí sítě od chyby poskytovatele (ISP)** a jedním příkazem vygeneruje přehledný **PDF protokol pro reklamaci**.

---

## Co sonda měří

- **Domácí brána (router)** – ping na výchozí bránu (automaticky zjištěna přes `ip route`). Tím se jednoznačně vyloučí problém na routeru nebo kabelu.
- **Externí servery** – výchozí cíle `1.1.1.1` (Cloudflare), `8.8.8.8` (Google DNS) a `seznam.cz` (odezva i ztrátovost paketů / packet loss).
- **DNS testy** – kontroluje překlad domén přes systémový DNS i nezávislý server `1.1.1.1`.
- **Automatický `traceroute` při výpadku** – uloží přesnou trasu a IP adresu uzlu, na kterém se provoz zastavil (příloha pro technika ISP).
- **Volitelný speedtest** – vypnutý ve výchozím nastavení, aby zbytečně nezatěžoval linku (lze zapnout v `config.json`).

---

## Co získáte na konci (PDF report)

Po 7–14 dnech měření vygenerujete PDF dokument připravený k odeslání na reklamační oddělení (O2, Vodafone, T-Mobile i lokální ISP):

- **Jasný verdikt** – zda chyba vznikala na straně ISP, v domácí síti, nebo v DNS.
- **Souhrnné statistiky** – dostupnost linky (%), počet incidentů, celková doba výpadků, průměrná odezva brány vs. internetu.
- **Graf průběhu odezvy a ztrátovosti paketů** v čase.
- **Graf výpadků podle hodiny dne** – okamžitě odhalí večerní přetížení (např. 19:00–22:00).
- **Tabulka všech incidentů** (začátek, konec, trvání, typ chyby, ztráta paketů).
- **Technická příloha s výpisy `traceroute`** pro síťového technika.

---

## Doporučené zapojení

> **Důležité:** Sondu (Raspberry Pi 3 / 4 / 5 nebo jiný Linux počítač) připojte **síťovým kabelem (Ethernet)** přímo k routeru, nikoliv přes Wi-Fi. Operátor pak nemůže výpadky svést na rušení bezdrátové sítě.

---

## Rychlá instalace (Raspberry Pi / Debian / Ubuntu)

```bash
git clone https://github.com/sesenee/netmon-sonda.git
cd netmon-sonda
bash install.sh --service
```

Skript `install.sh`:
1. doinstaluje chybějící systémové balíčky (`iputils-ping`, `traceroute`, `iproute2`, `fonts-dejavu-core`, `python3-venv`),
2. vytvoří Python virtuální prostředí `.venv` a nainstaluje knihovny z `requirements.txt`,
3. zkopíruje `config.example.json` do `config.json`,
4. provede jedno testovací měření,
5. s parametrem `--service` spustí sondu jako službu na pozadí (`systemd`), která se automaticky zapne i po restartu / výpadku proudu.

### Ruční spuštění bez služby

```bash
.venv/bin/python netmon.py --once        # jedno testovací měření
.venv/bin/python netmon.py --status      # rychlý přehled dat v databázi
.venv/bin/python netmon.py               # nepřetržité měření v terminálu
```

*(Samotný sběr dat v `netmon.py` funguje i v čistém Pythonu 3 bez doinstalovaných knihoven – `dnspython` je potřeba jen pro dotazy na konkrétní DNS server a `fpdf2` + `matplotlib` pro tvorbu PDF reportu.)*

---

## Vygenerování PDF reportu

```bash
.venv/bin/python report.py \
  --db data/netmon.db \
  --out reports/reklamace-internetu.pdf \
  --days 7 \
  --customer "Jan Novák" \
  --isp "Název operátora" \
  --address "Ulice 123, Město"
```

### Vyzkoušení nanečisto (demo data)

Nechcete čekat 7 dní, abyste viděli výsledný report? Vygenerujte si ukázkovou databázi:

```bash
.venv/bin/python demo.py --db data/demo.db --days 7
.venv/bin/python report.py --db data/demo.db --out reports/demo-reklamace.pdf --isp "Ukázkový ISP s.r.o."
```

---

## Užitečné příkazy pro správu služby

```bash
sudo systemctl status netmon       # stav služby
sudo journalctl -u netmon -f       # živé logy měření
sudo systemctl restart netmon      # restart po úpravě config.json
sudo systemctl disable --now netmon # zastavení a vypnutí po startu
```

---

## Konfigurace (`config.json`)

| Klíč | Výchozí | Popis |
|---|---|---|
| `interval_seconds` | `30` | Interval mezi měřicími cykly (v sekundách). |
| `gateway` | `"auto"` | IP adresa routeru, nebo `"auto"` pro automatickou detekci. |
| `targets` | `1.1.1.1`, `8.8.8.8`, `seznam.cz` | Externí cíle pro ping. |
| `packet_loss_degraded_pct` | `25.0` | Od jakého procenta ztráty paketů se stav označí jako `degraded`. |
| `traceroute_on_outage` | `true` | Automaticky spustit traceroute při výpadku nebo degradaci. |
| `traceroute_cooldown_seconds` | `300` | Minimální pauza mezi traceroute testy. |
| `speedtest_enabled` | `false` | Zapne periodický download test (doporučeno nechat vypnuté). |
| `retention_days` | `90` | Po kolika dnech mazat staré záznamy z databáze. |

---

## 3D tištěná krabička (STL)

Ve složce [`stl/`](stl/) najdete místo pro modely krabičky na Raspberry Pi (doporučený materiál PETG nebo ASA).

## Testy

```bash
python3 -m unittest discover -s tests -v
```

## Podpora projektu

Pokud vám sonda pomohla vyřešit reklamaci u operátora, můžete sem přidat svůj odkaz na *Buy Me a Coffee / Ko-fi* nebo hvězdičku na GitHubu.

## Licence

Tento projekt je šířen pod licencí [MIT](LICENSE).
