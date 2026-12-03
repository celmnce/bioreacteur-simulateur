import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.thingspeak.com"
FREE_MIN_INTERVAL_S = 15          
FREE_YEARLY_MESSAGES = 3_000_000 
BULK_MAX_ENTRIES = 960            


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_recipe(source: str) -> dict:
    """Charge la recette depuis un fichier local ou une URL (GitHub Pages)."""
    if re.match(r"https?://", source):
        with urllib.request.urlopen(source, timeout=10) as resp:
            return json.load(resp)
    with open(source, encoding="utf-8") as f:
        return json.load(f)


def load_env_file(path: str) -> int:

    if not os.path.isfile(path):
        return 0
    count = 0
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
                count += 1
    return count


def env_key_name(reactor_id: str) -> str:
    return "THINGSPEAK_WRITE_KEY_" + re.sub(r"[^A-Z0-9]", "_", reactor_id.upper())


def trapezoid(t_min: float, duration_min: float) -> float:
    if duration_min <= 0 or t_min < 0 or t_min > duration_min:
        return 0.0
    ramp = duration_min / 4
    return min(1.0, t_min / ramp, (duration_min - t_min) / ramp)


class Param:
    def __init__(self, spec: dict):
        self.key = spec["key"]
        self.field = int(spec["field"])
        self.setpoint = float(spec["setpoint"])
        sim = spec.get("sim", {})
        self.noise = float(sim.get("noise", 0.0))
        self.reversion = float(sim.get("reversion", 0.3))
        self.decimals = int(sim.get("decimals", 2))
        self.lo = float(sim.get("physical_min", -1e9))
        self.hi = float(sim.get("physical_max", 1e9))
        exc = sim.get("excursion", {})
        self.exc_delta = float(exc.get("delta", 0.0))
        self.exc_duration = float(exc.get("duration_min", 0))
        self.exc_period = float(exc.get("period_min", 0))   # 0 = jamais planifiée
        self.exc_offset = float(exc.get("offset_min", 0))
        self.forced_start_min = None
        self.value = None

    def force_excursion(self, now: datetime) -> None:
        if self.exc_duration and self.exc_delta:
            self.forced_start_min = now.timestamp() / 60
        else:
            log(f"  ! '{self.key}' n'a pas de profil d'excursion dans la recette")

    def excursion_factor(self, now: datetime) -> float:
        now_min = now.timestamp() / 60
        factor = 0.0
        if self.exc_period > 0:
            factor = trapezoid((now_min - self.exc_offset) % self.exc_period, self.exc_duration)
        if self.forced_start_min is not None:
            factor = max(factor, trapezoid(now_min - self.forced_start_min, self.exc_duration))
        return factor

    def step(self, now: datetime) -> float:
        target = self.setpoint + self.exc_delta * self.excursion_factor(now)
        if self.value is None:           # premier point : on part de la cible
            self.value = target
        else:                            # régulation : retour progressif vers la cible
            self.value += self.reversion * (target - self.value)
        self.value += random.gauss(0, self.noise)
        self.value = min(self.hi, max(self.lo, self.value))
        return round(self.value, self.decimals)


class Reactor:
    def __init__(self, spec: dict):
        self.id = spec["id"]
        self.channel_id = spec.get("channel_id")
        self.params = [Param(p) for p in spec["parameters"]]
        self.write_key = os.environ.get(env_key_name(self.id))
        fields = [p.field for p in self.params]
        if len(fields) != len(set(fields)) or not all(1 <= f <= 8 for f in fields):
            raise ValueError(f"{self.id} : champs invalides {fields} (1 à 8, uniques)")

    def param(self, key: str) -> Param:
        for p in self.params:
            if p.key == key:
                return p
        raise KeyError(f"{self.id} : paramètre inconnu '{key}'")

    def sample(self, now: datetime, fault_prob: float) -> dict:
        fields = {}
        for p in self.params:
            value = p.step(now)
            if fault_prob and random.random() < fault_prob:
                continue
            fields[f"field{p.field}"] = value
        return fields


def http_post(url: str, body: bytes, content_type: str, retries: int = 2) -> str:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode()
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == retries:
                raise
            log(f"  ! erreur réseau ({e}), nouvel essai dans 5 s")
            time.sleep(5)
    return ""


def write_point(reactor: Reactor, fields: dict) -> bool:
    payload = {"api_key": reactor.write_key, **fields}
    body = urllib.parse.urlencode(payload).encode()
    result = http_post(f"{API}/update", body, "application/x-www-form-urlencoded")
    return result.strip() not in ("", "0")


def write_bulk(reactor: Reactor, updates: list) -> bool:
    body = json.dumps({"write_api_key": reactor.write_key, "updates": updates}).encode()
    url = f"{API}/channels/{reactor.channel_id}/bulk_update.json"
    result = http_post(url, body, "application/json")
    return '"success":true' in result.replace(" ", "")

def ready_reactors(reactors: list, dry_run: bool) -> list:
    if dry_run:
        return reactors
    ok = []
    for r in reactors:
        if not r.channel_id:
            log(f"{r.id} ignoré : channel_id absent de la recette")
        elif not r.write_key:
            log(f"{r.id} ignoré : variable {env_key_name(r.id)} non définie")
        else:
            ok.append(r)
    return ok


