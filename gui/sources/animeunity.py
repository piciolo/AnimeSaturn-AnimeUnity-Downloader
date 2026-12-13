"""AnimeUnity as a source.

The two portals speak different languages. AnimeSaturn is scraped HTML addressed by
paths (``/anime/<slug>/ep-3``); AnimeUnity is a JSON API addressed by numeric ids. This
adapter translates one into the other so the rest of the app keeps seeing a single shape.

Two mappings are worth knowing:

* ``slug`` carries AnimeUnity's ``<id>-<slug>`` form, which is exactly what its episode
  endpoint expects — so the shared interface can pass a plain slug and this still works.
* ``watch_path`` holds the numeric episode id as text. It is an opaque handle: only the
  source that produced it ever reads it back, so each portal is free to put in whatever
  it needs to play that episode.
"""

from __future__ import annotations

from .animeunity_client import (
    DEFAULT_BASE_URL,
    LANG_ITA,
    LANG_JPN,
    AnimeUnityClient,
    make_watch_path,
)
from .base import AnimeSource


# --- Traduzione dei filtri verso il vocabolario di AnimeUnity --------------- #
#
# Le due dimensioni parlano lingue diverse: AnimeSaturn identifica tipo, stato e
# genere con codici numerici suoi, AnimeUnity con parole. Le corrispondenze qui
# sotto sono state ricavate interrogando il portale, non a memoria: i nomi dei
# generi sono quelli che compaiono davvero nei suoi record.
#
# Cio' che non si sa tradurre NON viene ignorato: la ricerca su questo portale
# viene saltata del tutto. Restituire risultati non filtrati sarebbe peggio che
# non restituirne -- e' esattamente il difetto per cui, filtrando per anno, si
# vedevano anime di altri anni.
#: Le risoluzioni che questo portale serve per lo stesso episodio.
#:
#: Misurate su un episodio vero: 1080p 291 MB, 720p 164 MB, 480p 104 MB; 360p non
#: esiste. Sono una preferenza e non una garanzia -- non tutti gli episodi le hanno
#: tutte -- e chi risolve ripiega su cio' che il portale da' quando manca quella chiesta.
QUALITY_OPTIONS: dict[str, str] = {
    "Migliore disponibile": "",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
}

# I valori sono quelli che il portale stesso dichiara nella pagina dell'archivio, e che
# rifiuta con un 422 quando sono sbagliati: non sono dedotti.
_TYPE_MAP = {"1": "tv", "2": "movie", "3": "ova", "4": "special", "5": "ona"}
_STATE_MAP = {"0": "ongoing", "1": "completed"}
# Le stagioni il portale le chiama come le chiamiamo noi: qui non si traduce piu' niente,
# e la tabella resta solo per dire quali sono quelle ammesse.
_SEASON_MAP = {
    "spring": "spring",
    "summer": "summer",
    "fall": "fall",
    "winter": "winter",
}

#: L'ordinamento chiesto dall'app, nel valore che il portale accetta.
#:
#: «Rilevanza» e' la stringa vuota di proposito: senza ordinamento l'archivio mette in
#: ordine di titolo, ma insieme a un termine di ricerca ordina per pertinenza.
_ORDER_MAP = {"standard": "", "ongoing": "members", "newest": "latest"}

