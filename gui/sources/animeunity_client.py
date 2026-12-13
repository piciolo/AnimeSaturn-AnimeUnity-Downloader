"""Client per l'interfaccia JSON di AnimeUnity.

Il portale e' stato ricostruito su Laravel e la sua interfaccia e' **pubblica**: niente
token CSRF, niente sessione, niente cookie, nessuna intestazione obbligatoria. Il client
precedente cercava un tag ``csrf-token`` che non esiste piu' e interrogava indirizzi che
oggi rispondono 404: nessun cambio di dominio avrebbe potuto rimetterlo in piedi.

Tre cose misurate sul sito vero, che sbagliano **in silenzio** se le si ignora, e che
spiegano la forma di questo file:

* ``/api/episodes/{id}/downloads`` vuole l'id dell'**episodio**. Dandogli quello di un
  **video** risponde 200 con un contenuto valido ma di un altro anime: non c'e' errore da
  intercettare, quindi qui si verifica che fra le voci compaia il video chiesto.
* ``start`` degli episodi non e' uno scostamento: e' un filtro d'intervallo su
  ``seq_number_start``. E ``total`` e' il numero d'episodio piu' alto, non quanti sono.
  Una serie con buchi di numerazione consegna pagine corte **in mezzo**, percio' il ciclo
  non si ferma su una pagina corta: si ferma quando ha superato ``total``.
* il portale accetta **60 richieste al minuto per IP** e poi risponde 429. Le chiamate
  sono percio' cadenzate da :class:`_Cadenza`, condivisa fra i fili.
"""


from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

import httpx

# Recognises a resolution token such as "1080p" or "720p".
_QUALITY_PATTERN = re.compile(r"^\d{3,4}p$", re.IGNORECASE)

#: Il dominio di partenza, finche' l'elenco pubblicato non dice altro. Cambia spesso: vedi
#: ``gui/portal_domains.py``, che rende l'elenco correggibile senza ricostruire l'app.
DEFAULT_BASE_URL = "https://animeunity.cv"

#: La risoluzione dentro l'indirizzo del file servito dal CDN.
QUALITY_RE = re.compile(r"/(\d+)p\.mp4")

#: Quanti episodi consegna al massimo una chiamata. Il portale lo dichiara come
#: ``tab_size``, e quello dichiarato ha la precedenza: questo e' solo il ripiego.
EPISODE_BATCH_SIZE = 120

#: Secondi fra due chiamate all'interfaccia. Il portale ne accetta 60 al minuto per IP:
#: un filo appena sopra il secondo tiene il margine senza rallentare l'uso normale, dove
#: fra una chiamata e l'altra c'e' comunque una persona che legge.
_API_MIN_INTERVAL = 1.05

#: Le risoluzioni che l'app sa offrire, dalla piu' alta. Il portale ne dichiara di sue per
#: ogni video, e sono quelle a decidere: questo elenco serve solo a ordinarle.
QUALITY_ORDER = (1080, 720, 480, 360)

#: Gli ordinamenti dell'archivio, dall'etichetta al valore di ``sort_by``.
#:
#: «Rilevanza» e' la stringa vuota e non un valore: senza ``sort_by`` l'archivio ordina
#: per titolo, ma **con** un termine di ricerca ordina per pertinenza, che e' cio' che
#: serve. Fra i valori accettati c'e' anche ``score_asc``, che sembra «dal peggiore» e non
#: lo e': consegna titoli quasi senza voto in ordine di id. Non va offerto.
ORDER_OPTIONS: dict[str, str] = {
    "Rilevanza": "",
    "Popolarità": "members",
    "Più visti": "views",
    "Valutazione": "score",
}

#: Le lingue dichiarate dal portale. Sono tre, non due: un'app che ragiona per
#: «doppiato si'/no» sbaglia sui donghua, che sono in cinese.
LANG_ITA = "ita"
LANG_JPN = "jpn"

_FIREFOX_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) "
    "Gecko/20100101 Firefox/121.0"
)

_API_HEADERS = {
    "User-Agent": _FIREFOX_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
}

