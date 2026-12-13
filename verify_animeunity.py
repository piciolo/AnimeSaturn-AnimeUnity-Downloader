# -*- coding: utf-8 -*-
"""AnimeUnity contro il sito vero: dall'archivio fino ai byte del video.

Il portale e' stato ricostruito su Laravel e il client riscritto di conseguenza. Questa
prova passa dove passa l'utente: la sorgente intera, non il client sotto, perche' fra i
due c'e' la mappatura dei campi -- ed e' li' che si annidano gli errori silenziosi, dove
un nome cambiato non alza niente e produce una scheda con l'anno vuoto o «0 episodi».

Tre controlli valgono piu' degli altri, e sono tutti cose che sbagliano senza dirlo:

* la **serie lunga**: ``start`` non e' uno scostamento ma un filtro d'intervallo, e
  fermarsi sulla prima pagina corta leggeva 231 record su 1155.
* la **serie in corso**: ``total_episodes`` e' il totale annunciato, e finche' l'anime va
  in onda il portale lo tiene a zero. Letto da solo, One Piece diceva «0 episodi».
* lo **scambio di identificativi**: l'elenco dei download vuole l'id dell'episodio, e
  dandogli quello di un video risponde 200 con i dati di un altro anime.

Serve la rete: e' il punto. Un portale che cambia sotto i piedi non lo scopre nessuna
prova con un client finto.

Uso: python verify_animeunity.py
"""

from __future__ import annotations

import sys
import urllib.parse

sys.path.insert(0, r"F:\AnimeSaturnDownloader\Windows APP")

import httpx  # noqa: E402

from gui.net import build_filename, quality_in_url  # noqa: E402
from gui.models import Episode, nome_con_edizione  # noqa: E402
from gui.sources.animeunity import AnimeUnitySource  # noqa: E402
from gui.sources.animeunity_client import (  # noqa: E402
    DEFAULT_BASE_URL,
    make_watch_path,
    parse_watch_path,
    ping_domain,
)

guai = 0


def sicuro(testo: object) -> str:
    """Il testo reso stampabile su questa console, che non sa scrivere ogni accento."""
    codifica = getattr(sys.stdout, "encoding", None) or "ascii"
    return str(testo).encode(codifica, "replace").decode(codifica, "replace")


def prova(nome: str, ok: bool, dettaglio: object = "") -> None:
    global guai
    if not ok:
        guai += 1
    print("  %s %s" % ("ok  " if ok else "NO  ", sicuro(nome)))
    if not ok and dettaglio:
        print("       " + sicuro(dettaglio))


print("il portale risponde ed e' lui:")
prova("ping sul dominio", ping_domain(DEFAULT_BASE_URL))
prova("e dice di no a un sito qualunque", not ping_domain("https://example.com"))

src = AnimeUnitySource()

print()
print("il catalogo arriva come schede:")
schede = src.search(page=1)
prova("una pagina piena", len(schede) == 30, "schede = %d" % len(schede))
c = schede[0] if schede else {}
prova("con un titolo", bool(c.get("title")), c.get("title"))
prova("con la locandina", str(c.get("poster")).startswith("http"), c.get("poster"))
prova("con l'anno", str(c.get("year")).isdigit(), c.get("year"))
prova("e con l'identificativo «id-slug»",
      "-" in str(c.get("slug")) and str(c.get("slug")).split("-")[0].isdigit(),
      c.get("slug"))

print()
print("una serie ancora in onda dichiara i suoi episodi:")
op = src.suggest("one piece")
primo = op[0] if op else {}
prova("«One Piece» non dice «0 episodi»", int(primo.get("episodes_count") or 0) > 1000,
      "episodes_count = %r" % primo.get("episodes_count"))

print()
print("i filtri mordono:")
dop = src.search(page=1, dub="1")
prova("«doppiati»: tutte le schede lo sono",
      bool(dop) and all(s.get("dubbed") for s in dop),
      "doppiate %d su %d" % (sum(1 for s in dop if s.get("dubbed")), len(dop)))
sot = src.search(page=1, dub="0")
prova("«sottotitolati»: la pagina resta piena, senza finestre da 90 record",
      len(sot) >= 25, "schede = %d" % len(sot))
# La prova che mancava, ed e' per questo che il filtro rotto non si e' visto: una
# pagina piena puo' esserlo di schede doppiate. Chiedere «ha il giapponese» le
# lasciava passare tutte.
prova("«sottotitolati»: e nessuna di quelle schede e' doppiata",
      all(not s.get("dubbed") for s in sot),
      "doppiate %d su %d" % (sum(1 for s in sot if s.get("dubbed")), len(sot)))
film = src.search(page=1, filters={"type": ["2"]})
prova("tipo «film»: tutte le schede sono film",
      bool(film) and all((s.get("type") or "") == "movie" for s in film),
      sorted({s.get("type") for s in film}))

print()
print("un anime che esiste in due lingue diventa due schede:")
nar = [s for s in src.search(title="naruto") if str(s.get("title")).lower() == "naruto"]
doppiata = next((s for s in nar if s.get("dubbed")), {})
sottotitolata = next((s for s in nar if not s.get("dubbed")), {})
prova("«Naruto» esce doppiato e sottotitolato", len(nar) == 2,
      [(s.get("slug"), s.get("dubbed")) for s in nar])
prova("il doppiato tiene lo slug di sempre, senza marcatore",
      "@" not in str(doppiata.get("slug", "@")), doppiata.get("slug"))
prova("il sottotitolato dichiara la sua lingua",
      str(sottotitolata.get("slug", "")).endswith("@jpn"), sottotitolata.get("slug"))