#: Il doppiaggio chiesto dall'app, nella lingua che il portale sa filtrare -- e una sola
#: delle due si puo' chiedere cosi'. ``language=ita`` vincola davvero: su «naruto» porta
#: 14 record invece di 23. ``language=jpn`` no, perche' quasi ogni anime ha una traccia
#: giapponese: stessi 23. In cambio escluderebbe i 176 donghua che hanno la sola traccia
#: cinese -- misurato: «4 Cut Hero» sparisce chiedendo ``jpn`` -- e quelli non sono
#: doppiati, cioe' sono esattamente cio' che «solo sottotitolati» vuole vedere. Quindi
#: per i sottotitolati non si chiede niente al portale e si filtra qui sotto.
_DUB_LANG = {"1": LANG_ITA}
# Genere di AnimeSaturn (id) -> nome usato da AnimeUnity. Le voci assenti sono
# volute: per quei generi il portale non ha un equivalente verificato.
_GENRE_MAP = {
    "1": "Action", "2": "Adventure", "3": "Martial Arts", "4": "Comedy",
    "7": "Drama", "8": "Ecchi", "9": "Fantasy", "10": "Game", "11": "Harem",
    "12": "Historical", "13": "Horror", "14": "Josei", "18": "Mecha",
    "19": "Military", "20": "Music", "21": "Mystery", "22": "Parody",
    "24": "Psychological", "25": "Romance", "26": "Samurai", "27": "School",
    "28": "Sci-fi", "29": "Seinen", "30": "Shoujo", "31": "Girls Love",
    "32": "Shounen", "33": "Boys Love", "34": "Slice of Life", "35": "Space",
    "36": "Sports", "37": "Supernatural", "38": "Super Power", "39": "Thriller",
    "40": "Vampire", "41": "Boys Love", "42": "Girls Love", "43": "Hentai",
    "46": "Romance", "48": "Racing", "49": "Isekai",
}





def _lingue(record: dict) -> set[str]:
    """Le lingue in cui quell'anime esiste, secondo il portale.

    Sono dichiarate in ``variants``, una voce per lingua. E sono piu' di due: oltre a
    ``ita`` e ``jpn`` c'e' ``chn`` per i donghua, quindi un ragionamento a interruttore
    («doppiato si'/no») sbaglierebbe su quelli.
    """
    return {
        str(v.get("language") or "")
        for v in (record.get("variants") or [])
        if isinstance(v, dict) and v.get("language")
    }


def _doppiato(record: dict) -> bool:
    """Se quell'anime esiste doppiato in italiano.

    Una regola sola, per il filtro e per la scheda. Scritte separate, basterebbe che una
    leggesse ``1`` e l'altra ``True`` perche' una scheda si dichiari doppiata e il filtro
    «solo sottotitolati» la tenga comunque.
    """
    return LANG_ITA in _lingue(record)


def _edizioni(record: dict) -> list[tuple[str, bool]]:
    """Le edizioni da mostrare di quell'anime: una per lingua d'ascolto.

    Il portale ricostruito tiene doppiaggio e sottotitolato sotto **lo stesso id** --
    dichiarati in ``variants``, e poi traccia per traccia dentro ``videos`` di ogni
    episodio. L'app invece ragiona come i portali da cui viene: una scheda, una lingua,
    con la scritta DUB o senza. Lasciato com'era, un anime con entrambe compariva una
    volta sola e in italiano, e il suo sottotitolato non era raggiungibile in nessun
    modo: escluso da «solo sottotitolati» perche' doppiato, e servito in italiano
    sotto «Sub e Dub».

    Le tracce non italiane si accorpano in un'edizione sola: a chi guarda interessa che
    non sia doppiato, non se l'originale sia giapponese o cinese. Fra quelle si preferisce
    ``jpn``, che e' la lingua di quasi tutto il catalogo.

    Un record che non dichiara lingue resta una scheda sola. Non e' un caso teorico: i
    campi di questo portale arrivano vuoti piu' spesso di quanto si creda, e inventargli
    un'edizione lo farebbe sparire dai filtri invece di mostrarlo.
    """
    lingue = _lingue(record)
    altre = sorted(lingue - {LANG_ITA})
    edizioni: list[tuple[str, bool]] = []
    if LANG_ITA in lingue:
        edizioni.append((LANG_ITA, True))
    if altre:
        edizioni.append((LANG_JPN if LANG_JPN in altre else altre[0], False))
    return edizioni or [("", False)]