#: Separa, dentro un ``watch_path``, l'episodio dal video.
#:
#: Ne servono due: le risoluzioni si chiedono all'**episodio**, il file si chiede al
#: **video**, e i due numeri vengono da tabelle diverse. Tenerne uno solo costringerebbe a
#: una chiamata in piu' ogni volta per ritrovare l'altro.
_WATCH_SEP = ":"


def make_watch_path(episode_id: object, video_id: object) -> str:
    """L'identificativo di un episodio per questa app: episodio e video insieme."""
    return f"{episode_id}{_WATCH_SEP}{video_id}"


def parse_watch_path(watch_path: str) -> tuple[str, str]:
    """Episodio e video da un ``watch_path``, o due stringhe vuote.

    Accetta anche la forma con il solo numero, che e' quella scritta nella cronologia
    dalle versioni precedenti: li' il numero era il video, e l'episodio non si conosce.
    Tornare ``("", "")`` e' la risposta giusta -- chi chiama rifara' la strada dalla
    scheda invece di interrogare il portale con un identificativo che significa altro.
    """
    testo = str(watch_path or "").strip()
    if _WATCH_SEP not in testo:
        return ("", "")
    episodio, _, video = testo.partition(_WATCH_SEP)
    episodio, video = episodio.strip(), video.strip()
    if not episodio.isdigit() or not video.isdigit():
        return ("", "")
    return (episodio, video)


