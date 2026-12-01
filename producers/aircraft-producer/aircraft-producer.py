import os
import time
import json
import logging
import requests
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus
from datetime import datetime, timezone
from kafka import KafkaProducer
from sqlalchemy import create_engine, text

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Configuration
KAFKA_BOOTSTRAP_SERVERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
ROTATION_DELAY = int(os.getenv("ROTATION_DELAY", "10"))  # secondes entre chaque zone en rotation

# TimescaleDB : utilisée uniquement pour publier le statut des sources (table service_status)
TIMESCALE_HOST     = os.getenv("TIMESCALE_HOST")
TIMESCALE_PORT     = os.getenv("TIMESCALE_PORT")
TIMESCALE_NAME     = os.getenv("TIMESCALE_NAME")
TIMESCALE_USER     = os.getenv("TIMESCALE_USER")
TIMESCALE_PASSWORD = os.getenv("TIMESCALE_PASSWORD")

# ─── Sources ADS-B ───────────────────────────────────────────────────────────
# adsb.fi  : source principale (limite publique : 1 requête/s, pas de quota journalier)
# adsb.lol : réserve (500 requêtes/jour/IP sans clé) — utilisée seulement quand adsb.fi est en pause
# Les deux renvoient le même format JSON (clé "ac", champs compatibles ADSBexchange v2).
PRIMARY_SOURCE = "adsb.fi"
RESERVE_SOURCE = "adsb.lol"
SOURCE_URLS = {
    PRIMARY_SOURCE: "https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{radius}",
    RESERVE_SOURCE: "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}",
}
REQUEST_TIMEOUT = 15
PAUSE_DEFAULT_S = 30      # pause après une erreur (réseau, 5xx, JSON invalide, 429 sans Retry-After)
PAUSE_FORBIDDEN_S = 300   # pause après un 403 (possible restriction IP : on évite de la prolonger)
PAUSE_MAX_S = 24 * 3600   # plafond d'une pause demandée par Retry-After

# Scan initial : chaque zone interroge d'abord une source différente (zone 1 → adsb.fi, zone 2 → adsb.lol),
# avec bascule sur l'autre si besoin. Permet aussi de vérifier au démarrage que la réserve répond.
INITIAL_SCAN_SOURCES = [
    (PRIMARY_SOURCE, RESERVE_SOURCE),
    (RESERVE_SOURCE, PRIMARY_SOURCE),
]

# ─── Statut publié dans service_status (lu par /api/stats → message dans le frontend) ──
SERVICE_NAME = "aircraft-producer"
UNAVAILABLE_AFTER_S = 60   # durée sans aucune source avant de signaler l'indisponibilité (> PAUSE_DEFAULT_S : une micro-coupure ne déclenche rien)
STATUS_HEARTBEAT_S = 60    # le statut est réécrit au moins une fois par minute (l'API ignore un statut de plus de 5 min)

# 2 zones de 250 nm (463 km) couvrant la France métropolitaine + Corse
FRANCE_ZONES = [
    (46.923,  1.105,  250),   # Cléré-du-Bois (36700) — zone ouest/centre/nord
    (45.070,  6.030,  250),   # Allemond (38114)       — zone est/sud/Corse
]

# Polygone simplifié de la France métropolitaine (sens horaire, ~13 points)
# Exclut Suisse, nord Italie, NE Espagne, sud Angleterre
FRANCE_METRO_POLYGON = [
    (51.1,  2.6),   # Dunkerque
    (50.0,  6.2),   # frontière belgo-luxembourgeoise
    (49.5,  8.2),   # frontière allemande (Wissembourg)
    (47.6,  7.6),   # frontière suisse (Bâle)
    (46.4,  6.9),   # frontière suisse (Genève)
    (45.9,  6.9),   # frontière italo-suisse (Mont-Blanc)
    (43.8,  7.6),   # frontière italienne (Nice/Monaco)
    (43.3,  3.2),   # côte méditerranéenne (Cap Leucate)
    (42.4,  1.8),   # frontière espagnole (Pyrénées orientales)
    (43.4, -1.8),   # frontière espagnole (Hendaye)
    (47.5, -2.2),   # Bretagne sud
    (48.5, -4.8),   # Brest (pointe Finistère)
    (50.0, -1.8),   # Cherbourg
]

