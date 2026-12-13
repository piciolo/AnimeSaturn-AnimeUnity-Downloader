"""Plain data models used across the GUI.

These are lightweight containers built from the records the scraping layer produces,
decoupled from the network layer so the widgets never touch raw HTML or dictionaries.
"""

from __future__ import annotations

from dataclasses import dataclass, field


def edizione_di(slug: object) -> str:
    """L'edizione che uno slug dichiara, vuota per la maggior parte di essi.

    Un portale puo' tenere il doppiaggio e il sottotitolato **sotto lo stesso anime**:
    AnimeUnity lo fa da quando e' stato ricostruito. L'app mostra una scheda per
    edizione, e quella secondaria porta la propria lingua dopo una chiocciola --
    ``1469-naruto@jpn``. Chi non ne ha una non ha niente da distinguere: la stragrande
    maggioranza degli slug, compresi tutti quelli salvati prima che le edizioni
    esistessero.
    """
    return str(slug or "").partition("@")[2]


def nome_con_edizione(title: str, slug: object = "") -> str:
    """Il nome sotto cui tenere quell'anime sul disco, edizione compresa.

    I file delle due edizioni **non possono stare insieme**: hanno lo stesso titolo e
    quindi lo stesso nome, quindi scaricare l'episodio 1 doppiato dopo averlo scaricato
    sottotitolato sovrascriverebbe il primo -- lo stesso guaio delle tre risoluzioni che
    finivano in un file solo, e si vedrebbe allo stesso modo: un video che non si apre.
    Peggio ancora senza scaricare niente, perche' il segno «gia' presente» guarda i nomi
    nella cartella, e avrebbe dichiarato scaricata l'edizione che non c'e'.

    Separarle per cartella invece che per nome del file ha una ragione: la cartella
    distingue gia' tutto il resto -- la coda, i file ``.part``, il controllo di cio' che
    c'e' su disco e la ricerca della copia locale -- quindi non resta niente da
    insegnare a nessuno. Le raccolte gia' scaricate non si muovono: il marcatore esiste
    solo per l'edizione che prima non era nemmeno apribile.
    """
    edizione = edizione_di(slug)
    return f"{title} (SUB ITA)" if edizione else title


@dataclass
class Anime:
    """A single anime entry as parsed from a catalogue card."""

    slug: str
    title: str
    poster: str
    anime_type: str
    dubbed: bool
    episodes_count: int
    year: str
    score: str
    plot: str = ""
    genres: list[str] = field(default_factory=list)
    # Portale da cui arriva questo risultato. Il valore predefinito copre le voci
    # salvate prima che esistessero piu' sorgenti: venivano tutte da AnimeSaturn.
    source_id: str = "animesaturn"

    @property
    def path(self) -> str:
        """Return the site-relative anime path, e.g. ``/anime/naruto-ita-ZSYWi``."""
        return f"/anime/{self.slug}"

    @property
    def key(self) -> str:
        """Stable identifier for matching async results back to this anime."""
        return self.slug

    @staticmethod
    def from_record(record: dict) -> "Anime":
        """Build an :class:`Anime` from a parsed card record."""
        return Anime(
            slug=record.get("slug") or "",
            title=(record.get("title") or record.get("slug") or "Sconosciuto").strip(),
            poster=record.get("poster") or "",
            anime_type=record.get("type") or "",
            dubbed=bool(record.get("dubbed")),
            episodes_count=int(record.get("episodes_count") or 0),
            year=str(record.get("year") or ""),
            score=str(record.get("score") or ""),
            plot=record.get("plot") or "",
            genres=list(record.get("genres") or []),
            source_id=record.get("source_id") or "animesaturn",
        )


@dataclass
class Episode:
    """A single episode belonging to an :class:`Anime`."""

    number: str
    watch_path: str

    @property
    def number_label(self) -> str:
        """Return a display label like ``Episodio 1``."""
        return f"Episodio {self.number}"

    @property
    def number_value(self) -> float | None:
        """Return the episode number as a float, or ``None`` if not numeric."""
        try:
            return float(str(self.number).replace(",", "."))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def from_record(record: dict) -> "Episode":
        """Build an :class:`Episode` from a parsed record."""
        return Episode(
            number=str(record.get("number") or ""),
            watch_path=record.get("watch_path") or "",
        )
