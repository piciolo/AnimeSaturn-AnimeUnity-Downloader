# -*- coding: utf-8 -*-
"""Dall'episodio al file su AnimeUnity: le regole che sbagliano in silenzio.

Sostituisce ``verify_probe.py``, che non aveva piu' un soggetto: provava il sondaggio a
colpi di richieste Range, e quel sondaggio non esiste piu'. Il portale ricostruito
**dichiara** le risoluzioni, quindi non c'e' nulla da indovinare.

Al suo posto c'e' una preoccupazione peggiore, e il motivo per cui questo file esiste:
l'indirizzo che elenca i download vuole l'id dell'**episodio**, ma i video hanno id dello
stesso tipo e nello stesso intervallo. Dandogli quello di un video il portale risponde
**200, con un contenuto valido, di un altro anime**. Non c'e' eccezione da intercettare,
non c'e' campo che non torni: senza un controllo, un utente scaricherebbe la puntata
sbagliata di una serie che non ha chiesto, e il nome del file direbbe quella giusta.

La rete non si tocca: il client e' finto, cosi' ogni risposta si puo' chiedere a comando
-- compresa quella che mente.

Uso: python verify_downloads.py
"""

from __future__ import annotations

import sys
import time

sys.path.insert(0, r"F:\AnimeSaturnDownloader\Windows APP")

from gui.models import edizione_di, nome_con_edizione  # noqa: E402
from gui.sources.animeunity_client import (  # noqa: E402
    AnimeUnityClient,
    make_watch_path,
    parse_watch_path,
)

guai = 0


def prova(nome: str, ok: bool, dettaglio: str = "") -> None:
    global guai
    if not ok:
        guai += 1
    print("  %s %s" % ("ok  " if ok else "NO  ", nome))
    if not ok and dettaglio:
        print("       " + dettaglio)


class Risposta:
    def __init__(self, stato: int, dati: object, headers: dict | None = None) -> None:
        self.status_code = stato
        self._dati = dati
        self.headers = headers or {}
        self.url = "https://finto/"

    def json(self) -> object:
        return self._dati

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError("stato %d" % self.status_code)


class ClienteFinto:
    """Risponde quel che gli si dice, e si ricorda cosa gli e' stato chiesto."""

    def __init__(self, risposte: dict) -> None:
        self.risposte = risposte
        self.chiesti: list[str] = []

    def get(self, url: str, params: dict | None = None, **kw) -> Risposta:
        self.chiesti.append(url)
        for pezzo, risposta in self.risposte.items():
            if pezzo in url:
                if callable(risposta):
                    return risposta(params or {})
                return risposta
        return Risposta(404, {})


def client_con(risposte: dict) -> tuple[AnimeUnityClient, ClienteFinto]:
    c = AnimeUnityClient()
    finto = ClienteFinto(risposte)
    c._client = finto
    c._cadenza._intervallo = 0.0  # la cadenza si prova a parte
    return c, finto


# Un episodio vero: l'episodio 900, con due tracce. Il 901 e' un VIDEO, non un episodio.
SCARICABILI = [
    {"id": 901, "language": "ita", "renditions": [
        {"quality": 480, "size": 1}, {"quality": 1080, "size": 3},
        {"quality": 720, "size": 2}]},
    {"id": 902, "language": "jpn", "renditions": [{"quality": 720, "size": 2}]},
]
# Cosa risponde il portale se gli si da' l'id di un VIDEO: un altro anime, senza errore.
ALTRO_ANIME = [{"id": 555, "language": "ita", "renditions": [{"quality": 360, "size": 9}]}]

print("le risoluzioni che il portale dichiara:")
c, finto = client_con({"/api/episodes/900/downloads": Risposta(200, SCARICABILI)})
# Una chiamata sola per prova: il dettaglio di `prova` viene valutato comunque, quindi
# ripetere la chiamata dentro il messaggio falserebbe il conteggio delle richieste.
qual_ita = c.available_qualities(make_watch_path(900, 901))
qual_jpn = c.available_qualities(make_watch_path(900, 902))
prova("arrivano dalla piu' alta alla piu' bassa",
      qual_ita == ["1080p", "720p", "480p"], "%r" % qual_ita)
