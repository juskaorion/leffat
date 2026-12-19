import csv
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

OMDB_API_KEY = os.getenv("OMDB_API_KEY")
TMDB_API_KEY = os.getenv("TMDB_API_KEY")

KINOT_BASE = "https://www.kinot.fi"
KINOT_SHOWS_API = f"{KINOT_BASE}/wp-json/kinot-shows/v1"
KINOT_MOVIES_API = f"{KINOT_BASE}/wp-json/kinot-movies/v1"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

MIN_MOVIES_ABS = 25
MIN_RATIO_OF_PREV = 0.40
PREV_CHECK_THRESHOLD = 50

THEATRE_URL_MAP = {
    "Tennispalatsi": "https://www.finnkino.fi/teatterit/tennispalatsi",
    "Kinopalatsi": "https://www.finnkino.fi/teatterit/kinopalatsi",
    "Itis": "https://www.finnkino.fi/teatterit/itis",
    "Maxim": "https://www.finnkino.fi/teatterit/maxim",
    "Flamingo": "https://www.finnkino.fi/teatterit/flamingo",
    "Omena": "https://www.finnkino.fi/teatterit/omena",
    "Sello": "https://www.finnkino.fi/teatterit/sello",
    "Cinema Orion": "https://cinemaorion.fi/",
    "Orion": "https://cinemaorion.fi/",
    "Kino Regina": "https://kinoregina.fi/",
    "Regina": "https://kinoregina.fi/",
    "Kino Engel": "https://kinoengel.fi/",
    "Engel": "https://kinoengel.fi/",
    "Riviera Kallio": "https://www.rivieracinemas.fi/",
    "Riviera Punavuori": "https://www.rivieracinemas.fi/",
    "Riviera": "https://www.rivieracinemas.fi/",
    "Kino Konepaja": "https://kinokonepaja.fi/",
    "BioRex Tripla": "https://biorex.fi/elokuvateatterit/biorex-tripla-helsinki/",
    "BioRex Redi": "https://biorex.fi/elokuvateatterit/biorex-redi-helsinki/",
    "Bio Rex": "https://biorex.fi/",
    "Kino Tapiola": "https://www.kinotapiola.fi/",
    "Kino Töölö": "https://korjaamokino.fi/",
    "Korjaamo Kino": "https://korjaamokino.fi/",
    "Kino K-13": "https://kino-k13.fi/",
    "Kino Laika": "https://kinolaika.fi/",
}

EVENT_PREFIX_PATTERN = re.compile(
    r"^(?:"
    r"NV\d*\s*[:\-–]\s*|"
    r"Night\s+Visions(?:\s+\d+)?\s*[:\-–]\s*|"
    r"R&A\s*[:\-–]\s*|"
    r"KAVI(?:\s+esittää)?\s*[:\-–]\s*|"
    r"Kino\s*[:\-–]\s*|"
    r"Päätöselokuva\s*[:\-–]\s*|"
    r"Avajaiselokuva\s*[:\-–]\s*|"
    r"Yllätyselokuva\s*[:\-–]\s*|"
    r"Erikoisnäytös\s*[:\-–]\s*|"
    r"Ennakkonäytös\s*[:\-–]\s*|"
    r"Tekijätorstai\s*[:\-–]\s*|"
    r"Klassikko(?:näytös)?\s*[:\-–]\s*|"
    r"Kuukauden\s+elokuva\s*[:\-–]\s*|"
    r"Senioribio\s*[:\-–]\s*|"
    r"Seniorikino\s*[:\-–]\s*|"
    r"Junior\s+Cin[eé]\s*[:\-–]\s*|"
    r"Vauvakino\s*[:\-–]\s*"
    r")+",
    flags=re.IGNORECASE,
)

SORTED_THEATRE_KEYS = sorted(THEATRE_URL_MAP.keys(), key=len, reverse=True)