# Corse : bbox simple (la forme de l'île ne justifie pas un polygone)
CORSE_LAT_MIN, CORSE_LAT_MAX = 41.3, 43.1
CORSE_LON_MIN, CORSE_LON_MAX =  8.5,  9.6

CIVIL_CATEGORIES = {"A1", "A2", "A3", "A4", "A5"}

# ─── État en mémoire ─────────────────────────────────────────────────────────
_paused_until = {PRIMARY_SOURCE: 0.0, RESERVE_SOURCE: 0.0}  # instant (time.monotonic) de fin de pause par source
_primary_in_failover = False   # True tant que adsb.fi n'a pas répondu à nouveau après une pause
_unavailable_since = None      # instant (time.monotonic) depuis lequel aucune source ne répond
_sources_unavailable = False   # valeur publiée dans service_status.quota_exceeded
_last_status_write = None      # instant (time.monotonic) de la dernière écriture du statut


def _point_in_polygon(lat, lon, polygon):
    """Ray casting — retourne True si (lat, lon) est à l'intérieur du polygone."""
    inside = False
    j = len(polygon) - 1
    for i, (lat_i, lon_i) in enumerate(polygon):
        lat_j, lon_j = polygon[j]
        if ((lon_i > lon) != (lon_j > lon)) and \
           (lat < (lat_j - lat_i) * (lon - lon_i) / (lon_j - lon_i) + lat_i):
            inside = not inside
        j = i
    return inside


def is_in_france(lat, lon):
    """Retourne True si les coordonnées sont en France métropolitaine ou en Corse."""
    # Pré-filtre bbox global pour court-circuiter rapidement les points lointains
    if not (41.3 <= lat <= 51.1 and -5.1 <= lon <= 9.6):
        return False
    if _point_in_polygon(lat, lon, FRANCE_METRO_POLYGON):
        return True
    return CORSE_LAT_MIN <= lat <= CORSE_LAT_MAX and CORSE_LON_MIN <= lon <= CORSE_LON_MAX


def create_kafka_producer():
    """Crée et retourne un KafkaProducer connecté au broker défini dans KAFKA_BOOTSTRAP_SERVERS.

    Réessaie jusqu'à 10 fois avec 5s de délai si la connexion échoue.

    Args:
        None

    Returns:
        KafkaProducer configuré avec sérialisation JSON et acks="all"

    Raises:
        Exception: Si toutes les tentatives de connexion échouent.
    """
    max_retries = 10
    retry_delay = 5

    for attempt in range(max_retries):
        try:
            producer = KafkaProducer(
                bootstrap_servers=KAFKA_BOOTSTRAP_SERVERS,
                value_serializer=lambda v: json.dumps(v).encode("utf-8"),
                acks="all",
                retries=3,
            )
            logger.info("Connexion à Kafka réussie")
            return producer
        except Exception as e:
            logger.warning(f"Tentative {attempt + 1}/{max_retries} - Erreur Kafka: {e}")
            time.sleep(retry_delay)

    raise Exception("Impossible de se connecter à Kafka")


def create_db_engine():
    """Crée l'engine SQLAlchemy vers TimescaleDB, utilisé uniquement pour écrire le statut des sources.

    Timeouts courts (connexion 5s, requête 5s) pour qu'une base indisponible ne bloque jamais
    la boucle de collecte des avions.

    Args:
        None

    Returns:
        Engine SQLAlchemy, ou None si les variables TIMESCALE_* sont incomplètes
        (le producer fonctionne alors normalement, sans publier de statut).
    """
    if not (TIMESCALE_HOST and TIMESCALE_PORT and TIMESCALE_NAME and TIMESCALE_USER and TIMESCALE_PASSWORD):
        logger.warning("[Statut] Variables TIMESCALE_* incomplètes — statut des sources non publié")
        return None

    database_url = (
        f"postgresql+psycopg://{TIMESCALE_USER}:{quote_plus(TIMESCALE_PASSWORD)}"
        f"@{TIMESCALE_HOST}:{TIMESCALE_PORT}/{TIMESCALE_NAME}"
    )
    return create_engine(
        database_url,
        pool_size=1,
        max_overflow=0,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=5000"},
    )