def _locandina(record: dict) -> str:
    """L'indirizzo della locandina, qualunque forma il portale usi.

    Ne pubblica due: ``images`` con gli originali e ``image_variants`` con i ritagli per
    larghezza. Si prende l'originale, e le varianti restano il ripiego: una scheda senza
    immagine si nota, e non c'e' ragione di mostrarne una vuota se un indirizzo c'e'.
    """
    immagini = record.get("images")
    if isinstance(immagini, dict) and immagini.get("poster"):
        return str(immagini["poster"])
    varianti = record.get("image_variants")
    if isinstance(varianti, dict) and isinstance(varianti.get("poster"), dict):
        per_larghezza = varianti["poster"]
        for chiave in sorted(per_larghezza, key=lambda k: -int(k) if str(k).isdigit() else 0):
            if per_larghezza.get(chiave):
                return str(per_larghezza[chiave])
    return ""


def _video_scelto(episodio: dict, lingua: str = "") -> object:
    """La traccia da scaricare per quell'episodio, nella lingua dell'edizione aperta.

    L'ordine di ``videos`` **non e' stabile** -- misurato: su alcuni anime il giapponese
    viene prima del cinese -- quindi si sceglie leggendo la lingua, mai prendendo la
    prima. Senza la lingua chiesta si tiene la prima disponibile: meglio l'episodio in
    un'altra lingua che nessun episodio.

    Con ``lingua`` la scelta e' **secca**: quella traccia o niente. Ripiegare sarebbe
    peggio del buco, perche' il ripiego naturale e' l'italiano e finirebbe esattamente
    dove non deve, cioe' in mano a chi ha aperto l'edizione sottotitolata. Un episodio
    senza quella traccia non esiste in quell'edizione, e l'elenco lo dice saltandolo.

    Senza ``lingua`` l'ordine resta quello di prima, l'italiano per primo: e' il caso
    degli slug salvati quando l'edizione non esisteva ancora, e cambiarlo cambierebbe
    sotto i piedi la lingua di una serie gia' iniziata.
    """
    video = [v for v in (episodio.get("videos") or []) if isinstance(v, dict)]
    if lingua:
        return next(
            (v["id"] for v in video if v.get("language") == lingua and v.get("id")),
            None,
        )
    for voluta in (LANG_ITA, LANG_JPN):
        for v in video:
            if v.get("language") == voluta and v.get("id"):
                return v["id"]
    return video[0].get("id") if video and video[0].get("id") else None


def _quanti_episodi(record: dict) -> int:
    """Quanti episodi ci sono, che non e' quanti ne sono previsti.

    ``total_episodes`` e' il totale **annunciato** della serie, e finche' va in onda il
    portale lo tiene a zero perche' non lo sa ancora. Letto da solo diceva «0 ep» su
    ogni anime in corso -- misurato su One Piece, che di episodi ne ha 1180 -- e la
    scheda in corso e' proprio quella che si va a cercare.

    Il ripiego e' ``next_episode_number``, il numero della prossima puntata attesa:
    quelle uscite sono una di meno (One Piece: 1181 atteso, 1180 disponibili). Sulle
    serie concluse il portale non lo manda affatto, quindi non c'e' da sceglierlo.
    """
    for chiave, scarto in (("total_episodes", 0), ("next_episode_number", 1)):
        try:
            quanti = int(record.get(chiave) or 0) - scarto
        except (TypeError, ValueError):
            continue
        if quanti > 0:
            return quanti
    return 0


def _tradotti(valori: list[str], tabella: dict[str, str]) -> list[str] | None:
    """I valori tradotti, o ``None`` se anche uno solo non ha corrispondenza."""
    fuori = [tabella.get(str(v)) for v in valori]
    return None if any(x is None for x in fuori) else fuori