solo_sot = [s.get("slug") for s in src.search(title="naruto", dub="0")
            if str(s.get("title")).lower() == "naruto"]
solo_dop = [s.get("slug") for s in src.search(title="naruto", dub="1")
            if str(s.get("title")).lower() == "naruto"]
prova("«solo sottotitolati» porta quella, e non l'altra",
      solo_sot == [sottotitolata.get("slug")], solo_sot)
prova("«solo doppiati» il contrario", solo_dop == [doppiata.get("slug")], solo_dop)

ep_dop = src.fetch_anime_detail(doppiata.get("slug", ""), 220).get("episodes") or []
ep_sot = src.fetch_anime_detail(sottotitolata.get("slug", ""), 220).get("episodes") or []
prova("le due edizioni hanno gli stessi episodi",
      len(ep_dop) == len(ep_sot) == 220, "%d contro %d" % (len(ep_dop), len(ep_sot)))
prova("ma non lo stesso video",
      bool(ep_dop) and bool(ep_sot)
      and ep_dop[0]["watch_path"] != ep_sot[0]["watch_path"],
      "%s contro %s" % (ep_dop[0]["watch_path"] if ep_dop else "-",
                        ep_sot[0]["watch_path"] if ep_sot else "-"))


def nome_dal_cdn(watch_path: str) -> str:
    """Come il portale stesso chiama quel file: lo dice nell'indirizzo firmato."""
    indirizzo = src.resolve_download_url(watch_path, "480p")
    query = urllib.parse.urlparse(indirizzo).query
    return urllib.parse.parse_qs(query).get("filename", [""])[0]


if ep_dop and ep_sot:
    nome_dop = nome_dal_cdn(ep_dop[0]["watch_path"])
    nome_sot = nome_dal_cdn(ep_sot[0]["watch_path"])
    prova("ed e' il portale stesso a confermare quale traccia e' quale",
          "SUB" in nome_sot.upper() and "SUB" not in nome_dop.upper(),
          "%s contro %s" % (nome_dop, nome_sot))

vecchio = src.fetch_anime_detail(str(doppiata.get("slug", "")).partition("@")[0], 220)
vecchi = vecchio.get("episodes") or []
prova("uno slug salvato prima delle edizioni indica ancora l'italiano",
      bool(vecchi) and bool(ep_dop) and vecchi[0]["watch_path"] == ep_dop[0]["watch_path"],
      "%s contro %s" % (vecchi[0]["watch_path"] if vecchi else "-",
                        ep_dop[0]["watch_path"] if ep_dop else "-"))
prova("e le due edizioni non finiscono nella stessa cartella",
      nome_con_edizione("Naruto", doppiata.get("slug"))
      != nome_con_edizione("Naruto", sottotitolata.get("slug")),
      nome_con_edizione("Naruto", sottotitolata.get("slug")))

print()
print("la pagina 2 e' davvero un'altra pagina:")
p2 = src.search(page=2)
comuni = {s["slug"] for s in schede} & {s["slug"] for s in p2}
prova("niente doppioni fra la prima e la seconda", not comuni, "comuni = %d" % len(comuni))

print()
print("gli episodi di una serie lunga (Naruto, 220):")
det = src.fetch_anime_detail("1469-naruto", 220)
ep = det["episodes"]
prova("li prende tutti, non solo la prima pagina", len(ep) >= 200,
      "episodi = %d" % len(ep))
prova("e arriva fino in fondo", any(e["number"] == "220" for e in ep),
      "ultimo = %r" % (ep[-1]["number"] if ep else None))
prova("ognuno porta episodio e video", all(":" in e["watch_path"] for e in ep[:5]),
      [e["watch_path"] for e in ep[:3]])

print()
print("dal primo episodio al file:")
wp = ep[0]["watch_path"]
prova("l'identificativo si rilegge intero",
      parse_watch_path(wp) == tuple(wp.split(":")), parse_watch_path(wp))
qual = src.available_qualities(wp)
prova("le risoluzioni sono dichiarate dal portale", len(qual) >= 2, qual)
url = src.resolve_download_url(wp, "720p")
prova("l'indirizzo arriva", url.startswith("http"), url[:70])
prova("ed e' firmato dal CDN, non il nostro dominio", "animeunity.cv" not in url, url[:90])
prova("la risoluzione si legge nell'indirizzo, cosi' il nome del file la conserva",
      quality_in_url(url) == "720p",
      build_filename("Naruto", Episode("1", wp), url, "720p"))
basso = src.resolve_download_url(wp, "480p")
prova("chiedendone un'altra cambia davvero", basso != url and "480" in basso, basso[:90])
assurda = src.resolve_download_url(wp, "2160p")
prova("e una che non esiste ripiega sulla migliore, senza errori",
      assurda.startswith("http"), assurda[:70])

with httpx.Client(timeout=30.0, follow_redirects=True, verify=False) as h:
    r = h.get(url, headers={"Range": "bytes=0-1"})
prova("il CDN accetta Range: i download si riprendono", r.status_code == 206,
      "stato = %s, content-range = %r" % (r.status_code, r.headers.get("content-range")))

print()
print("la trappola che non da' errore:")
_, video = parse_watch_path(wp)
try:
    src.available_qualities(make_watch_path(video, video))
    prova("scambiare video per episodio viene fermato", False, "non ha alzato niente")
except RuntimeError as exc:
    prova("scambiare video per episodio viene fermato", "non compare" in str(exc), exc)

print()
print("quello che questo portale non sa fare resta dichiarato:")
prova("la lingua originale non e' esprimibile qui",
      src.search(page=1, filters={"language": ["1"]}) == [])

print()
print("tutto a posto" if guai == 0 else "%d prove fallite" % guai)
sys.exit(1 if guai else 0)