prova("e sono quelle di QUEL video, non dell'episodio in blocco",
      qual_jpn == ["720p"], "%r" % qual_jpn)
prova("senza sondare niente: una richiesta sola",
      len([u for u in finto.chiesti if "downloads" in u]) == 2,
      "richieste = %r" % finto.chiesti)

print()
print("la trappola che non alza eccezioni:")
c, _ = client_con({"/api/episodes/901/downloads": Risposta(200, ALTRO_ANIME)})
try:
    c.available_qualities(make_watch_path(901, 901))
    prova("dare un video dove va un episodio viene fermato", False,
          "ha accettato un elenco che non contiene il video chiesto")
except RuntimeError as exc:
    prova("dare un video dove va un episodio viene fermato",
          "non compare" in str(exc), str(exc)[:90])
    prova("e il messaggio dice che l'elenco e' di un altro anime",
          "altro anime" in str(exc), str(exc)[:90])

print()
print("la scelta della risoluzione:")


def scarica(params: dict) -> Risposta:
    q = params.get("quality")
    return Risposta(302, {}, {"location": "https://cdn.finto/%sp.mp4?token=x" % q})


c, finto = client_con({
    "/api/episodes/900/downloads": Risposta(200, SCARICABILI),
    "/episode-videos/901/download": scarica,
})
wp = make_watch_path(900, 901)
prova("quella chiesta, quando c'e'",
      c.resolve_download_url(wp, "720p") == "https://cdn.finto/720p.mp4?token=x",
      "%r" % c.resolve_download_url(wp, "720p"))
prova("la piu' alta, quando quella chiesta non c'e'",
      c.resolve_download_url(wp, "2160p") == "https://cdn.finto/1080p.mp4?token=x",
      "%r" % c.resolve_download_url(wp, "2160p"))
prova("e la piu' alta anche senza preferenza",
      c.resolve_download_url(wp, "") == "https://cdn.finto/1080p.mp4?token=x")
prova("si legge il rimando invece di seguirlo: l'indirizzo firmato va a chi scarica, "
      "che su quello sa riprendere",
      "cdn.finto" in c.resolve_download_url(wp, "720p"))

print()
print("un identificativo malformato non diventa una richiesta:")
for cattivo in ("", "900", "abc:def", "900:", ":901", "900:901:902"):
    c, finto = client_con({})
    prova("%-14r non interroga nessuno" % cattivo,
          c.available_qualities(cattivo) == [] and not finto.chiesti,
          "chiesti = %r" % finto.chiesti)
prova("e quello buono si rilegge intero",
      parse_watch_path(make_watch_path(900, 901)) == ("900", "901"))

print()
print("la cadenza, che tiene il portale sotto le 60 richieste al minuto:")
c, _ = client_con({"/api/archive": Risposta(200, {"data": [], "current_page": 1})})
c._cadenza._intervallo = 0.3
inizio = time.monotonic()
for _ in range(3):
    c.search(page=1)
passato = time.monotonic() - inizio
prova("tre chiamate non partono tutte insieme", passato >= 0.55,
      "sono passati %.2f s, attesi almeno 0.60" % passato)

print()
print("le due edizioni non si scrivono addosso:")
prova("l'edizione predefinita tiene la cartella di sempre",
      nome_con_edizione("Naruto", "1469-naruto") == "Naruto")
prova("la sottotitolata ha la sua",
      nome_con_edizione("Naruto", "1469-naruto@jpn") == "Naruto (SUB ITA)")
prova("e la distinzione regge anche su una traccia che non e' il giapponese",
      nome_con_edizione("Fei Ren Zai", "900-fei-ren-zai@chn") == "Fei Ren Zai (SUB ITA)")
for slug in ("", None, "naruto-ita-ZSYWi", "1469-naruto"):
    prova("%-18r non muove niente" % slug,
          nome_con_edizione("Naruto", slug) == "Naruto")
prova("l'edizione si rilegge dallo slug", edizione_di("1469-naruto@jpn") == "jpn")

print()
print("tutto a posto" if guai == 0 else "%d prove fallite" % guai)
sys.exit(1 if guai else 0)