def run_live(reactors, args) -> int:
    if args.interval < FREE_MIN_INTERVAL_S + 1 and not args.dry_run:
        log(f"Intervalle relevé à {FREE_MIN_INTERVAL_S + 1} s (limite ThingSpeak gratuite)")
        args.interval = FREE_MIN_INTERVAL_S + 1

    if not args.once:
        per_year = len(reactors) * (86400 / args.interval) * 365
        log(f"Consommation si lancé en continu : ~{per_year / 1e6:.2f} M messages/an "
            f"(quota gratuit : {FREE_YEARLY_MESSAGES / 1e6:.0f} M)")
        if per_year > FREE_YEARLY_MESSAGES:
            log("  ! Ne le laisse pas tourner 24h/24 à cet intervalle.")

    end = time.time() + args.duration * 60 if args.duration else None
    errors = 0
    while True:
        now = datetime.now(timezone.utc)
        for r in reactors:
            fields = r.sample(now, args.fault_prob)
            if args.dry_run:
                log(f"{r.id} {fields}")
                continue
            try:
                ok = write_point(r, fields)
                log(f"{r.id} {'OK ' if ok else 'REFUSÉ'} {fields}")
                errors += 0 if ok else 1
            except Exception as e:  
                log(f"{r.id} ÉCHEC : {e}")
                errors += 1
        if args.once or (end and time.time() >= end):
            return 1 if errors else 0
        time.sleep(args.interval)


def run_backfill(reactors, args) -> int:
    now = datetime.now(timezone.utc)
    n = int(args.backfill_hours * 3600 / args.step)
    start = now - timedelta(seconds=n * args.step)
    errors = 0
    for r in reactors:
        updates = []
        for i in range(n):
            t = start + timedelta(seconds=i * args.step)
            entry = r.sample(t, args.fault_prob)
            entry["created_at"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")
            updates.append(entry)
        log(f"{r.id} : {len(updates)} points générés de {start:%d/%m %H:%M} à {now:%d/%m %H:%M} UTC")
        if args.dry_run:
            for u in updates[:3]:
                log(f"  {u}")
            continue
        for k in range(0, len(updates), BULK_MAX_ENTRIES):
            chunk = updates[k:k + BULK_MAX_ENTRIES]
            ok = write_bulk(r, chunk)
            log(f"  lot de {len(chunk)} : {'OK' if ok else 'REFUSÉ'}")
            errors += 0 if ok else 1
            if k + BULK_MAX_ENTRIES < len(updates):
                time.sleep(FREE_MIN_INTERVAL_S + 1)
    return 1 if errors else 0


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Simulateur de bioréacteurs vers ThingSpeak")
    ap.add_argument("--recipe", default=os.path.join(here, "..", "docs", "recipe.json"),
                    help="chemin local ou URL de la recette JSON")
    ap.add_argument("--interval", type=float, default=30, help="secondes entre deux envois")
    ap.add_argument("--duration", type=float, default=0, help="minutes de fonctionnement (0 = infini)")
    ap.add_argument("--once", action="store_true", help="un seul envoi puis arrêt (cron)")
    ap.add_argument("--fault-prob", type=float, default=0.0,
                    help="probabilité de défaut capteur par mesure (ex. 0.02)")
    ap.add_argument("--excursion", action="append", default=[], metavar="ID:PARAM",
                    help="déclenche une excursion maintenant, ex. BR-201:ph (répétable)")
    ap.add_argument("--only", action="append", default=[], metavar="ID",
                    help="ne simuler que ce(s) bioréacteur(s)")
    ap.add_argument("--backfill-hours", type=float, default=0,
                    help="pré-remplir N heures d'historique puis s'arrêter")
    ap.add_argument("--step", type=float, default=120, help="pas du pré-remplissage (s)")
    ap.add_argument("--seed", type=int, help="graine aléatoire (résultats reproductibles)")
    ap.add_argument("--dry-run", action="store_true", help="affiche sans rien envoyer")
    ap.add_argument("--env-file", default=os.path.join(here, "..", ".env"),
                    help="fichier contenant les clés d'écriture (défaut : .env à la racine)")
    args = ap.parse_args()

    loaded = load_env_file(args.env_file)
    if loaded:
        log(f"{loaded} variable(s) chargée(s) depuis {os.path.basename(args.env_file)}")

    if args.seed is not None:
        random.seed(args.seed)

    recipe = load_recipe(args.recipe)
    reactors = [Reactor(s) for s in recipe["bioreactors"]]
    if args.only:
        reactors = [r for r in reactors if r.id in args.only]

    now = datetime.now(timezone.utc)
    by_id = {r.id: r for r in reactors}
    for item in args.excursion:
        rid, _, key = item.partition(":")
        if rid not in by_id:
            log(f"Excursion ignorée : bioréacteur inconnu '{rid}'")
            continue
        by_id[rid].param(key).force_excursion(now)
        log(f"Excursion forcée sur {rid}:{key}")

    reactors = ready_reactors(reactors, args.dry_run)
    if not reactors:
        log("Aucun bioréacteur prêt (vérifie channel_id et clés d'écriture).")
        return 2

    try:
        if args.backfill_hours:
            return run_backfill(reactors, args)
        return run_live(reactors, args)
    except KeyboardInterrupt:
        log("Arrêt demandé.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