def _retry_after_seconds(response):
    """Retourne la durée de pause demandée par l'en-tête Retry-After d'une réponse 429.

    L'en-tête peut contenir un nombre de secondes ou une date HTTP. La valeur est bornée
    entre 1s et PAUSE_MAX_S.

    Args:
        response (requests.Response): Réponse HTTP 429.

    Returns:
        float: Durée de pause en secondes (PAUSE_DEFAULT_S si l'en-tête est absent ou illisible).
    """
    value = response.headers.get("Retry-After")
    if not value:
        return PAUSE_DEFAULT_S
    try:
        seconds = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return PAUSE_DEFAULT_S
    return min(max(seconds, 1), PAUSE_MAX_S)


def _pause_source(source, seconds, reason):
    """Met une source en pause : elle ne sera plus interrogée avant `seconds` secondes.

    À la fin de la pause, la source est simplement retestée au prochain appel.

    Args:
        source (str): Nom de la source (PRIMARY_SOURCE ou RESERVE_SOURCE).
        seconds (float): Durée de la pause en secondes.
        reason (str): Raison de la pause, pour le log.

    Returns:
        None
    """
    global _primary_in_failover
    _paused_until[source] = time.monotonic() + seconds
    if source == PRIMARY_SOURCE:
        _primary_in_failover = True
        logger.warning(f"[{source}] {reason} — pause {seconds:.0f}s, bascule sur {RESERVE_SOURCE} (réserve)")
    else:
        logger.warning(f"[{source}] {reason} — pause {seconds:.0f}s")


def _fetch_from_source(source, lat, lon, radius):
    """Interroge une source ADS-B pour une zone. En cas d'échec, met la source en pause.

    Args:
        source (str): Nom de la source (clé de SOURCE_URLS).
        lat (float): Latitude du centre.
        lon (float): Longitude du centre.
        radius (int): Rayon en nautical miles.

    Returns:
        list | None: Liste d'avions (peut être vide), ou None si la source a échoué.
    """
    url = SOURCE_URLS[source].format(lat=lat, lon=lon, radius=radius)
    zone = f"zone ({lat}, {lon})"
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        _pause_source(source, PAUSE_DEFAULT_S, f"Erreur réseau {zone}: {e}")
        return None

    if response.status_code == 429:
        _pause_source(source, _retry_after_seconds(response), f"HTTP 429 (quota/limite atteint) {zone}")
        return None
    if response.status_code == 403:
        _pause_source(source, PAUSE_FORBIDDEN_S, f"HTTP 403 (accès refusé) {zone}")
        return None
    if not response.ok:
        _pause_source(source, PAUSE_DEFAULT_S, f"HTTP {response.status_code} {zone}")
        return None

    try:
        return response.json().get("ac") or []
    except (ValueError, AttributeError) as e:
        _pause_source(source, PAUSE_DEFAULT_S, f"Réponse JSON invalide {zone}: {e}")
        return None


def fetch_zone(lat, lon, radius, sources=(PRIMARY_SOURCE, RESERVE_SOURCE)):
    """Récupère tous les avions dans un rayon donné, en essayant les sources dans l'ordre.

    Les sources en pause sont sautées. Par défaut adsb.fi est essayé en premier : tant qu'il est
    en pause, adsb.lol (réserve) prend le relais, puis adsb.fi est retesté automatiquement à la fin
    de sa pause et redevient la source utilisée dès qu'il répond.

    Args:
        lat (float): Latitude du centre.
        lon (float): Longitude du centre.
        radius (int): Rayon en nautical miles.
        sources (tuple, optional): Ordre des sources à essayer. Défaut: (adsb.fi, adsb.lol).

    Returns:
        tuple: (liste d'avions, nom de la source utilisée), ou ([], None) si aucune source n'a répondu.
    """
    global _primary_in_failover
    for source in sources:
        if time.monotonic() < _paused_until[source]:
            continue
        aircraft_list = _fetch_from_source(source, lat, lon, radius)
        if aircraft_list is None:
            continue
        if source == PRIMARY_SOURCE and _primary_in_failover:
            _primary_in_failover = False
            logger.info(f"[{PRIMARY_SOURCE}] de nouveau disponible — retour sur la source principale")
        return aircraft_list, source
    return [], None