def make_session():
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html,*/*;q=0.8",
            "Accept-Language": "fi-FI,fi;q=0.9,en;q=0.8",
        }
    )
    return s


def get_json(session, url, params=None, timeout=20, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    raise last_err


def resolve_theatre_url(name, direct_url=None):
    if direct_url and direct_url.startswith("http"):
        return direct_url
    n_low = (name or "").lower()
    for key in SORTED_THEATRE_KEYS:
        if key.lower() in n_low:
            return THEATRE_URL_MAP[key]
    return ""


def build_venue_obj(theatre_name):
    clean_name = re.sub(r"\s+", " ", str(theatre_name or "").replace(">", "")).strip()
    if not clean_name:
        return None
    theatre_url = resolve_theatre_url(clean_name)
    return {
        "nimi": clean_name,
        "url": theatre_url,
        "html": (
            f'<a href="{html.escape(theatre_url, quote=True)}" target="_blank">'
            f"{html.escape(clean_name)}</a>"
            if theatre_url
            else html.escape(clean_name)
        ),
    }


def is_invalid_title(title):
    if not title:
        return True
    t = str(title).strip().lower()
    return "juliste uupuu" in t or t in {"ei julistetta", "n/a"}


def has_event_prefix(title):
    return bool(EVENT_PREFIX_PATTERN.match((title or "").strip()))


def extract_year_and_clean_title(raw_title):
    """Poistaa lopusta suluissa olevan vuosiluvun, esim. 'Die Hard (1988)' -> ('Die Hard', '1988')."""
    t = re.sub(r"\s+", " ", html.unescape(str(raw_title or ""))).strip()
    year = None
    m = re.search(r"\s*\((19\d{2}|20\d{2})\)\s*$", t)
    if m:
        candidate_title = t[: m.start()].strip(" -–—")
        if len(candidate_title) >= 2:
            t = candidate_title
            year = m.group(1)
    return t, year


def clean_html_text(raw_html, max_len=420):
    if not raw_html:
        return None
    txt = re.sub(r"<[^>]+>", " ", str(raw_html))
    txt = re.sub(r"\s+", " ", html.unescape(txt)).strip()
    if not txt:
        return None
    if len(txt) > max_len:
        txt = txt[: max_len - 3].rsplit(" ", 1)[0].rstrip(".,;:") + "..."
    return txt


def extract_poster_url(poster_obj):
    raw = ""
    if isinstance(poster_obj, dict):
        raw = poster_obj.get("url") or ""
    elif isinstance(poster_obj, str):
        raw = poster_obj
    raw = raw.strip()
    if not raw:
        return None
    full = urllib.parse.urljoin(f"{KINOT_BASE}/", raw)
    low = full.lower()
    if "notavailable" in low or "placeholder" in low:
        return None
    return full


def clean_title_for_search(title):
    if not title:
        return ""
    cleaned = re.sub(r"[\(\[].*?[\)\]]", "", str(title))
    cleaned = EVENT_PREFIX_PATTERN.sub("", cleaned)
    cleaned = re.sub(
        r"\s+(?:&|\+)\s+.*?(?:masterclass|keskustelu|tekijävierailu|q&a|live).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(2D|3D|4K|IMAX|dub|dubattu|orig|kavi|sing-along|preview|ennakko|restauroitu|restoration)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—:/")
    return cleaned


def build_search_titles(raw_title, original_title=None):
    candidates = []

    def add_candidate(t):
        if not t:
            return
        c = t.strip(" -–—:/")
        if len(c) >= 2 and c.lower() not in [x.lower() for x in candidates]:
            candidates.append(c)

    orig_clean = clean_title_for_search(original_title) if original_title else ""
    fin_clean = clean_title_for_search(raw_title)

    if orig_clean:
        add_candidate(orig_clean)
    if fin_clean:
        add_candidate(fin_clean)

    series_match = re.match(r"^.+?\s+\d+\s*:\s*(.+)$", fin_clean)
    if series_match:
        add_candidate(series_match.group(1))

    for base in [orig_clean, fin_clean]:
        if not base:
            continue
        if re.search(r"\s+[-–—]\s+", base):
            parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", base) if p.strip()]
            for p in parts:
                if len(p) >= 3:
                    add_candidate(p)
        if ":" in base:
            parts = [p.strip() for p in base.split(":") if p.strip()]
            if len(parts) >= 2:
                add_candidate(parts[-1])
                add_candidate(parts[0])

    return candidates


def add_venue_unique(movie, theatre_name):
    venue = build_venue_obj(theatre_name)
    if not venue:
        return
    existing = {v["nimi"].strip().lower() for v in movie.get("esityspaikat", [])}
    if venue["nimi"].strip().lower() not in existing:
        movie.setdefault("esityspaikat", []).append(venue)


def make_movie_record(raw_title, slug="", source="Kinot.fi", poster_url=None, fallback_plot=None):
    display_title, title_year = extract_year_and_clean_title(raw_title)
    page_url = f"{KINOT_BASE}/elokuva/{slug}/" if slug else ""
    rec = {
        "title": display_title,
        "search_title": display_title,
        "url": page_url,
        "source": source,
        "poster_url": poster_url,
        "esityspaikat": [],
    }
    if title_year:
        rec["year"] = title_year
    if fallback_plot:
        rec["_fallback_plot"] = fallback_plot
    return rec


def fetch_kinot_movies(session):
    print("Haetaan Kinot.fi-elokuvat ja näytökset REST API:sta...")
    movies_raw = get_json(session, f"{KINOT_SHOWS_API}/movies", timeout=20)
    if not isinstance(movies_raw, list) or not movies_raw:
        raise RuntimeError(f"Kinot.fi /movies palautti odottamattoman vastauksen: {type(movies_raw).__name__}")

    dates_raw = get_json(session, f"{KINOT_SHOWS_API}/dates", timeout=20)
    if not isinstance(dates_raw, list) or not dates_raw:
        raise RuntimeError(f"Kinot.fi /dates palautti odottamattoman vastauksen: {type(dates_raw).__name__}")

    dates = [d.get("date") for d in dates_raw if isinstance(d, dict) and d.get("date")]
    movies_by_slug = {}

    for item in movies_raw:
        if not isinstance(item, dict):
            continue
        title = item.get("movie_title") or ""
        slug = (item.get("movie_slug") or "").strip()
        if is_invalid_title(title):
            continue
        key = slug or re.sub(r"\s+", "-", title.lower())
        if key not in movies_by_slug:
            movies_by_slug[key] = make_movie_record(title, slug=slug, source="Kinot.fi")

    print(f" -> /movies: {len(movies_by_slug)} elokuvaa, /dates: {len(dates)} päivää")

    failed_dates = 0
    total_shows = 0
    limit = 200

    for d_str in dates:
        offset = 0
        seen_show_ids = set()
        try:
            for _ in range(10):
                batch = get_json(
                    session,
                    f"{KINOT_SHOWS_API}/shows",
                    params={"limit": limit, "offset": offset, "theater": "all", "date": d_str},
                    timeout=20,
                )
                if not isinstance(batch, list) or not batch:
                    break

                new_in_batch = 0
                for sh in batch:
                    if not isinstance(sh, dict):
                        continue
                    sid = sh.get("id")
                    if sid is not None:
                        sid_s = str(sid)
                        if sid_s in seen_show_ids:
                            continue
                        seen_show_ids.add(sid_s)
                    new_in_batch += 1
                    total_shows += 1

                    title = sh.get("movie_title") or ""
                    slug = (sh.get("movie_slug") or "").strip()
                    if is_invalid_title(title):
                        continue
                    key = slug or re.sub(r"\s+", "-", title.lower())
                    if key not in movies_by_slug:
                        movies_by_slug[key] = make_movie_record(title, slug=slug, source="Kinot.fi")

                    rec = movies_by_slug[key]
                    if not rec.get("poster_url"):
                        p_url = extract_poster_url(sh.get("movie_poster"))
                        if p_url:
                            rec["poster_url"] = p_url
                    if not rec.get("_fallback_plot"):
                        desc = clean_html_text(sh.get("movie_description"))
                        if desc:
                            rec["_fallback_plot"] = desc

                    t_title = sh.get("theater_title")
                    if t_title:
                        add_venue_unique(rec, t_title)

                if len(batch) < limit or new_in_batch == 0:
                    break
                offset += len(batch)
        except Exception as e:
            failed_dates += 1
            print(f"  [!] Kinot.fi päivä {d_str} epäonnistui: {e}")

    print(f" -> Näytöskutsuista luettu {total_shows} näytöstä ({failed_dates} epäonnistunutta päivää).")

    if dates and failed_dates > len(dates) // 2:
        raise RuntimeError(f"Liian moni Kinot.fi-päivähaku epäonnistui ({failed_dates}/{len(dates)}).")

    # Täydennetään puuttuvat julisteet/esityspaikat suoraan slugilla (älä käytä ?id=-parametria!)
    patched = 0
    for key, rec in movies_by_slug.items():
        slug = ""
        if rec.get("url") and "/elokuva/" in rec["url"]:
            slug = rec["url"].rstrip("/").split("/")[-1]
        if not slug:
            continue

        if not rec.get("poster_url") or not rec.get("_fallback_plot"):
            try:
                detail = get_json(session, f"{KINOT_MOVIES_API}/movie", params={"slug": slug}, timeout=15)
                if isinstance(detail, dict) and detail.get("movie_slug") == slug:
                    if not rec.get("poster_url"):
                        p_url = extract_poster_url(detail.get("movie_poster"))
                        if p_url:
                            rec["poster_url"] = p_url
                    if not rec.get("_fallback_plot"):
                        desc = clean_html_text(detail.get("movie_description"))
                        if desc:
                            rec["_fallback_plot"] = desc
                    patched += 1
            except Exception:
                pass

        if not rec.get("esityspaikat"):
            try:
                m_shows = get_json(session, f"{KINOT_MOVIES_API}/shows", params={"movie_slug": slug}, timeout=15)
                if isinstance(m_shows, dict):
                    for day_list in m_shows.values():
                        if isinstance(day_list, list):
                            for sh in day_list:
                                if isinstance(sh, dict) and sh.get("theater_title"):
                                    add_venue_unique(rec, sh["theater_title"])
            except Exception:
                pass

    if patched:
        print(f" -> Täydennetty juliste/kuvaustiedot {patched} elokuvalle /movie?slug= -haulla.")

    return list(movies_by_slug.values())


def merge_movie_records(primary, other):
    existing_theatres = {v["nimi"].strip().lower() for v in primary.get("esityspaikat", [])}
    for venue in other.get("esityspaikat", []):
        v_key = venue["nimi"].strip().lower()
        if v_key not in existing_theatres:
            primary.setdefault("esityspaikat", []).append(venue)
            existing_theatres.add(v_key)

    for field in ("poster_url", "url", "year", "plot", "genre", "runtime", "_fallback_plot"):
        if not primary.get(field) and other.get(field):
            primary[field] = other[field]

    if parse_rating_float(primary.get("imdb_rating")) < parse_rating_float(other.get("imdb_rating")):
        primary["imdb_rating"] = other.get("imdb_rating")
        primary["imdb_votes"] = other.get("imdb_votes")


def merge_duplicates(movie_list):
    """Yhdistää duplikaatit ennen API-hakuja siivotun nimen perusteella."""
    groups = {}
    for movie in movie_list:
        if is_invalid_title(movie.get("title")):
            continue
        key = clean_title_for_search(movie["search_title"]).lower()
        if not key or is_invalid_title(key):
            continue
        groups.setdefault(key, []).append(movie)

    merged = []
    for items in groups.values():
        items.sort(
            key=lambda m: (
                has_event_prefix(m.get("title")),
                not bool(m.get("poster_url")),
                -len(m.get("esityspaikat", [])),
                len(m.get("title") or ""),
            )
        )
        base = dict(items[0])
        base["esityspaikat"] = list(items[0].get("esityspaikat", []))
        for other in items[1:]:
            merge_movie_records(base, other)
        merged.append(base)
    return merged


def merge_duplicates_by_imdb_id(movie_list):
    """Yhdistää saman IMDb-tunnuksen jakavat erikieliset kortit (esim. Dyyni / Dune)."""
    by_imdb = {}
    without_imdb = []
    merged_groups = 0

    for movie in movie_list:
        imdb_id = str(movie.get("imdb_id") or "").strip()
        if re.fullmatch(r"tt\d+", imdb_id):
            by_imdb.setdefault(imdb_id, []).append(movie)
        else:
            without_imdb.append(movie)

    result = []
    for imdb_id, items in by_imdb.items():
        if len(items) == 1:
            result.append(items[0])
            continue
        merged_groups += 1
        titles_seen = [m.get("title") for m in items]
        items.sort(
            key=lambda m: (
                has_event_prefix(m.get("title")),
                not bool(m.get("poster_url")),
                -len(m.get("esityspaikat", [])),
                len(m.get("title") or ""),
            )
        )
        base = dict(items[0])
        base["esityspaikat"] = list(items[0].get("esityspaikat", []))
        for other in items[1:]:
            merge_movie_records(base, other)
        print(f"  🔗 Yhdistetty IMDb {imdb_id}: {titles_seen} -> '{base['title']}' ({len(base['esityspaikat'])} paikkaa)")
        result.append(base)

    result.extend(without_imdb)
    if merged_groups:
        print(f" -> Yhdistettiin yhteensä {merged_groups} duplikaattiryhmää IMDb-tunnuksen perusteella.")
    return result


def parse_rating_float(val):
    if val is None:
        return -1.0
    s = str(val).strip().replace(",", ".")
    if not s or s.upper() == "N/A":
        return -1.0
    try:
        return float(s)
    except ValueError:
        return -1.0


def parse_votes_int(val):
    if val is None:
        return 0
    s = str(val).strip().replace(",", "").replace(" ", "")
    if not s or s.upper() == "N/A":
        return 0
    try:
        return int(s)
    except ValueError:
        return 0


def load_imdb_ratings(session):
    print("\n📥 Ladataan IMDb:n virallista arvosanatietokantaa (n. 7 MB)...")
    url = "https://datasets.imdbws.com/title.ratings.tsv.gz"
    res = session.get(url, timeout=45)
    res.raise_for_status()
    content = gzip.decompress(res.content).decode("utf-8")
    ratings = {}
    reader = csv.reader(content.splitlines(), delimiter="\t")
    next(reader, None)
    for row in reader:
        if len(row) == 3:
            ratings[row[0]] = {"rating": row[1], "votes": row[2]}
    print(f"✅ Ladattu arvosanat {len(ratings):,} elokuvalle/sarjalle!")
    return ratings


def search_tmdb_best_match(session, search_title, expected_year, ratings_db):
    if not TMDB_API_KEY:
        return None
    try:
        search_params = {"api_key": TMDB_API_KEY, "query": search_title, "language": "fi-FI"}
        if expected_year:
            search_params["primary_release_year"] = expected_year

        res = session.get("https://api.themoviedb.org/3/search/movie", params=search_params, timeout=10).json()
        results = res.get("results") or []

        if not results and expected_year:
            search_params.pop("primary_release_year", None)
            res = session.get("https://api.themoviedb.org/3/search/movie", params=search_params, timeout=10).json()
            results = res.get("results") or []

        if not results:
            return None

        fallback_candidate = None
        for candidate in results[:4]:
            detail_url = f"https://api.themoviedb.org/3/movie/{candidate['id']}"
            detail_res = session.get(
                detail_url,
                params={"api_key": TMDB_API_KEY, "language": "fi-FI"},
                timeout=10,
            ).json()
            imdb_id = detail_res.get("imdb_id")

            if fallback_candidate is None:
                fallback_candidate = (candidate, detail_res, imdb_id)

            if imdb_id and imdb_id in ratings_db:
                return (candidate, detail_res, imdb_id)

        return fallback_candidate
    except Exception:
        return None


def fetch_metadata_via_dataset(session, movie_list, ratings_db):
    print("\nHaetaan elokuvien lisätiedot API-rajapinnoista (TMDB ensin, sitten OMDb) ja arvosanat datasetistä...")
    cache = {}

    for i, movie in enumerate(movie_list, 1):
        raw_title = movie["search_title"]
        orig_title = movie.get("original_title", "")
        expected_year = movie.get("year")

        titles_to_try = build_search_titles(raw_title, orig_title)
        primary_clean = titles_to_try[0] if titles_to_try else raw_title

        cache_key = f"{primary_clean.lower()}_{expected_year}"
        if cache_key in cache:
            cached = dict(cache[cache_key])
            if movie.get("poster_url"):
                cached.pop("poster_url", None)
            if not cached.get("plot") and movie.get("_fallback_plot"):
                cached["plot"] = movie["_fallback_plot"]
            movie.update(cached)
            print(f"  [{i}/{len(movie_list)}] Osuma välimuistista: '{primary_clean}' -> Arvosana: {movie.get('imdb_rating')}")
            continue

        updates = {}
        imdb_id = None
        omdb_fallback_rating = None
        id_source = ""

        # VAIHE 1: TMDB
        for search_title in titles_to_try:
            match = search_tmdb_best_match(session, search_title, expected_year, ratings_db)
            if match:
                best_match, detail_res, found_imdb_id = match
                rel_year = (best_match.get("release_date") or "")[:4]
                if rel_year:
                    updates["year"] = rel_year
                elif expected_year and not updates.get("year"):
                    updates["year"] = expected_year
                updates["plot"] = detail_res.get("overview") or best_match.get("overview")
                updates["genre"] = ", ".join([g["name"] for g in detail_res.get("genres", [])])
                updates["runtime"] = f"{detail_res.get('runtime')} min" if detail_res.get("runtime") else None

                if not movie.get("poster_url") and best_match.get("poster_path"):
                    updates["poster_url"] = f"https://image.tmdb.org/t/p/w500{best_match.get('poster_path')}"

                if found_imdb_id:
                    imdb_id = found_imdb_id
                    id_source = f"TMDB ('{search_title}')"
                    if imdb_id in ratings_db:
                        break

        # VAIHE 2: OMDb
        if (not imdb_id or imdb_id not in ratings_db) and OMDB_API_KEY:
            for search_title in titles_to_try:
                years_to_try = [expected_year, None] if expected_year else [None]
                found_in_omdb = False
                for y in years_to_try:
                    try:
                        params = {"apikey": OMDB_API_KEY, "t": search_title, "plot": "short"}
                        if y:
                            params["y"] = y
                        res = session.get(
                            f"http://www.omdbapi.com/?{urllib.parse.urlencode(params)}",
                            timeout=10,
                        ).json()

                        if res.get("Response") == "True" and res.get("imdbID"):
                            imdb_id = res.get("imdbID")
                            id_source = f"OMDb ('{search_title}')"
                            if res.get("imdbRating") and res.get("imdbRating") != "N/A":
                                omdb_fallback_rating = res.get("imdbRating")
                            if not updates.get("year") and res.get("Year") != "N/A":
                                updates["year"] = res.get("Year")
                            if not updates.get("runtime") and res.get("Runtime") != "N/A":
                                updates["runtime"] = res.get("Runtime")
                            if not updates.get("genre") and res.get("Genre") != "N/A":
                                updates["genre"] = res.get("Genre")
                            if not updates.get("plot") and res.get("Plot") != "N/A":
                                updates["plot"] = res.get("Plot")
                            if not movie.get("poster_url") and "poster_url" not in updates and res.get("Poster") not in (None, "N/A"):
                                updates["poster_url"] = res.get("Poster")
                            found_in_omdb = True
                            break
                    except Exception:
                        pass
                if found_in_omdb:
                    break

        # VAIHE 3: IMDb-arvosana
        rating_source = "Ei ID:tä"
        if imdb_id:
            updates["imdb_id"] = imdb_id
            movie_data = ratings_db.get(imdb_id)
            if movie_data:
                updates["imdb_rating"] = movie_data["rating"]
                updates["imdb_votes"] = movie_data["votes"]
                rating_source = f"IMDb Dataset ({id_source})"
            elif omdb_fallback_rating:
                updates["imdb_rating"] = omdb_fallback_rating
                updates["imdb_votes"] = "N/A"
                rating_source = f"OMDb API ({id_source})"
            else:
                updates["imdb_rating"] = "N/A"
                updates["imdb_votes"] = "N/A"
                rating_source = f"Liian uusi/0 ääntä ({id_source})"
        else:
            updates["imdb_rating"] = "N/A"
            updates["imdb_votes"] = "N/A"

        if not updates.get("plot") and movie.get("_fallback_plot"):
            updates["plot"] = movie["_fallback_plot"]

        if expected_year and not updates.get("year"):
            updates["year"] = expected_year

        movie.update(updates)
        cache[cache_key] = dict(updates)
        print(f"  [{i}/{len(movie_list)}] {raw_title} -> Haku: {titles_to_try} -> ⭐ {updates.get('imdb_rating')} ({rating_source})")


def load_previous_count(path="leffat.json"):
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            return len(data.get("elokuvat") or [])
    except Exception:
        return 0
    return 0


def format_updated_timestamp():
    try:
        now = datetime.now(ZoneInfo("Europe/Helsinki"))
    except Exception:
        now = datetime.now()
    return now.strftime("päivitetty %d.%m.%Y klo %H.%M")


def run_source_test(session):
    print("🧪 Testataan Kinot.fi REST API ilman IMDb/TMDB-avaimia...\n")
    raw_movies = fetch_kinot_movies(session)
    unique_movies = merge_duplicates(raw_movies)
    with_poster = sum(1 for m in unique_movies if m.get("poster_url"))
    with_venues = sum(1 for m in unique_movies if m.get("esityspaikat"))
    all_venues = sorted({v["nimi"] for m in unique_movies for v in m.get("esityspaikat", [])})
    print(f"\n📊 Yhteenveto: {len(unique_movies)} uniikkia elokuvaa | juliste: {with_poster}/{len(unique_movies)} | teatteritiedoilla: {with_venues}/{len(unique_movies)}")
    print(f"📍 Löydetyt teatterit ({len(all_venues)}): {all_venues}")
    print("\nEsimerkkejä siivotuista nimistä:")
    for m in unique_movies[:15]:
        v_names = [v["nimi"] for v in m.get("esityspaikat", [])]
        print(f"  - {m['title']} (year={m.get('year', '-')}) | juliste={'OK' if m.get('poster_url') else 'PUUTTUU'} | teatterit={v_names[:3]}")
    for kw in ("die hard", "dune", "dyyni", "bola negra", "maan laulu"):
        hits = [m for m in unique_movies if kw in m["title"].lower()]
        if hits:
            print(f"  [Haku '{kw}']: {[(h['title'], h.get('year')) for h in hits]}")


def main():
    allow_drop = "--allow-drop" in sys.argv
    session = make_session()

    if "--test-sources" in sys.argv:
        run_source_test(session)
        return

    print("🎬 Elokuvahaku käynnistyy...\n")
    prev_count = load_previous_count("leffat.json")

    try:
        all_movies = fetch_kinot_movies(session)
    except Exception as e:
        print(f"\n❌ Lähteiden haku epäonnistui, leffat.json jätetään ennalleen: {e}", file=sys.stderr)
        sys.exit(1)

    unique_movies = merge_duplicates(all_movies)
    print(f"\n📊 Ennen IMDb-hakua: {len(unique_movies)} uniikkia elokuvaa.")

    if len(unique_movies) < MIN_MOVIES_ABS and not allow_drop:
        print(
            f"❌ Ylikirjoitussuoja: löytyi vain {len(unique_movies)} elokuvaa (raja {MIN_MOVIES_ABS}). "
            f"leffat.json jätetään ennalleen.",
            file=sys.stderr,
        )
        sys.exit(1)

    ratings_db = load_imdb_ratings(session)
    fetch_metadata_via_dataset(session, unique_movies, ratings_db)

    unique_movies = merge_duplicates_by_imdb_id(unique_movies)

    if prev_count >= PREV_CHECK_THRESHOLD and len(unique_movies) < int(prev_count * MIN_RATIO_OF_PREV) and not allow_drop:
        print(
            f"❌ Ylikirjoitussuoja: elokuvamäärä romahti {prev_count} -> {len(unique_movies)} "
            f"(alle {int(MIN_RATIO_OF_PREV * 100)} %). leffat.json jätetään ennalleen.",
            file=sys.stderr,
        )
        sys.exit(1)

    unique_movies.sort(
        key=lambda x: (
            -parse_rating_float(x.get("imdb_rating")),
            -parse_votes_int(x.get("imdb_votes")),
            (x.get("title") or "").lower(),
        )
    )

    clean_output = []
    for m in unique_movies:
        clean_output.append({k: v for k, v in m.items() if not k.startswith("_")})

    paivitetty_teksti = format_updated_timestamp()
    tmp_path = "leffat.json.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({"paivitetty": paivitetty_teksti, "elokuvat": clean_output}, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, "leffat.json")

    with_rating = sum(1 for m in clean_output if parse_rating_float(m.get("imdb_rating")) > 0)
    with_poster = sum(1 for m in clean_output if m.get("poster_url"))
    print(f"\n✅ Valmis! Tallennettu {len(clean_output)} elokuvaa (IMDb: {with_rating}, juliste: {with_poster}) -> leffat.json")


if __name__ == "__main__":
    main()