def _record_passa(
    record: dict, richiesti: dict[str, list[str]], dub: str = ""
) -> bool:
    """Controlla il record contro i filtri, qualunque cosa abbia fatto il portale.

    E' la garanzia: l'API accetta un valore solo per campo, quindi con una scelta
    multipla il vincolo non puo' viaggiare nella richiesta. Qui invece vale sempre.

    Il doppiaggio **non** si decide qui, e ``dub`` resta solo per chi chiama da fuori:
    un anime con entrambe le tracce diventa due schede (vedi :func:`_edizioni`), e
    scartare il record intero ne perderebbe una. La scelta si fa per edizione, dentro
    ``search``, dove si sa quale delle due si sta per mostrare.
    """
    if dub and not any(doppiata == (dub == "1") for _, doppiata in _edizioni(record)):
        return False

    anni = richiesti.get("year") or []
    if anni and str(record.get("year") or "") not in {str(a) for a in anni}:
        return False

    tipi = _tradotti(richiesti.get("type") or [], _TYPE_MAP)
    if tipi and str(record.get("type") or "") not in tipi:
        return False

    # Lo stato sta nelle varianti, non nel campo dell'anime: il portale filtra su quelle,
    # e un record con ``default_status`` «completato» puo' avere una variante «in corso».
    # Leggerlo dal campo dell'anime farebbe litigare questo controllo con la richiesta.
    stati = _tradotti(richiesti.get("state") or [], _STATE_MAP)
    if stati:
        suoi = {
            str(v.get("status") or "")
            for v in (record.get("variants") or [])
            if isinstance(v, dict)
        } or {str(record.get("default_status") or "")}
        if not suoi.intersection(stati):
            return False

    stagioni = _tradotti(richiesti.get("season") or [], _SEASON_MAP)
    if stagioni and str(record.get("season") or "") not in stagioni:
        return False

    generi = _tradotti(richiesti.get("category") or [], _GENRE_MAP)
    if generi:
        suoi = {
            g.get("name")
            for g in (record.get("genres") or [])
            if isinstance(g, dict)
        }
        if not suoi.intersection(generi):
            return False
    return True