def _persist_sources_status(engine):
    """Écrit l'état des sources dans service_status (colonne quota_exceeded, comme le road-producer).

    Une erreur base de données est seulement loguée : elle ne doit jamais bloquer la collecte.

    Args:
        engine: Engine SQLAlchemy, ou None (aucune écriture).

    Returns:
        None
    """
    if engine is None:
        return
    try:
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO service_status (service_name, quota_exceeded, updated_at)
                VALUES (:name, :unavailable, NOW())
                ON CONFLICT (service_name) DO UPDATE SET
                    quota_exceeded = EXCLUDED.quota_exceeded,
                    updated_at = EXCLUDED.updated_at
            """), {"name": SERVICE_NAME, "unavailable": _sources_unavailable})
    except Exception as e:
        logger.error(f"[Statut] Erreur écriture service_status: {e}")


def update_sources_status(engine, source_ok):
    """Met à jour le statut « sources indisponibles » après chaque appel de zone.

    Le statut passe à True seulement si aucune source n'a répondu depuis UNAVAILABLE_AFTER_S
    (évite le clignotement du message), et repasse à False dès la première réponse.
    Il est écrit en base à chaque changement, et au moins toutes les STATUS_HEARTBEAT_S secondes.

    Args:
        engine: Engine SQLAlchemy, ou None.
        source_ok (bool): True si une source a répondu pour cette zone.

    Returns:
        None
    """
    global _unavailable_since, _sources_unavailable, _last_status_write
    now = time.monotonic()

    if source_ok:
        _unavailable_since = None
        unavailable = False
    else:
        if _unavailable_since is None:
            _unavailable_since = now
        unavailable = now - _unavailable_since >= UNAVAILABLE_AFTER_S

    changed = unavailable != _sources_unavailable
    if changed:
        _sources_unavailable = unavailable
        if unavailable:
            logger.warning(f"[Statut] Aucune source ADS-B disponible depuis {UNAVAILABLE_AFTER_S}s — signalé au frontend")
        else:
            logger.info("[Statut] Sources ADS-B rétablies — signalement levé")

    if changed or _last_status_write is None or now - _last_status_write >= STATUS_HEARTBEAT_S:
        _persist_sources_status(engine)
        _last_status_write = now


def filter_and_publish(producer, aircraft_list, label=""):
    """Filtre la liste d'avions pour ne garder que les avions civils (catégories A1-A5) avec des coordonnées valides, puis publie chacun sur le topic Kafka "aircraft-positions".

    Args:
        producer: KafkaProducer utilisé pour publier les messages.
        aircraft_list (list): Liste de dicts au format ADSBexchange v2 (adsb.fi / adsb.lol).
        label (str, optional): Libellé pour le log. Défaut: "".

    Returns:
        int: Nombre d'avions publiés.
    """
    published = 0
    for ac in aircraft_list:
        if ac.get("category") not in CIVIL_CATEGORIES:
            continue
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None:
            continue
        if not is_in_france(lat, lon):
            continue
        try:
            producer.send("aircraft-positions", value=parse_aircraft(ac))
            published += 1
        except Exception as e:
            logger.error(f"Erreur Kafka publish avion {ac.get('hex', '?')}: {e}")
    producer.flush()
    if label:
        logger.info(f"{label}: {published} avions publiés")
    return published


def initial_scan(producer):
    """Effectue un scan initial de toutes les zones FRANCE_ZONES avec 2s de délai entre chaque. Chaque zone interroge d'abord la source indiquée dans INITIAL_SCAN_SOURCES (zone 1 → adsb.fi, zone 2 → adsb.lol). Déduplique les avions vus dans plusieurs zones (garde celui avec la donnée la plus récente selon "seen"), puis publie le résultat complet.

    Args:
        producer: KafkaProducer à utiliser pour publier.

    Returns:
        bool: True si au moins une zone a obtenu une réponse d'une source.
    """
    logger.info("Scan initial des 2 zones (2s entre chaque)...")
    all_aircraft = {}
    any_source_ok = False

    for i, (lat, lon, radius) in enumerate(FRANCE_ZONES):
        sources = INITIAL_SCAN_SOURCES[i % len(INITIAL_SCAN_SOURCES)]
        aircraft_list, source = fetch_zone(lat, lon, radius, sources)
        any_source_ok = any_source_ok or source is not None
        logger.info(f"  Zone ({lat}, {lon}, r={radius}nm) [{source or 'aucune source'}]: {len(aircraft_list)} avions")

        for ac in aircraft_list:
            hex_id = ac.get("hex")
            if not hex_id:
                continue
            seen = ac.get("seen", 9999)
            if hex_id not in all_aircraft or seen < all_aircraft[hex_id].get("seen", 9999):
                all_aircraft[hex_id] = ac

        time.sleep(2)

    filter_and_publish(producer, list(all_aircraft.values()), "Scan initial")
    return any_source_ok


def parse_aircraft(ac):
    """Convertit un dict d'avion au format ADSBexchange v2 (adsb.fi / adsb.lol) en dict normalisé avec unités SI, prêt à être publié sur Kafka.

    Args:
        ac (dict): Avion au format ADSBexchange v2 (champs : hex, flight, lat, lon, alt_baro, gs, track, baro_rate, category, t, desc...).

    Returns:
        dict: Dict avec les champs : timestamp, icao24, callsign, latitude, longitude, altitude (m), velocity (m/s), heading (°), vertical_rate (m/s), on_ground, aircraft_type, aircraft_desc, aircraft_category.
    """
    alt_baro = ac.get("alt_baro")
    altitude_m = alt_baro / 3.28084 if isinstance(alt_baro, (int, float)) else None

    gs = ac.get("gs")
    velocity_ms = gs * 0.514444 if isinstance(gs, (int, float)) else None

    baro_rate = ac.get("baro_rate")
    vertical_rate_ms = baro_rate * 0.00508 if isinstance(baro_rate, (int, float)) else None

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "icao24": ac.get("hex"),
        "callsign": ac.get("flight", "").strip() or None,
        "latitude": ac.get("lat"),
        "longitude": ac.get("lon"),
        "altitude": altitude_m,
        "velocity": velocity_ms,
        "heading": ac.get("track"),
        "vertical_rate": vertical_rate_ms,
        "on_ground": False,
        "aircraft_type": ac.get("t"),
        "aircraft_desc": ac.get("desc"),
        "aircraft_category": ac.get("category"),
    }


def main():
    """Point d'entrée du producer. Attend 10s au démarrage pour laisser Kafka initialiser, puis effectue un scan initial complet de toutes les zones et entre en rotation continue (une zone toutes les ROTATION_DELAY secondes, adsb.fi en principal et adsb.lol en réserve).

    Args:
        None

    Returns:
        None
    """
    logger.info(f"Démarrage du producer ADS-B ({PRIMARY_SOURCE}, réserve {RESERVE_SOURCE}) -> Kafka")
    logger.info(f"{len(FRANCE_ZONES)} zones, chaque zone rafraîchie toutes les {ROTATION_DELAY * len(FRANCE_ZONES)}s")

    time.sleep(10)

    engine = create_db_engine()
    producer = create_kafka_producer()

    try:
        # 1. Scan initial complet (2s entre chaque zone = 4s au total)
        update_sources_status(engine, initial_scan(producer))

        # 2. Rotation continue : une zone toutes les 10s (chaque zone rafraîchie toutes les 20s)
        logger.info(f"Rotation continue démarrée ({ROTATION_DELAY}s entre chaque zone)...")
        zone_index = 0
        while True:
            lat, lon, radius = FRANCE_ZONES[zone_index]
            aircraft_list, source = fetch_zone(lat, lon, radius)
            update_sources_status(engine, source is not None)
            try:
                filter_and_publish(
                    producer,
                    aircraft_list,
                    f"Zone {zone_index + 1}/{len(FRANCE_ZONES)} ({lat}, {lon}, r={radius}nm) [{source or 'aucune source'}]"
                )
            except Exception as e:
                logger.error(f"Erreur Kafka publish, pause 60s: {e}")
                time.sleep(60)
                continue
            zone_index = (zone_index + 1) % len(FRANCE_ZONES)
            time.sleep(ROTATION_DELAY)

    except KeyboardInterrupt:
        logger.info("Arrêt du producer")
    finally:
        producer.close()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