def sanitize_name(name: str) -> str:
    """Replace characters that are invalid in Windows file/dir names."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", name).strip().strip(".")
    return cleaned or "AnimeUnity"


def ping_domain(base_url: str) -> bool:
    """True se ``base_url`` risponde ed e' davvero AnimeUnity.

    Si chiede l'archivio, cioe' **la cosa senza la quale questo client non lavora**, e si
    guarda che risponda l'impaginatore che ci si aspetta. Un 200 non basterebbe: un
    dominio scaduto e ricomprato, o una pagina di parcheggio, risponderebbero volentieri.

    Prima si cercava un tag ``csrf-token`` nell'HTML. Quel tag non esiste piu' da quando
    il portale e' stato ricostruito, quindi il controllo diceva «non e' AnimeUnity» del
    sito vero di AnimeUnity -- e scartava ogni dominio, compreso quello giusto.
    """
    try:
        with httpx.Client(
            timeout=8.0, follow_redirects=True, verify=False  # noqa: S501
        ) as client:
            response = client.get(
                f"{base_url.rstrip('/')}/api/archive",
                params={"page": 1},
                headers=_API_HEADERS,
            )
            if response.status_code >= 400:
                return False
            dati = response.json()
    except (httpx.HTTPError, OSError, ValueError):
        return False
    return isinstance(dati, dict) and isinstance(dati.get("data"), list) and (
        "current_page" in dati
    )


class DownloadCancelled(Exception):
    """Raised internally when a download is cancelled by the user."""


class _Cadenza:
    """Un passo minimo fra una chiamata e l'altra, condiviso da tutti i fili.

    Il portale accetta 60 richieste al minuto per IP e poi risponde 429. Con i download a
    lotti e i sondaggi in sottofondo quel tetto si tocca davvero, e toccarlo significa
    vedere sparire meta' catalogo senza una spiegazione.

    L'attesa avviene **tenendo il lucchetto**, e non e' una svista: serve proprio che i
    fili si mettano in fila, perche' il limite e' dell'indirizzo IP, non del filo.
    """

    def __init__(self, intervallo: float) -> None:
        self._intervallo = intervallo
        self._lock = threading.Lock()
        self._ultima = 0.0

    def attendi(self) -> None:
        with self._lock:
            manca = self._ultima + self._intervallo - time.monotonic()
            if manca > 0:
                time.sleep(manca)
            self._ultima = time.monotonic()


class AnimeUnityClient:
    """Client sincrono e usabile da piu' fili per l'interfaccia JSON di AnimeUnity.

    Una sola istanza e' condivisa dai fili di lavoro: ``httpx.Client`` regge le richieste
    concorrenti, e la cadenza delle chiamate e' l'unica cosa serializzata.
    """

    def __init__(self, base_url: str = DEFAULT_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self.host = urlparse(self.base_url).netloc
        self._client = httpx.Client(
            headers=_API_HEADERS,
            timeout=30.0,
            follow_redirects=True,
            verify=False,  # noqa: S501 - il certificato cambia con lo specchio
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self._cadenza = _Cadenza(_API_MIN_INTERVAL)

    # ------------------------------------------------------------------ #
    # La chiamata, cadenzata
    # ------------------------------------------------------------------ #
    def _api_get(self, path: str, params: dict | None = None) -> object:
        """Una GET all'interfaccia, rispettando il tetto di richieste al minuto.

        Un 429 non e' un guasto ma un «aspetta»: si aspetta quanto dice il portale e si
        riprova una volta. Riprovare all'infinito trasformerebbe un rallentamento in un
        blocco, e riprovare subito lo peggiorerebbe.
        """
        for ultimo_tentativo in (False, True):
            self._cadenza.attendi()
            response = self._client.get(
                f"{self.base_url}{path}", params=params or {}
            )
            if response.status_code != 429 or ultimo_tentativo:
                break
            attesa = _to_int(response.headers.get("retry-after"), 5) or 5
            time.sleep(min(max(attesa, 1), 60))
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------ #
    # Archivio e ricerca
    # ------------------------------------------------------------------ #
    def search(
        self,
        title: str | None = None,
        *,
        sort_by: str = "",
        page: int = 1,
        language: str = "",
        anime_type: str = "",
        year: str = "",
        status: str = "",
        season: str = "",
    ) -> dict:
        """Interroga l'archivio e torna l'impaginatore, non solo i record.

        L'impaginatore si tiene tutto di proposito: porta ``last_page`` e ``total``, e con
        quelli «c'e' altro da caricare» e' il confronto fra due numeri che il portale
        dichiara, invece di una regola dedotta da quante schede sono arrivate.

        Un termine di ricerca si passa come ``title`` e diventa ``query``: e' lo stesso
        motore di ``/api/search``, ma impaginato. ``/api/search`` consegna al massimo venti
        risultati e non sa andare oltre, quindi serve solo per i suggerimenti.

        I parametri non riconosciuti **non** danno errore: l'archivio li ignora e
        restituisce tutto. Percio' qui si inviano solo nomi misurati, e i vuoti si
        omettono del tutto invece di mandarli vuoti.
        """
        params: dict[str, object] = {"page": max(int(page or 1), 1)}
        if title:
            params["query"] = title
        if sort_by:
            params["sort_by"] = sort_by
        if language:
            params["language"] = language
        if anime_type:
            params["type"] = anime_type
        if year:
            params["year"] = year
        if status:
            params["status"] = status
        if season:
            params["season"] = season
        dati = self._api_get("/api/archive", params)
        return dati if isinstance(dati, dict) else {}

    def suggest(self, query: str) -> list[dict]:
        """I primi risultati per un termine, per il riquadro dei suggerimenti.

        Al massimo venti, e non si puo' chiederne di piu': non e' un limite nostro.
        """
        if not query.strip():
            return []
        dati = self._api_get("/api/search", {"q": query.strip()[:100]})
        voci = dati.get("data") if isinstance(dati, dict) else None
        return voci if isinstance(voci, list) else []

    # ------------------------------------------------------------------ #
    # Episodi
    # ------------------------------------------------------------------ #
    def get_episodes(self, anime_id: object, episodes_count: int = 0) -> list[dict]:
        """Tutti gli episodi di un anime, in una lista sola.

        ``start`` **non e' uno scostamento**: e' un filtro d'intervallo sul numero
        d'episodio, e sceglie quelli il cui ``seq_number_start`` cade fra ``start`` e
        ``start + tab_size - 1``. Di conseguenza una serie con buchi di numerazione, o con
        record che coprono piu' episodi, consegna **pagine corte in mezzo**.

        Per questo il ciclo non si ferma su una pagina corta ma quando ``start`` ha
        superato ``total`` -- dove ``total`` e' il numero d'episodio piu' alto, non quanti
        sono. Misurato: fermarsi sulla prima pagina corta leggeva 231 record su 1155.

        ``episodes_count`` resta solo come rete: se il portale non dichiara un totale, si
        usa quello che la scheda diceva.
        """
        episodi: list[dict] = []
        visti: set[object] = set()
        start = 1
        totale: int | None = None
        passo = EPISODE_BATCH_SIZE
        for _ in range(200):  # una serie piu' lunga di 24000 episodi non esiste
            dati = self._api_get(f"/api/anime/{anime_id}/episodes", {"start": start})
            if not isinstance(dati, dict):
                break
            lotto = dati.get("episodes")
            lotto = lotto if isinstance(lotto, list) else []
            passo = _to_int(dati.get("tab_size"), passo) or passo
            if totale is None:
                totale = _to_int(dati.get("total"), 0) or int(episodes_count or 0)
            for rec in lotto:
                chiave = rec.get("id") if isinstance(rec, dict) else None
                if chiave is not None and chiave not in visti:
                    visti.add(chiave)
                    episodi.append(rec)
            start += passo
            if not totale or start > totale:
                break
        return episodi

    # ------------------------------------------------------------------ #
    # Dal video al file
    # ------------------------------------------------------------------ #
    def _renditions(self, episode_id: object, video_id: object) -> list[int]:
        """Le risoluzioni che quel video ha davvero, dalla piu' alta.

        Il portale le dichiara: non si sondano piu' gli indirizzi uno per uno.

        Il controllo sul video non e' una formalita'. Questo indirizzo vuole l'id
        dell'**episodio**; dandogli quello di un **video** risponde 200 con un contenuto
        perfettamente valido, ma di un altro anime. Non essendoci errore da intercettare,
        l'unica difesa e' pretendere di ritrovare il video che si e' chiesto.
        """
        voci = self._api_get(f"/api/episodes/{episode_id}/downloads")
        if not isinstance(voci, list):
            return []
        for voce in voci:
            if not isinstance(voce, dict) or str(voce.get("id")) != str(video_id):
                continue
            qualita = [
                q
                for q in (
                    _to_int(r.get("quality")) if isinstance(r, dict) else None
                    for r in (voce.get("renditions") or [])
                )
                if q
            ]
            return sorted(set(qualita), reverse=True)
        message = (
            f"Il video {video_id} non compare fra quelli dell'episodio {episode_id}: "
            "l'elenco ricevuto e' di un altro anime."
        )
        raise RuntimeError(message)

    def available_qualities(self, watch_path: str) -> list[str]:
        """Le risoluzioni di quell'episodio, come ``["1080p", "720p"]``.

        Dichiarate dal portale, quindi esatte e gratuite: niente piu' sonde.
        """
        episodio, video = parse_watch_path(watch_path)
        if not episodio or not video:
            return []
        return [f"{q}p" for q in self._renditions(episodio, video)]

    def resolve_download_url(self, watch_path: str, quality: str = "") -> str:
        """L'indirizzo del file per quell'episodio, alla risoluzione voluta se esiste.

        Il ripiego non e' piu' un tentativo: le risoluzioni sono dichiarate, quindi quella
        chiesta o c'e' o non c'e', e quando non c'e' si prende la piu' alta disponibile
        senza chiedere niente a nessuno.

        L'indirizzo finale e' firmato e vale 24 ore. Non si segue il rimando qui: si legge
        l'indirizzo e lo si consegna a chi scarica, che su quello sa riprendere con Range.
        """
        episodio, video = parse_watch_path(watch_path)
        if not episodio or not video:
            message = f"Episodio AnimeUnity non valido: {watch_path!r}."
            raise RuntimeError(message)
        disponibili = self._renditions(episodio, video)
        if not disponibili:
            message = f"Nessuna risoluzione per l'episodio {episodio}."
            raise RuntimeError(message)
        voluta = _to_int((quality or "").rstrip("pP"))
        scelta = voluta if voluta in disponibili else disponibili[0]

        self._cadenza.attendi()
        response = self._client.get(
            f"{self.base_url}/episode-videos/{video}/download",
            params={"quality": scelta},
            follow_redirects=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            destinazione = response.headers.get("location", "")
            if destinazione:
                return destinazione
        response.raise_for_status()
        return str(response.url)

    # ------------------------------------------------------------------ #
    # Binary fetches (posters + episode files)
    # ------------------------------------------------------------------ #
    def fetch_bytes(self, url: str) -> bytes:
        """Fetch a small binary resource (used for poster images)."""
        response = self._client.get(url, headers={"User-Agent": _FIREFOX_UA})
        response.raise_for_status()
        return response.content

    def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        progress: Callable[[int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        on_response: Callable[[object], None] | None = None,
    ) -> None:
        """Stream a file to ``dest_path`` while reporting progress, resuming if possible.

        If a ``.part`` file from a previous interrupted attempt exists, the download
        resumes from where it stopped via an HTTP ``Range`` request (falling back to a
        clean restart if the server ignores it). ``progress`` receives
        ``(downloaded_bytes, total_bytes)`` where ``downloaded_bytes`` is cumulative
        (including already-present bytes) and ``total_bytes`` is ``-1`` when unknown.

        On cancellation (:class:`DownloadCancelled`) or error the ``.part`` file is
        **kept** so the next attempt can resume it. ``on_response`` receives the live
        streaming response so the caller can close it to interrupt a stalled read.
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        timeout = httpx.Timeout(connect=15.0, read=20.0, write=20.0, pool=15.0)

        # Two passes at most: the second only happens if a stale partial forced a clean
        # restart (HTTP 416 Range Not Satisfiable).
        for allow_restart in (True, False):
            existing = tmp_path.stat().st_size if tmp_path.exists() else 0
            headers = {"User-Agent": _FIREFOX_UA}
            if existing > 0:
                headers["Range"] = f"bytes={existing}-"

            with self._client.stream(
                "GET", url, headers=headers, timeout=timeout,
            ) as response:
                if on_response is not None:
                    on_response(response)

                if response.status_code == 416 and existing > 0 and allow_restart:
                    # Our partial is stale / already >= the file size: discard & restart.
                    tmp_path.unlink(missing_ok=True)
                    continue

                response.raise_for_status()

                resuming = existing > 0 and response.status_code == 206
                if resuming:
                    total = _content_range_total(response.headers)
                    if total is None:
                        remaining = _to_int(response.headers.get("Content-Length"))
                        total = existing + remaining if remaining is not None else -1
                    mode, downloaded = "ab", existing
                else:
                    total = _to_int(response.headers.get("Content-Length"), -1)
                    mode, downloaded = "wb", 0

                with tmp_path.open(mode) as handle:
                    for chunk in response.iter_bytes(chunk_size=1024 * 256):
                        if should_cancel and should_cancel():
                            raise DownloadCancelled
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        if progress:
                            progress(downloaded, total)
            break

        tmp_path.replace(dest_path)

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()