class AnimeUnitySource(AnimeSource):
    """The second portal, so an anime missing from one site can be found on the other."""

    id = "animeunity"
    label = "AnimeUnity"

    def __init__(
        self,
        client: AnimeUnityClient | None = None,
        base_url: str | None = None,
    ) -> None:
        # ``base_url`` comes from the published domain list: the portal moves,
        # and having it fixed in the client is what made it unreachable.
        self.client = client or AnimeUnityClient(base_url or DEFAULT_BASE_URL)

    # ------------------------------------------------------------------ #
    def quality_options(self) -> dict[str, str]:
        return dict(QUALITY_OPTIONS)

    def available_qualities(self, watch_path: str) -> list[str]:
        return self.client.available_qualities(str(watch_path).strip())

    def expressible_filters(self) -> dict[str, set[str] | None]:
        """La lingua originale qui non esiste; degli altri, solo i valori tradotti.

        Si ricava dalle tabelle di traduzione invece di elencare i casi a mano: il giorno
        che si verifica come questo portale chiama «Magia», quella voce torna
        selezionabile da se'. Un elenco scritto a mano sarebbe invecchiato in silenzio,
        ed e' lo stesso difetto che questa modifica esiste per chiudere.

        Attenzione a cosa dice e cosa non dice: i generi fuori tabella non sono
        impossibili, sono **non ancora tradotti** -- il filtro dei generi su questo
        portale lo applica l'app sui risultati, perche' l'archivio risponde con un errore
        a quel campo. La lingua invece non tornera' mai: il dato non c'e'.
        """
        return {
            "language": None,
            "type": set(_TYPE_MAP),
            "state": set(_STATE_MAP),
            "season": set(_SEASON_MAP),
            "category": set(_GENRE_MAP),
        }

    # ------------------------------------------------------------------ #
    def search(
        self,
        title: str | None = None,
        *,
        sort: str = "standard",
        page: int = 1,
        dub: str = "",
        filters: dict | None = None,
    ) -> list[dict]:
        richiesti = {k: [str(x) for x in v] for k, v in (filters or {}).items() if v}
        # La lingua originale non esiste fra i dati di questo portale: se e'
        # richiesta, questa ricerca non e' esprimibile qui.
        if richiesti.get("language"):
            return []
        for chiave, tabella in (
            ("type", _TYPE_MAP),
            ("state", _STATE_MAP),
            ("season", _SEASON_MAP),
            ("category", _GENRE_MAP),
        ):
            if richiesti.get(chiave) and _tradotti(richiesti[chiave], tabella) is None:
                return []

        # Un solo valore viaggia nella richiesta; con una scelta multipla il campo
        # resta libero e a decidere e' il controllo sui risultati.
        def uno(chiave: str, tabella: dict[str, str] | None = None) -> str:
            valori = richiesti.get(chiave) or []
            if len(valori) != 1:
                return ""
            return tabella[valori[0]] if tabella else valori[0]

        # Una pagina, una richiesta. Prima ne servivano tre: per «solo sottotitolati» si
        # leggeva una finestra di novanta record e se ne scartavano a mano. Il vincolo
        # che il portale sa applicare e' «doppiati» (``language=ita``); i sottotitolati
        # restano affar nostro, ma si decidono su una pagina sola, qui sotto.
        pagina = self.client.search(
            title or None,
            sort_by=_ORDER_MAP.get(sort, ""),
            page=max(page, 1),
            language=_DUB_LANG.get(dub, ""),
            anime_type=uno("type", _TYPE_MAP),
            year=uno("year"),
            status=uno("state", _STATE_MAP),
            season=uno("season", _SEASON_MAP),
        )
        grezzi = pagina.get("data") or []
        records = [r for r in grezzi if _record_passa(r, richiesti)]
        return self.tag(
            [
                self._to_card(r, lingua, doppiata)
                for r in records
                for lingua, doppiata in _edizioni(r)
                if not dub or doppiata == (dub == "1")
            ]
        )

    def suggest(self, query: str) -> list[dict]:
        """I primi risultati per un termine, dall'indirizzo che il portale dedica a questo.

        Adesso ce n'e' uno: consegna fino a venti risultati gia' ordinati per pertinenza,
        e costa una richiesta sola invece di una pagina intera d'archivio.

        Il ``catch`` largo e' per la rete -- un suggerimento che non arriva non deve
        bloccare chi sta scrivendo -- ma inghiotte anche gli errori di chiamata: quando
        la firma del client e' cambiata, questo e' rimasto a chiamarla com'era e il menu
        e' diventato muto senza dirlo. Per questo la prova dal vivo lo esercita.
        """
        if not query or len(query) < 2:
            return []
        try:
            records = self.client.suggest(query)
        except Exception:  # noqa: BLE001 - suggestions are a convenience, never fatal
            return []
        # Le stesse chiavi che emette `search`, non altre. Qui `episodes_count` si
        # chiamava `episodes` e `dubbed` mancava del tutto: chi consuma un
        # suggerimento legge i nomi della ricerca, quindi cliccarne uno sollevava
        # KeyError. Sotto l'eseguibile, dove non c'e' una console che mostri la
        # traccia, l'effetto era che il clic non faceva niente -- l'intero menu a
        # tendina muto, e nessun modo di capire perche'.
        return self.tag(
            [
                {
                    "title": card["title"],
                    "slug": card["slug"],
                    "poster": card["poster"],
                    "year": card["year"],
                    "episodes_count": card["episodes_count"],
                    "dubbed": card["dubbed"],
                    "type": card["type"],
                }
                for card in (
                    # Anche qui una scheda per edizione, altrimenti il suggerimento
                    # aprirebbe l'italiano a chi ha cercato il sottotitolato. Il taglio
                    # a dieci si applica dopo, sulle schede: su venti record tagliati
                    # prima, le edizioni della ventesima non comparirebbero mai.
                    self._to_card(r, lingua, doppiata)
                    for r in records
                    for lingua, doppiata in _edizioni(r)
                )
            ][:10]
        )

    def fetch_anime_detail(self, slug: str, episodes_count: int = 0) -> dict:
        """Episodes for ``<id>-<slug>``, or ``<id>-<slug>@<lingua>`` for an edition.

        The endpoint returns episodes in ranges, so it needs to know how many to ask for;
        when the caller does not say, a generous ceiling covers even very long series.

        Il marcatore dopo la chiocciola e' l'edizione: dice quale traccia prendere quando
        l'episodio ne ha piu' d'una. Senza marcatore si resta a com'era, cioe' l'italiano
        per primo -- ed e' voluto, perche' gli slug salvati prima di questa modifica, nei
        preferiti e nella cronologia, non ne hanno uno e devono continuare a indicare
        quello che indicavano.
        """
        base, _, lingua = str(slug).partition("@")
        anime_id = base.split("-", 1)[0]
        records = self.client.get_episodes(anime_id, episodes_count or 0)

        def elenco(voluta: str) -> list[dict]:
            trovati = []
            for rec in records:
                video = _video_scelto(rec, voluta)
                if not rec.get("id") or not video:
                    continue
                trovati.append(
                    {
                        "number": str(rec.get("number") or ""),
                        # Due numeri, non uno: le risoluzioni si chiedono all'episodio,
                        # il file al video, e vengono da tabelle diverse.
                        "watch_path": make_watch_path(rec["id"], video),
                    }
                )
            return trovati

        episodes = elenco(lingua)
        # La rete di sicurezza, e si vede a quali condizioni scatta: una lingua chiesta,
        # degli episodi esistenti, e nemmeno uno che la dichiari. Vorrebbe dire che la
        # lingua sta nella scheda dell'anime ma non nei suoi video, e allora una pagina
        # vuota non informerebbe nessuno -- meglio gli episodi che ci sono. Se il portale
        # smettesse di etichettare le tracce, l'edizione sparirebbe senza questa riga.
        if lingua and records and not episodes:
            episodes = elenco("")
        return {"episodes": episodes, "plot": "", "genres": []}

    def resolve_download_url(self, watch_path: str, quality: str = "") -> str:
        return self.client.resolve_download_url(str(watch_path).strip(), quality)

    def close(self) -> None:
        self.client.close()

    # ------------------------------------------------------------------ #
    @staticmethod
    def _to_card(  # noqa: C901 - una mappatura, non una logica
        record: dict, lingua: str = "", doppiata: bool | None = None
    ) -> dict:
        """Turn an AnimeUnity API record into the card shape the app already renders.

        ``lingua`` e ``doppiata`` sono l'edizione che questa scheda rappresenta. Senza,
        si prende la prima che il record offre, cioe' l'italiana quando esiste: e' il
        comportamento di prima, per i pochi punti che chiamano senza saperne nulla.
        """
        title = (
            record.get("title")
            or record.get("title_it")
            or record.get("title_ja")
            or record.get("slug")
            or "Sconosciuto"
        )
        anime_id = record.get("id")
        slug = record.get("slug") or ""
        # Portals list the same work under different languages — one uses the romanised
        # Japanese title, the other the English one. Keeping every name AnimeUnity gives
        # lets the merge recognise them as one anime instead of showing it twice.
        aliases = [
            str(v).strip()
            for v in (record.get("title"), record.get("title_ja"), record.get("title_it"))
            if v and str(v).strip() and str(v) != "None"
        ]
        edizioni = _edizioni(record)
        if doppiata is None:
            lingua, doppiata = edizioni[0]
        # Its episode endpoint is addressed as "<id>-<slug>", so that is the slug.
        identificativo = f"{anime_id}-{slug}" if anime_id else slug
        # Il marcatore si appende **solo quando senza di esso le due edizioni avrebbero
        # lo stesso identificativo**, e solo a quella sottotitolata. Cosi' ogni slug gia'
        # salvato -- un preferito, una riga di cronologia, un punto di ripresa -- continua
        # a indicare cio' che indicava, e le stringhe nuove esistono soltanto per
        # l'edizione che prima non era apribile in nessun modo. Appenderlo sempre avrebbe
        # fatto comparire due volte nei preferiti lo stesso anime, una per ciascuna forma.
        if len(edizioni) > 1 and not doppiata and lingua:
            identificativo = f"{identificativo}@{lingua}"
        return {
            "slug": identificativo,
            "aliases": aliases,
            "title": str(title).strip(),
            "poster": _locandina(record),
            "type": record.get("type") or "",
            "dubbed": bool(doppiata),
            "episodes_count": _quanti_episodi(record),
            "year": str(record.get("year") or ""),
            "score": str(record.get("score") or ""),
            "plot": record.get("plot") or "",
            "genres": [
                genre.get("name", "")
                for genre in (record.get("genres") or [])
                if isinstance(genre, dict)
            ],
        }