def _to_int(value: object, default: int | None = None) -> int | None:
    """Parse an int, returning ``default`` on any failure."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _content_range_total(headers: object) -> int | None:
    """Extract the total size from a ``Content-Range: bytes a-b/total`` header."""
    content_range = headers.get("Content-Range", "") if headers else ""
    if "/" in content_range:
        return _to_int(content_range.rsplit("/", 1)[-1].strip())
    return None


def episode_label(episode: "object") -> str:
    """Return the episode label used in filenames (zero-padded, or ``idN`` fallback)."""
    number = getattr(episode, "number", "") or ""
    if number.isdigit():
        return f"{int(number):02d}"
    if number:
        return number
    return f"id{getattr(episode, 'id', '')}"


def episode_status(
    existing_names: list[str], anime_title: str, episode: "object",
) -> str | None:
    """Return ``"complete"``, ``"partial"`` or ``None`` for an episode.

    Detection is filename-based (independent of the quality tag): a file is matched when
    it starts with ``"<title> - Ep <label>"`` followed by a space or dot, so ``Ep 10``
    never matches ``Ep 100``.
    """
    prefix = f"{sanitize_name(anime_title)} - Ep {episode_label(episode)}"

    def has(suffix: str) -> bool:
        return any(
            name.startswith(prefix)
            and name.endswith(suffix)
            and len(name) > len(prefix)
            and name[len(prefix)] in (" ", ".")
            for name in existing_names
        )

    if has(".mp4"):
        return "complete"
    if has(".mp4.part"):
        return "partial"
    return None
