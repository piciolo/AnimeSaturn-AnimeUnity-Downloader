"""Main application window: search/browse, episode picker and download queue."""

from __future__ import annotations

import re
import time
from pathlib import Path

from PySide6.QtCore import Qt, QStringListModel, QThreadPool, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPixmap, QShortcut
from datetime import date

from PySide6.QtWidgets import (
    QComboBox,
    QCompleter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .flowlayout import FlowLayout
from .account import AccountDialog
from .cloud import CloudClient, CloudConfig, SyncWorker
from .favorites import FavoritesStore
from .sources import SourceRegistry
from .history import WatchHistory, format_progress, sibling_watch_path
from .portal_filter import LEGACY_PORTAL, entry_portal
from .models import Anime, Episode, nome_con_edizione
from .portal_picker import app_title, choose_portal, portal_label
from .net import (
    DUB_OPTIONS,
    GENRE_OPTIONS,
    LANGUAGE_OPTIONS,
    SEASON_OPTIONS,
    SORT_OPTIONS,
    STATE_OPTIONS,
    TYPE_OPTIONS,
    AnimeSaturnClient,
    episode_label,
    episode_status,
    sanitize_name,
)
from .settings import MAX_CONCURRENCY, AppSettings
from .theme import APP_QSS, GOOD, WARN
from .player import PlayerWindow
from .widgets import (
    AnimeCard,
    DownloadRow,
    EpisodeList,
    MultiSelectDropdown,
    human_size,
)
from .workers import (
    AnimeUnityDomainWorker,
    DownloadTask,
    EpisodesWorker,
    QualitiesWorker,
    GenresWorker,
    PosterWorker,
    SearchWorker,
    SuggestWorker,
)

PAGE_SIZE = 30

# Top navigation chips. The first three are quick views; "Filtri" toggles the advanced
# filter panel. Values map to a sort/browse endpoint used by the client.
BROWSE_CHIPS = (
    ("📚 Archivio", "standard"),
    ("🔥 In corso", "ongoing"),
    ("🆕 Ultimi aggiunti", "newest"),
)

# Advanced filter dropdowns: (state key, label, options mapping). The state key matches
# the client's ``filters`` dict keys (mapped to the site's query params in net.py).
FILTER_FIELDS = (
    ("category", "Genere", GENRE_OPTIONS),
    ("type", "Tipo", TYPE_OPTIONS),
    ("state", "Stato", STATE_OPTIONS),
    ("season", "Stagione", SEASON_OPTIONS),
    ("language", "Lingua", LANGUAGE_OPTIONS),
)

#: Come nominare un filtro dentro «… non sa filtrare per X». Stesse parole dell'app
#: Android, cosi' le due meta' danno la stessa spiegazione della stessa cosa.
_FILTER_REASONS = {
    "category": "genere",
    "type": "tipo",
    "state": "stato",
    "season": "stagione",
    "language": "lingua originale",
    "year": "anno",
}


def _prune_filters(filters: dict, esprimibili: dict) -> dict:
    """I filtri senza i valori che il portale attivo non sa esprimere.

    Gemello di ``MultiSelectDropdown.restrict`` per lo stato della ricerca: il pannello
    e' la verita' per la ricerca *successiva*, ma ``_query`` conserva quella in corso e
    il cambio di portale rilancia da li'. Spegnere la tendina e lasciare il vincolo
    avrebbe prodotto lo stesso elenco vuoto di prima, col colpevole ora invisibile.

    Si potano i valori, non le chiavi: togliere l'intero genere perche' uno dei due
    scelti non si traduce allargherebbe la ricerca di nascosto.
    """
    tenuti: dict[str, list[str]] = {}
    for chiave, valori in (filters or {}).items():
        if chiave not in esprimibili:
            tenuti[chiave] = list(valori)
            continue
        consentiti = esprimibili[chiave]
        if consentiti is None:
            continue
        restanti = [v for v in valori if v in consentiti]
        if restanti:
            tenuti[chiave] = restanti
    return tenuti


def _clear_layout(layout) -> None:
    """Remove and delete every widget in a layout."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.deleteLater()


def _clear_widgets_keep_stretch(layout) -> None:
    """Delete every widget in a layout but leave its trailing stretch spacer intact."""
    for i in reversed(range(layout.count())):
        widget = layout.itemAt(i).widget()
        if widget is not None:
            layout.takeAt(i)
            widget.deleteLater()


#: Gli elenchi vuoti. Due testi, non uno: «non hai mai salvato niente» e
#: «niente su questo portale» sono affermazioni diverse, e dire la prima
#: quando vale la seconda si legge come dati perduti.
_VUOTO_PREFERITI = (
    "Nessun preferito. Apri un anime e tocca ☆ Preferiti per salvarlo qui."
)
_VUOTO_CONTINUA = (
    "Non stai guardando nulla. Apri un episodio in anteprima o riproduci un "
    "download: comparirà qui, pronto da riprendere."
)


class MainWindow(QMainWindow):
    """Top-level window."""

    def __init__(self, portal: str | None = None) -> None:
        super().__init__()
        self.settings = AppSettings()
        #: Il portale in uso, o ``None`` per mostrarli tutti (vedi gui/portal_picker.py).
        #:
        #: Filtra la vista, non l'archivio: preferiti e cronologia restano uno, e le voci
        #: dell'altro portale tornano in elenco appena si torna là.
        self.portal = portal
        self.client = AnimeSaturnClient(self.settings.base_url)

        self.io_pool = QThreadPool.globalInstance()
        self.io_pool.setMaxThreadCount(max(8, self.io_pool.maxThreadCount()))
        self.download_pool = QThreadPool()
        self.download_pool.setMaxThreadCount(self.settings.concurrency)

        # Query + task state
        self._search_token = 0
        self._append_next = False
        # La griglia mostra i risultati di un portale che non e' piu' quello scelto,
        # perche' il portale e' cambiato mentre si guardava altro. Si rifa' quando si
        # torna a guardarla, non prima: vedi ``_refresh_catalog_if_stale``.
        self._catalog_stale = False
        #: Cosa sta scendendo adesso: (cartella, titolo, episodio, qualita').
        #:
        #: Due compiti per lo stesso file non si fanno compagnia: scrivono lo stesso
        #: ``.part``, e il secondo scambia per un residuo interrotto cio' che il primo
        #: sta ancora scrivendo, riprendendo da un offset che nel frattempo si muove.
        #: Il controllo «gia' presente» dentro il compito non basta: guarda il ``.mp4``
        #: finito, e quando due partono insieme nessuno dei due lo vede.
        #:
        #: La qualita' fa parte della chiave di proposito: lo stesso episodio in 480p e
        #: in 1080p sono due file diversi, e chiederli entrambi e' legittimo.
        self._in_flight: dict[int, tuple] = {}
        # Le risoluzioni sondate, per (portale, anime). Si ricordano perche' il
        # sondaggio costa richieste vere e la risposta non cambia mentre l'app e'
        # aperta; e si ricordano per anime, non globalmente, perche' e' proprio da
        # anime a anime che cambia.
        self._quality_seen: dict[tuple[str, str], list[str]] = {}
        self._episodes_summary = ""
        self._query: dict = {
            "title": "", "sort": "standard", "dub": "", "filters": {}, "page": 1,
        }
        self._result_count = 0
        self._detail_anime: Anime | None = None
        self._tasks: dict[int, DownloadTask] = {}
        self._rows: dict[int, DownloadRow] = {}
        self._task_counter = 0
        self._players: set = set()
        self._suggest_token = 0
        self._suggest_map: dict[str, dict] = {}
        self._detail_total = 0
        self._poster_workers: set = set()
        # I portali da cui cercare. Il dominio di AnimeUnity arriva dalle
        # impostazioni, dove lo lascia l'elenco pubblicato o l'utente: averlo
        # fisso nel codice e' cio' che lo aveva reso irraggiungibile.
        self.sources = SourceRegistry(
            self.client,
            animeunity_base_url=self.settings.animeunity_base_url,
            only_portal=self.portal,
        )
        # Un identificativo che questa versione non conosce vale «tutti»: il registro
        # lo trattava gia' cosi', gli elenchi no, e si svuotavano. Normalizzato qui, le
        # due meta' concordano e l'intestazione dice il vero.
        self.portal = self.sources.known_portal(self.portal)
        self.sources.only_portal = self.portal
        self.history = WatchHistory()
        self.favorites = FavoritesStore()
        self.cloud = CloudClient(CloudConfig())
        self._account_dialog = None
        # Una ricerca e' caduta perche' nessun portale attivo ha risposto, e si sta
        # cercando un dominio nuovo: se lo si trova, quella ricerca va rifatta.
        self._retry_after_heal = False

        self._refresh_app_title()
        self.resize(1180, 820)
        self.setMinimumSize(940, 640)

        self._build_ui()
        # Land on the currently-airing anime instead of a blank grid.
        self._browse("ongoing")
        self._heal_animeunity_domain()

    def _heal_animeunity_domain(self) -> None:
        """Check in the background that AnimeUnity's domain is still the right one.

        The portal moves and there is no field in this app to correct it by
        hand, so without this it stays broken until a new build ships — which
        is exactly what happened: the address in the code stopped resolving and
        the portal was simply gone.
        """
        worker = AnimeUnityDomainWorker(self.settings.animeunity_base_url)
        worker.signals.resolved.connect(self._on_animeunity_domain)
        self.io_pool.start(worker)

    def _on_animeunity_domain(self, base_url: str) -> None:
        self.settings.animeunity_base_url = base_url
        # Rebuilt in place, so the next search already uses the new address
        # without restarting.
        self.sources.set_animeunity_base_url(base_url)
        # Se una ricerca era caduta per irraggiungibilita', ora c'e' un indirizzo
        # nuovo da provare: si rifa' quella, una volta sola. Il contrario -- lasciare
        # all'utente il compito di ripremere Cerca -- significherebbe che la cura ha
        # funzionato e nessuno se ne accorge.
        if self._retry_after_heal:
            self._retry_after_heal = False
            if getattr(self, "_query", None):
                self._spawn_search()

    # ------------------------------------------------------------------ #
    # UI construction
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(22, 18, 22, 16)
        layout.setSpacing(14)

        layout.addLayout(self._build_header())

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_catalog_tab(), "Catalogo")
        self._genres_tab_index = self.tabs.addTab(self._build_genres_tab(), "Generi")
        self._favorites_tab_index = self.tabs.addTab(
            self._build_favorites_tab(), "★  Preferiti"
        )
        self._continue_tab_index = self.tabs.addTab(
            self._build_continue_tab(), "▶  Continua"
        )
        self._library_tab_index = self.tabs.addTab(
            self._build_library_tab(), "📁  Libreria"
        )
        self._downloads_tab_index = self.tabs.addTab(
            self._build_downloads_tab(), "Download"
        )
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs, 1)

        # Press Esc to go back from an anime detail to the results.
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self._go_back)

        # Pull anything watched elsewhere shortly after launch, once the window is up.
        QTimer.singleShot(2500, self._auto_sync)

    def _refresh_app_title(self) -> None:
        """Mette il portale in uso nel titolo della finestra e nell'intestazione.

        Cio' che NON cambia e' ``QApplication.applicationName()``. Preferiti e
        cronologia vivono in ``QStandardPaths.AppDataLocation``, che su Windows
        contiene quel nome: farlo dipendere dal portale spezzerebbe l'archivio in uno
        per portale, e all'utente sembrerebbero dati persi. Qui si cambia solo quello
        che si legge, mai dove si scrive.

        Regge anche prima che l'interfaccia esista: il titolo della finestra si mette
        appena la finestra c'e', l'etichetta solo quando e' stata costruita.
        """
        from . import __version__

        titolo = app_title(self.portal)
        self.setWindowTitle(f"{titolo} v{__version__}")
        label = getattr(self, "title_label", None)
        if label is not None:
            label.setText(titolo)

    def _refresh_portal_button(self) -> None:
        self.portal_button.setText(f"🌐  {portal_label(self.portal)}")
        self.portal_button.setToolTip(
            "Catalogo, ricerca, preferiti e «continua» mostrano questo portale. "
            "Le voci dell'altro restano dove sono: cambiando portale tornano."
        )
        self._refresh_app_title()

    def _change_portal(self) -> None:
        """Riapre la domanda e applica la scelta senza riavviare.

        Il registro viene ripuntato, non ricostruito: ``only_portal`` lo rilegge a ogni
        ricerca, quindi la prossima parte già dal portale scelto, e i client restano
        quelli di prima — con i loro cookie e con il dominio di AnimeUnity già corretto
        a caldo, che ricostruirli butterebbe via.

        Il catalogo si ricarica solo se è quello che l'utente sta guardando: strappargli
        da sotto la scheda di un anime per rifare una griglia che non ha chiesto sarebbe
        un dispetto, e la ricerca successiva parte comunque dal portale nuovo.
        """
        chosen = self.sources.known_portal(
            choose_portal(self.settings, current=self.portal, parent=self)
        )
        if chosen == self.portal:
            return
        self.portal = chosen
        self.sources.only_portal = chosen
        self._refresh_portal_button()
        # Prima di rilanciare: i filtri che il portale nuovo non sa esprimere vanno
        # spenti nel pannello *e* togliti dalla ricerca, o morderebbero da invisibili.
        self._apply_portal_to_filters()
        self._apply_portal_to_quality()
        self._refresh_watch_views()
        if self.tabs.currentIndex() == self._favorites_tab_index:
            self._refresh_favorites()
        query = getattr(self, "_query", None)
        if (
            query
            and self.tabs.currentIndex() == 0
            and self.catalog_stack.currentIndex() == 0
        ):
            self._start_query(
                title=query["title"],
                sort=query["sort"],
                dub=query["dub"],
                filters=query["filters"],
            )
        else:
            # Non si rifa' ora, ma la griglia e' del portale di prima: si segna, e si
            # rifara' quando si torna a guardarla.
            self._catalog_stale = True

    def _outside_note(self, label: QLabel, count: int) -> None:
        """Dice quante voci sono sull'altro portale, o tace quando sono zero.

        Un elenco che si accorcia senza spiegazioni si legge come una perdita di dati,
        ed è la paura giusta da togliere subito: quelle voci ci sono ancora.
        """
        if count <= 0:
            label.setVisible(False)
            return
        if count == 1:
            testo = (
                "Un'altra voce è su un altro portale: cambia portale in alto "
                "per vederla."
            )
        else:
            testo = (
                f"{count} voci sono su un altro portale: cambia portale in alto "
                "per vederle."
            )
        label.setText(f"↔  {testo}")
        label.setVisible(True)

    def _go_back(self) -> None:
        """Return from the anime detail view to the results grid."""
        if self.tabs.currentIndex() == 0 and self.catalog_stack.currentIndex() == 1:
            self.catalog_stack.setCurrentIndex(0)
            # La scheda di un anime resta quella del portale da cui venne, e va bene:
            # un episodio vive dove e' stato trovato. La griglia sotto, no.
            self._refresh_catalog_if_stale()

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt override)
        # Support the mouse "back" button (side button) as a back action.
        if event.button() == Qt.BackButton:
            self._go_back()
            event.accept()
            return
        super().mousePressEvent(event)

    def _build_header(self) -> QVBoxLayout:
        box = QVBoxLayout()
        box.setSpacing(12)

        top = QHBoxLayout()
        self.title_label = QLabel(app_title(self.portal))
        self.title_label.setObjectName("Title")
        top.addWidget(self.title_label)
        from . import __version__

        version = QLabel(f"v{__version__}")
        version.setObjectName("Muted")
        top.addWidget(version)
        top.addStretch(1)

        # Nell'intestazione e non in una scheda: la scelta vale per tutte, e cercarla
        # dentro i download sarebbe cercarla dove non riguarda niente.
        self.portal_button = QPushButton()
        self.portal_button.setObjectName("Ghost")
        self.portal_button.clicked.connect(self._change_portal)
        top.addWidget(self.portal_button)
        self._refresh_portal_button()

        self.account_button = QPushButton("👤  Account")
        self.account_button.setObjectName("Ghost")
        self.account_button.setToolTip(
            "Accedi per ritrovare cronologia e preferiti su PC e telefono"
        )
        self.account_button.clicked.connect(self._open_account)
        top.addWidget(self.account_button)

        self.folder_button = QPushButton("📁  Cartella download")
        self.folder_button.setObjectName("Ghost")
        self.folder_button.clicked.connect(self._choose_folder)
        self.folder_button.setToolTip(self.settings.download_dir)
        top.addWidget(self.folder_button)
        box.addLayout(top)

        # Search row
        search_row = QHBoxLayout()
        search_row.setSpacing(10)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Cerca un anime…  (es. Naruto, One Piece)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self._run_query)
        # Search-as-you-type suggestions (debounced live search via /api/search).
        self.search_input.textEdited.connect(self._on_search_text_edited)
        self._suggest_timer = QTimer(self)
        self._suggest_timer.setSingleShot(True)
        self._suggest_timer.setInterval(180)
        self._suggest_timer.timeout.connect(self._fetch_suggestions)
        self._suggest_model = QStringListModel(self)
        self.completer = QCompleter(self._suggest_model, self)
        self.completer.setCompletionMode(QCompleter.UnfilteredPopupCompletion)
        self.completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.completer.setMaxVisibleItems(10)
        self.completer.activated[str].connect(self._on_suggestion_chosen)
        self.search_input.setCompleter(self.completer)
        self.completer.popup().setObjectName("SuggestPopup")
        search_row.addWidget(self.search_input, 1)

        self.order_combo = self._make_combo(SORT_OPTIONS)
        search_row.addWidget(self.order_combo)
        self.dub_combo = self._make_combo(DUB_OPTIONS)
        search_row.addWidget(self.dub_combo)

        search_button = QPushButton("Cerca")
        search_button.setObjectName("Primary")
        search_button.clicked.connect(self._run_query)
        search_row.addWidget(search_button)
        box.addLayout(search_row)

        # Navigation chips + advanced-filter toggle
        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addWidget(QLabel("Sfoglia:"))
        for label, value in BROWSE_CHIPS:
            chip = QPushButton(label)
            chip.setObjectName("Ghost")
            chip.clicked.connect(lambda _=False, v=value: self._browse(v))
            chips.addWidget(chip)
        chips.addStretch(1)
        self.filter_toggle = QPushButton("🎛  Filtri  ▾")
        self.filter_toggle.setObjectName("Ghost")
        self.filter_toggle.setCheckable(True)
        self.filter_toggle.clicked.connect(self._toggle_filters)
        chips.addWidget(self.filter_toggle)
        box.addLayout(chips)

        box.addWidget(self._build_filter_panel())
        return box

    def _on_quality_changed(self) -> None:
        """La tendina **è** la preferenza: cambiarla la salva.

        Un solo valore, non due. Una preferenza nelle impostazioni più una scelta
        temporanea qui sarebbero due stati della stessa cosa, e due stati della stessa
        cosa prima o poi si contraddicono — il modo in cui l'utente se ne accorge è
        scaricare in una qualità diversa da quella che vede scritta accanto al pulsante.
        """
        self.settings.preferred_quality = self.quality_combo.currentData() or ""

    def _apply_portal_to_quality(self) -> None:
        """Spegne la scelta della qualità dove il portale non ne offre.

        Su AnimeSaturn un episodio è un file solo: la tendina resta visibile ma spenta e
        dice perché. Nasconderla la farebbe sembrare un pezzo di app perduto invece di
        una possibilità che quel portale non ha — la stessa ragione per cui i filtri non
        esprimibili si spengono invece di sparire.

        La preferenza **non** si cancella: spegnere un comando riguarda cosa si può
        scegliere adesso, non cosa resta scelto per quando si torna sull'altro portale.

        Il portale che conta è quello **dell'anime aperto**, non quelli su cui si sta
        cercando. Con «Tutti i portali» — che è lo stato di partenza, perché nessun
        portale salvato vuol dire tutti — i secondi includono AnimeUnity: un anime di
        AnimeSaturn mostrava così una tendina accesa, e prometteva di elencare «le
        qualità che questo anime ha davvero». Su quel portale un episodio è un file
        solo: la risoluzione scelta veniva lasciata cadere al download, in silenzio.
        """
        combo = getattr(self, "quality_combo", None)
        if combo is None or getattr(self, "sources", None) is None:
            return
        anime = getattr(self, "_detail_anime", None)
        suo = self.sources.get(anime.source_id) if anime is not None else None
        if suo is not None:
            offerte = suo.quality_options()
            nomi = portal_label(suo.id)
        else:
            # Nessuna scheda aperta: la tendina non è nemmeno in vista, e l'unica cosa
            # sensata da dire riguarda i portali su cui si sta cercando.
            offerte = self.sources.quality_options()
            nomi = " / ".join(portal_label(s.id) for s in self.sources.browsing)
        combo.setEnabled(bool(offerte))
        # L'etichetta NO: spenta, Qt non le manda i movimenti del mouse, quindi il suo
        # suggerimento non si raggiunge — e si raggiungerebbe proprio quando serve, cioè
        # quando la tendina è spenta e uno si chiede perché non può scegliere. È già
        # grigia di suo («Muted»), quindi non promette nulla di cliccabile; a mostrarsi
        # spenta basta la tendina.
        if offerte:
            # Al futuro e non al presente: qui il sondaggio non ha ancora risposto, e
            # dire che il menu «elenca solo» quelle vere sarebbe una promessa già
            # scaduta — in questo stato il menu le offre tutte.
            testo = (
                "Vale per i download e per la riproduzione, e viene ricordata.\n\n"
                "Appena il sondaggio risponde, il menu si restringe alle qualità che "
                "questo anime ha davvero."
            )
        else:
            testo = (
                f"{nomi} serve un file solo per episodio: non c'è una qualità fra "
                "cui scegliere. La tua scelta resta per gli altri portali."
            )
        # Sull'etichetta pure, cosi' la spiegazione c'e' da qualunque parte si passi.
        # Non e' da qui che l'utente la ricava, pero': vedi la riga di riepilogo.
        combo.setToolTip(testo)
        self.quality_label.setToolTip(testo)

    def _reset_quality_availability(self) -> None:
        """Riporta il menu a offrire tutto, in attesa di sapere qualcosa di meglio.

        Il «non lo so» di partenza va mostrato come «tutto disponibile» e non come
        «niente»: un menu che si apre vuoto e poi si popola sembra rotto, e nel
        frattempo impedirebbe di scegliere una risoluzione che probabilmente c'e'.
        """
        combo = getattr(self, "quality_combo", None)
        if combo is None:
            return
        modello = combo.model()
        for i in range(combo.count()):
            voce = modello.item(i)
            if voce is not None:
                voce.setEnabled(True)
            self._mostra_riga_qualita(i, True)
            if i < len(getattr(self, "_quality_labels", [])):
                combo.setItemText(i, self._quality_labels[i])
        # Il riepilogo dell'anime precedente non vale per questo, e la riga NON si
        # riscrive qui: chi apre una scheda ci ha appena messo «Caricamento episodi…»,
        # e sostituirlo col riassunto di prima mostrerebbe i conti di un altro anime.
        self._episodes_summary = ""
        self._apply_portal_to_quality()

    def _mostra_riga_qualita(self, riga: int, visibile: bool) -> None:
        """Mostra o nasconde una riga nella **lista** della tendina.

        Nascondere la riga e non rimuovere la voce: una tendina mostra sempre il testo
        della voce scelta, e togliere la voce costringerebbe a mostrarne un'altra —
        cioe' a far dire al comando una risoluzione diversa da quella che download e
        riproduzione chiederanno. E ``removeItem`` farebbe scattare il segnale che
        **salva** la preferenza, riscrivendo da solo una scelta che nessuno ha fatto.

        La vista di una tendina e' una lista, ma e' Qt a deciderlo: se un giorno non lo
        fosse piu', meglio una lista che non si accorcia che un errore in faccia a chi
        voleva solo scegliere una risoluzione.
        """
        vista = self.quality_combo.view()
        if hasattr(vista, "setRowHidden"):
            vista.setRowHidden(riga, not visibile)

    def _probe_quality_availability(self, episodes: list) -> None:
        """Chiede quali risoluzioni ha questo anime, guardandone un episodio.

        Un episodio e non tutti: sondarli tutti costerebbe richieste quante le puntate,
        per scoprire quasi sempre la stessa cosa. L'approssimazione e' dichiarata, e il
        caso in cui sbaglia -- una puntata diversa dalle altre -- resta coperto dal
        ripiego al momento del download, che non e' stato tolto.
        """
        anime = self._detail_anime
        combo = getattr(self, "quality_combo", None)
        if anime is None or combo is None or not episodes:
            return
        sorgente = self.sources.get(anime.source_id)
        if sorgente is None or not sorgente.quality_options():
            return  # qui un episodio e' un file solo: non c'e' nulla da sondare

        chiave = (anime.source_id, str(anime.key))
        ricordate = self._quality_seen.get(chiave)
        if ricordate is not None:
            self._apply_quality_availability(ricordate)
            return

        watch_path = getattr(episodes[0], "watch_path", "") or ""
        if not watch_path:
            return
        # La chiave viaggia col sondaggio e non viene ricostruita al ritorno: al
        # ritorno il portale si leggerebbe dalla scheda aperta in quel momento, che puo'
        # essere un'altra, e la risposta finirebbe ricordata sotto il portale sbagliato.
        worker = QualitiesWorker(self.sources, chiave, watch_path, anime.source_id)
        worker.signals.done.connect(self._on_qualities_probed)
        self.io_pool.start(worker)

    def _on_qualities_probed(self, chiave: object, disponibili: list) -> None:
        chiave = tuple(chiave)
        if disponibili:
            self._quality_seen[chiave] = list(disponibili)
        # Una risposta che arriva quando si guarda già un altro anime si ricorda ma non
        # si applica: altrimenti il menu parlerebbe della scheda precedente.
        anime = self._detail_anime
        if anime is None or chiave != (anime.source_id, str(anime.key)):
            return
        self._apply_quality_availability(disponibili)

    def _apply_quality_availability(self, disponibili: list) -> None:
        """Spegne le risoluzioni che questo anime non ha, e scrive accanto perche'.

        Spente e non rimosse: e' il modo già scelto in quest'app per i filtri che un
        portale non sa esprimere, e dice all'utente «qui non c'e'» invece di lasciargli
        credere che l'app sappia fare meno di quanto sa.

        La voce scelta e la preferenza salvata non si toccano, nemmeno quando e' proprio
        quella a mancare. Scaricare e riprodurre leggono la preferenza, non la tendina:
        cambiarla qui vorrebbe dire o perdere una scelta che vale per gli altri anime, o
        far dire alla tendina una cosa e al download un'altra. Quando manca, la tendina
        chiusa lo legge da sola -- «1080p — non c'è» -- che e' l'avviso nel posto giusto,
        accanto al pulsante, prima di premerlo.
        """
        combo = getattr(self, "quality_combo", None)
        if combo is None or not disponibili:
            return  # «non lo so»: si lascia offerto tutto
        modello = combo.model()
        for i in range(combo.count()):
            valore = combo.itemData(i)
            voce = modello.item(i)
            if voce is None or not valore:
                continue  # «Migliore disponibile» c'e' sempre: non ha nulla da negare
            c_e = valore in disponibili
            # Via dalla lista, non solo spenta: una voce spenta ma visibile fa chiedere
            # «perche' non posso?», e la risposta -- questo anime non ce l'ha -- e' una
            # cosa che si puo' semplicemente non proporre.
            self._mostra_riga_qualita(i, c_e)
            # Spenta anche nel modello: la vista nasconde la riga, ma le frecce della
            # tastiera scorrono il modello e su una riga invisibile si atterrerebbe
            # comunque. Spenta, la tastiera la salta.
            voce.setEnabled(c_e)
            pulito = self._quality_labels[i]
            # Il testo conta solo per la voce scelta, che la tendina chiusa mostra
            # anche quando la sua riga e' nascosta: li' tacere ingannerebbe.
            combo.setItemText(i, pulito if c_e else f"{pulito} — non c'è")

        self._spiega_qualita(disponibili)

    def _spiega_qualita(self, disponibili: list) -> None:
        """Dice perché la lista è corta, sul comando e sull'etichetta accanto.

        Una lista che si accorcia da sola, senza una ragione leggibile, sembra un'app che
        ha perso qualcosa — e la risoluzione mancante e' proprio quella che l'utente
        aveva scelto, quindi e' la domanda che si fara' per prima.

        Sull'etichetta e non solo sulla tendina, così c'è da qualunque parte si passi.
        Ma non è da qui che l'utente la ricava: i suggerimenti di quest'app non compaiono
        sulla macchina dove è stata provata, e il fatto che conta — quali qualità ci sono
        — finisce perciò sulla riga che riassume l'anime, in chiaro.
        """
        combo = self.quality_combo
        elenco = ", ".join(disponibili)
        testo = (
            f"Il menu elenca solo le qualità che questo anime ha davvero: {elenco}. "
            "Sono sondate su un episodio, quindi quelle che non ci sono non vengono "
            "offerte."
        )
        corrente = combo.currentData()
        if corrente and corrente not in disponibili:
            # Cosa arrivera' al suo posto non lo si promette: il ripiego tiene
            # l'indirizzo che il portale consegna, e qual è lo dice il download a cose
            # fatte. Qui si dice solo cio' che si e' misurato.
            testo += (
                f"\n\nIl {corrente} che hai scelto qui non c'è: scaricando arriva una "
                "fra quelle elencate, e il download dirà quale. La tua scelta resta "
                "salvata per gli altri anime."
            )
        else:
            testo += "\n\nVale per i download e per la riproduzione, e viene ricordata."
        combo.setToolTip(testo)
        self.quality_label.setToolTip(testo)

        # In chiaro va la spiegazione, non il solo elenco: «disponibili» dice da sé che
        # quelle sono le qualità che esistono, non quelle che l'app saprebbe offrire —
        # ed è esattamente la frase che il suggerimento avrebbe dovuto portare.
        self._scrivi_qualita_in_chiaro(
            f"il {corrente} non c'è per questo anime — ci sono {elenco}"
            if corrente and corrente not in disponibili
            else f"qualità disponibili: {elenco}"
        )

    def _scrivi_qualita_in_chiaro(self, coda: str = "") -> None:
        """Scrive sulla riga dell'anime cosa c'è da sapere sulle qualità.

        In chiaro, e non soltanto in un suggerimento. Un suggerimento lo si trova solo
        se si sospetta che ci sia, e su un comando spento non si raggiunge affatto:
        questa riga invece la si legge comunque, ed è lì che uno guarda per sapere cosa
        ha questo anime.

        Senza ``coda`` la ricava da sé, e l'unica cosa da dire è il caso in cui non c'è
        scelta: su un portale che serve un file solo per episodio, il silenzio
        lascerebbe credere a un comando guasto.

        Non tocca niente finché la riga non esiste: chi apre una scheda ci ha appena
        scritto «Caricamento episodi…», e sostituirlo mostrerebbe i conti dell'anime
        precedente.
        """
        if not self._episodes_summary:
            return
        if not coda:
            anime = self._detail_anime
            suo = self.sources.get(anime.source_id) if anime is not None else None
            if suo is not None and not suo.quality_options():
                coda = "una qualità sola per episodio"
        self.episodes_status.setText(
            f"{self._episodes_summary}  ·  {coda}" if coda else self._episodes_summary
        )

    def _make_combo(self, options: dict) -> QComboBox:
        """Return a combo whose items carry their filter value as item data."""
        combo = QComboBox()
        for label, value in options.items():
            combo.addItem(label, value)
        return combo

    def _build_filter_panel(self) -> QWidget:
        """Collapsible advanced filter (Genere/Tipo/Stato/Stagione/Lingua/Anno).

        Each dimension is a multi-select checkbox dropdown, exactly like the site.
        """
        self.filter_panel = QFrame()
        self.filter_panel.setObjectName("Row")
        self.filter_panel.setVisible(False)
        outer = QVBoxLayout(self.filter_panel)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        self.filter_combos: dict[str, MultiSelectDropdown] = {}
        fields: list[tuple[str, str, dict]] = list(FILTER_FIELDS)
        years = {str(y): str(y) for y in range(date.today().year + 1, 1959, -1)}
        fields.append(("year", "Anno", years))

        # Lay the six dropdowns out three per row.
        row: QHBoxLayout | None = None
        for i, (key, label, options) in enumerate(fields):
            dropdown = MultiSelectDropdown(label, options)
            dropdown.changed.connect(self._update_filter_toggle_text)
            self.filter_combos[key] = dropdown
            if i % 3 == 0:
                row = QHBoxLayout()
                row.setSpacing(14)
                outer.addLayout(row)
            row.addWidget(dropdown, 1)
        for _ in range((-len(fields)) % 3):  # pad the last row for even widths
            row.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        reset_btn = QPushButton("Azzera filtri")
        reset_btn.setObjectName("Ghost")
        reset_btn.clicked.connect(self._reset_filters)
        buttons.addWidget(reset_btn)
        apply_btn = QPushButton("Applica filtri")
        apply_btn.setObjectName("Primary")
        apply_btn.clicked.connect(self._run_query)
        buttons.addWidget(apply_btn)
        outer.addLayout(buttons)
        # Col portale gia' applicato: un comando che non funziona non va offerto
        # nemmeno per il primo istante.
        self._apply_portal_to_filters()
        return self.filter_panel

    def _build_catalog_tab(self) -> QWidget:
        self.catalog_stack = QStackedWidget()
        self.catalog_stack.addWidget(self._build_results_page())
        self.catalog_stack.addWidget(self._build_detail_page())
        return self.catalog_stack

    def _build_results_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(10)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        layout.addWidget(self.status_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.grid = FlowLayout(container, margin=2, h_spacing=16, v_spacing=18)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.load_more_button = QPushButton("Carica altri risultati")
        self.load_more_button.setObjectName("Ghost")
        self.load_more_button.clicked.connect(self._on_load_more)
        self.load_more_button.setVisible(False)
        layout.addWidget(self.load_more_button, 0, Qt.AlignCenter)
        return page

    def _build_detail_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(14)

        back = QPushButton("←  Indietro")
        back.setObjectName("BackButton")
        back.setCursor(Qt.PointingHandCursor)
        back.setFixedHeight(38)
        back.setMinimumWidth(150)
        back.setToolTip("Torna ai risultati (Esc)")
        back.clicked.connect(self._go_back)
        back_row = QHBoxLayout()
        back_row.addWidget(back)
        back_row.addStretch(1)
        layout.addLayout(back_row)

        header = QHBoxLayout()
        header.setSpacing(18)

        self.detail_poster = QLabel()
        self.detail_poster.setFixedSize(180, 254)
        self.detail_poster.setAlignment(Qt.AlignCenter)
        self.detail_poster.setStyleSheet(
            "background:#15161f;border-radius:12px;color:#5b6079;font-size:34px;"
        )
        header.addWidget(self.detail_poster)

        info = QVBoxLayout()
        info.setSpacing(8)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        self.detail_title = QLabel("")
        self.detail_title.setObjectName("SectionTitle")
        self.detail_title.setWordWrap(True)
        title_row.addWidget(self.detail_title, 1)

        # Favourite toggle: the star sits with the title so it reads as a property of the
        # anime rather than another action button.
        self.favorite_button = QPushButton("☆  Preferiti")
        self.favorite_button.setObjectName("Ghost")
        self.favorite_button.setCursor(Qt.PointingHandCursor)
        self.favorite_button.clicked.connect(self._toggle_favorite)
        title_row.addWidget(self.favorite_button, 0, Qt.AlignTop)
        info.addLayout(title_row)

        self.detail_meta = QLabel("")
        self.detail_meta.setObjectName("Muted")
        info.addWidget(self.detail_meta)

        self.detail_plot = QLabel("")
        self.detail_plot.setWordWrap(True)
        self.detail_plot.setObjectName("Muted")
        self.detail_plot.setAlignment(Qt.AlignTop)
        info.addWidget(self.detail_plot, 1)
        header.addLayout(info, 1)
        layout.addLayout(header)

        # Selection controls
        controls = QHBoxLayout()
        controls.setSpacing(8)
        select_all = QPushButton("Seleziona tutti")
        select_all.setObjectName("Ghost")
        select_all.clicked.connect(lambda: self._set_all_episodes(checked=True))
        clear_all = QPushButton("Deseleziona")
        clear_all.setObjectName("Ghost")
        clear_all.clicked.connect(lambda: self._set_all_episodes(checked=False))
        controls.addWidget(select_all)
        controls.addWidget(clear_all)

        controls.addSpacing(16)
        controls.addWidget(QLabel("Dal"))
        self.range_from = QSpinBox()
        self.range_from.setMinimum(1)
        controls.addWidget(self.range_from)
        controls.addWidget(QLabel("al"))
        self.range_to = QSpinBox()
        self.range_to.setMinimum(1)
        controls.addWidget(self.range_to)
        apply_range = QPushButton("Seleziona intervallo")
        apply_range.setObjectName("Ghost")
        apply_range.clicked.connect(self._select_range)
        controls.addWidget(apply_range)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.episode_list = EpisodeList()
        self.episode_list.setUniformItemSizes(True)
        self.episode_list.setToolTip(
            "▶ per guardare l'episodio in streaming · la spunta serve a scaricarlo"
        )
        self.episode_list.play_requested.connect(self._open_player)
        # Il doppio clic resta: era l'unico modo di guardare un episodio e qualcuno lo
        # ha nelle mani, quindi toglierlo sarebbe una perdita per niente.
        self.episode_list.itemDoubleClicked.connect(self._preview_episode)
        layout.addWidget(self.episode_list, 1)

        bottom = QHBoxLayout()
        self.episodes_status = QLabel("")
        self.episodes_status.setObjectName("Muted")
        bottom.addWidget(self.episodes_status)
        bottom.addStretch(1)
        # Senza richiami a passarci sopra col mouse: in quest'app i suggerimenti non
        # compaiono — non questo, nessuno — e un segno che promette una spiegazione
        # inesistente manda a cercare qualcosa che non c'è. Perché non compaiano resta
        # da capire (misurato ed escluso: widget spenti, foglio di stile, tavolozza,
        # filtri sugli eventi); intanto le qualità stanno scritte sulla riga che
        # riassume l'anime, dove si leggono senza fare niente.
        self.quality_label = QLabel("Qualità:")
        self.quality_label.setObjectName("Muted")
        bottom.addWidget(self.quality_label)
        self.quality_combo = self._make_combo(self.sources.all_quality_options())
        # La scelta salvata PRIMA di collegare il segnale: dopo, il solo disegnarsi
        # della finestra la riscriverebbe, e un comando che salva mentre nasce e' un
        # comando che prima o poi salva qualcosa che nessuno ha scelto.
        for i in range(self.quality_combo.count()):
            if self.quality_combo.itemData(i) == self.settings.preferred_quality:
                self.quality_combo.setCurrentIndex(i)
                break
        # I nomi puliti, presi adesso: le voci spente ne portano uno allungato col
        # motivo, e senza l'originale da qualche parte riaccenderle lo allungherebbe
        # una seconda volta.
        self._quality_labels = [
            self.quality_combo.itemText(i) for i in range(self.quality_combo.count())
        ]
        self.quality_combo.currentIndexChanged.connect(self._on_quality_changed)
        bottom.addWidget(self.quality_combo)
        self._apply_portal_to_quality()

        self.download_button = QPushButton("⬇  Scarica selezionati")
        self.download_button.setObjectName("Primary")
        self.download_button.clicked.connect(self._download_selected)
        bottom.addWidget(self.download_button)
        layout.addLayout(bottom)
        return page

    def _build_downloads_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(12)

        bar = QHBoxLayout()
        self.folder_label = QLabel()
        self.folder_label.setObjectName("Muted")
        self._refresh_folder_label()
        bar.addWidget(self.folder_label, 1)

        bar.addWidget(QLabel("Simultanei:"))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, MAX_CONCURRENCY)
        self.concurrency_spin.setValue(self.settings.concurrency)
        self.concurrency_spin.valueChanged.connect(self._on_concurrency_changed)
        bar.addWidget(self.concurrency_spin)

        clear_done = QPushButton("Pulisci completati")
        clear_done.setObjectName("Ghost")
        clear_done.clicked.connect(self._clear_finished)
        bar.addWidget(clear_done)
        layout.addLayout(bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.queue_layout = QVBoxLayout(container)
        self.queue_layout.setContentsMargins(2, 2, 2, 2)
        self.queue_layout.setSpacing(10)
        self.queue_layout.addStretch(1)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.empty_queue_label = QLabel(
            "Nessun download. Cerca un anime, apri la scheda e scegli gli episodi."
        )
        self.empty_queue_label.setObjectName("Muted")
        self.empty_queue_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty_queue_label)
        return page

    # ------------------------------------------------------------------ #
    # Account + cloud sync
    # ------------------------------------------------------------------ #
    def _open_account(self) -> None:
        dialog = AccountDialog(self.cloud, self)
        self._account_dialog = dialog
        dialog.sync_requested.connect(self._start_sync)
        dialog.signed_out.connect(self._update_account_button)
        dialog.signed_in.connect(self._update_account_button)
        dialog.exec()
        self._account_dialog = None
        self._update_account_button()

    def _update_account_button(self) -> None:
        signed_in = self.cloud.config.signed_in
        self.account_button.setText("👤  Account" if not signed_in else "☁  Account")
        self.account_button.setToolTip(
            f"Collegato come {self.cloud.config.email}"
            if signed_in
            else "Accedi per ritrovare cronologia e preferiti su PC e telefono"
        )

    def _auto_sync(self, force: bool = False) -> None:
        """Sync in the background, by default not more often than once a minute.

        Automatic rounds are silent: they never interrupt what the user is doing, and a
        failure (offline, for instance) is simply skipped — the local files stay the
        source of truth and the next round will catch up. ``force`` bypasses the throttle
        for the moments the user is explicitly looking at synced data.
        """
        if not self.cloud.config.signed_in:
            return
        now = time.time()
        if not force and now - getattr(self, "_last_auto_sync", 0.0) < 60:
            return
        self._last_auto_sync = now
        self._start_sync()

    def _start_sync(self) -> None:
        """Merge local history and favourites with the account, off the UI thread."""
        if not self.cloud.config.signed_in:
            return
        worker = SyncWorker(
            self.cloud, dict(self.history._data), dict(self.favorites._data)
        )
        worker.signals.done.connect(self._on_sync_done)
        worker.signals.error.connect(self._on_sync_error)
        self.io_pool.start(worker)

    def _on_sync_done(self, history: dict, favorites: dict) -> None:
        # Si fonde, non si sostituisce (vedi ``WatchHistory.absorb``): il risultato e'
        # stato calcolato sulla fotografia di prima della chiamata di rete, e cio' che
        # l'utente ha fatto nel frattempo — una X, uno Svuota, l'episodio appena chiuso —
        # esiste solo qui.
        self.history.absorb(history)
        self.favorites.absorb(favorites)
        self._refresh_watch_views()
        if self.tabs.currentIndex() == self._favorites_tab_index:
            self._refresh_favorites()
        if self._account_dialog is not None:
            self._account_dialog.report("Sincronizzato.")

    def _on_sync_error(self, message: str) -> None:
        if self._account_dialog is not None:
            self._account_dialog.report(f"Sincronizzazione non riuscita.\n{message}")

    # ------------------------------------------------------------------ #
    # Favourites
    # ------------------------------------------------------------------ #
    def _update_favorite_button(self) -> None:
        """Reflect the current anime's favourite state on the detail page button."""
        anime = getattr(self, "_detail_anime", None)
        if anime is None:
            return
        starred = self.favorites.is_favorite(anime.title)
        self.favorite_button.setText("★  Nei preferiti" if starred else "☆  Preferiti")
        self.favorite_button.setToolTip(
            "Rimuovi dai preferiti" if starred else "Aggiungi ai preferiti"
        )

    def _toggle_favorite(self) -> None:
        anime = getattr(self, "_detail_anime", None)
        if anime is None:
            return
        self.favorites.toggle(
            title=anime.title,
            slug=anime.slug,
            poster=anime.poster,
            source_id=anime.source_id,
        )
        self._update_favorite_button()
        if self.tabs.currentIndex() == self._favorites_tab_index:
            self._refresh_favorites()

    def _build_favorites_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(8)

        self.favorites_status = QLabel("")
        self.favorites_status.setObjectName("Muted")
        layout.addWidget(self.favorites_status)

        self.favorites_outside = QLabel("")
        self.favorites_outside.setObjectName("Muted")
        self.favorites_outside.setWordWrap(True)
        self.favorites_outside.setVisible(False)
        layout.addWidget(self.favorites_outside)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.favorites_grid = FlowLayout(container, margin=2, h_spacing=16, v_spacing=18)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.favorites_empty = QLabel(_VUOTO_PREFERITI)
        self.favorites_empty.setObjectName("Muted")
        self.favorites_empty.setAlignment(Qt.AlignCenter)
        self.favorites_empty.setWordWrap(True)
        layout.addWidget(self.favorites_empty)
        return page

    def _refresh_favorites(self) -> None:
        _clear_layout(self.favorites_grid)
        entries = self.favorites.all(portal=self.portal)
        for entry in entries:
            # Favourites store only what a card needs; the rest is filled on open.
            anime = Anime(
                slug=entry.get("slug", ""),
                title=entry.get("title", ""),
                poster=entry.get("poster", ""),
                anime_type="",
                dubbed=False,
                episodes_count=0,
                year="",
                score="",
                # Le voci salvate prima che esistessero piu' portali non lo hanno:
                # venivano tutte da AnimeSaturn.
                source_id=entry.get("source_id") or "animesaturn",
            )
            card = AnimeCard(anime, self.client, self.io_pool)
            card.clicked.connect(self._open_detail)
            self.favorites_grid.addWidget(card)
        self.favorites_status.setText(
            f"{len(entries)} preferiti" if entries else ""
        )
        fuori = self.favorites.outside_portal(self.portal)
        # Con delle voci altrove, «Nessun preferito» e' falso: ce ne sono, su un altro
        # portale. Accanto compare anche l'avviso che dice quante, e le due scritte
        # insieme si contraddicevano -- «non ne hai» e «ne hai 3 altrove».
        self.favorites_empty.setText(
            f"Nessun preferito su {portal_label(self.portal)}."
            if fuori and self.portal is not None
            else _VUOTO_PREFERITI
        )
        self.favorites_empty.setVisible(not entries)
        self._outside_note(self.favorites_outside, fuori)

    # ------------------------------------------------------------------ #
    # Genres tab (mirrors the site's /genres page)
    # ------------------------------------------------------------------ #
    def _build_genres_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(8)

        intro = QLabel(
            "Esplora il catalogo per genere. Scegli una categoria per vedere tutti i titoli."
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.genres_status = QLabel("")
        self.genres_status.setObjectName("Muted")
        layout.addWidget(self.genres_status)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.genres_grid = FlowLayout(container, margin=2, h_spacing=14, v_spacing=14)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)
        self._genres_loaded = False
        return page

    def _refresh_genres(self) -> None:
        if self._genres_loaded:
            return  # loaded once per session; the genre list is stable
        self.genres_status.setText("Caricamento generi…")
        worker = GenresWorker(self.sources.primary)
        worker.signals.results.connect(self._on_genres_results)
        worker.signals.error.connect(self._on_genres_error)
        self.io_pool.start(worker)

    def _on_genres_results(self, genres: list) -> None:
        self._genres_loaded = True
        _clear_layout(self.genres_grid)
        for genre in genres:
            self.genres_grid.addWidget(self._genre_card(genre))
        self.genres_status.setText(f"{len(genres)} generi")

    def _on_genres_error(self, message: str) -> None:
        self._genres_loaded = False
        self.genres_status.setText(f"Impossibile caricare i generi.\n{message}")

    def _genre_card(self, genre: dict) -> QWidget:
        card = QFrame()
        card.setObjectName("Card")
        card.setCursor(Qt.PointingHandCursor)
        card.setFixedSize(232, 124)  # uniform tiles; stops the flow layout stretching one
        inner = QVBoxLayout(card)
        inner.setContentsMargins(15, 12, 15, 12)
        inner.setSpacing(6)

        top = QHBoxLayout()
        name = QLabel(genre.get("name", ""))
        name.setObjectName("CardTitle")
        top.addWidget(name)
        top.addStretch(1)
        count = QLabel(f"{genre.get('count', 0):,}".replace(",", "."))
        count.setObjectName("Badge")
        top.addWidget(count, 0, Qt.AlignTop)
        inner.addLayout(top)

        desc = QLabel(genre.get("description", ""))
        desc.setObjectName("Muted")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignTop)
        inner.addWidget(desc)
        inner.addStretch(1)

        cid = genre.get("category_id", "")
        label = genre.get("name", "")
        card.mousePressEvent = lambda _e, c=cid, n=label: self._open_genre(c, n)
        return card

    def _open_genre(self, category_id: str, name: str) -> None:
        """Browse all titles in a genre — a /filter query on that category."""
        if not category_id:
            return
        self.search_input.clear()
        for dropdown in self.filter_combos.values():
            dropdown.clear()
        self._update_filter_toggle_text()
        self.tabs.setCurrentIndex(0)  # switch to the Catalogo tab to show results
        self._start_query(
            title="",
            sort="standard",
            dub=self.dub_combo.currentData(),
            filters={"category": [category_id]},
        )
        self.status_label.setText(f"Genere: {name} · caricamento…")

    # ------------------------------------------------------------------ #
    # Continue watching + Library tabs
    # ------------------------------------------------------------------ #
    def _build_continue_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        heading = QLabel("Riprendi da dove eri rimasto")
        heading.setObjectName("SectionTitle")
        bar.addWidget(heading)
        bar.addStretch(1)
        clear = QPushButton("Svuota cronologia")
        clear.setObjectName("Ghost")
        clear.clicked.connect(self._clear_history)
        bar.addWidget(clear)
        layout.addLayout(bar)

        self.continue_outside = QLabel("")
        self.continue_outside.setObjectName("Muted")
        self.continue_outside.setWordWrap(True)
        self.continue_outside.setVisible(False)
        layout.addWidget(self.continue_outside)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.continue_layout = QVBoxLayout(container)
        self.continue_layout.setContentsMargins(2, 2, 2, 2)
        self.continue_layout.setSpacing(10)
        self.continue_layout.addStretch(1)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.continue_empty = QLabel(_VUOTO_CONTINUA)
        self.continue_empty.setObjectName("Muted")
        self.continue_empty.setAlignment(Qt.AlignCenter)
        self.continue_empty.setWordWrap(True)
        layout.addWidget(self.continue_empty)
        return page

    def _build_library_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        heading = QLabel("I tuoi anime scaricati")
        heading.setObjectName("SectionTitle")
        bar.addWidget(heading)
        bar.addStretch(1)
        refresh = QPushButton("Aggiorna")
        refresh.setObjectName("Ghost")
        refresh.clicked.connect(self._refresh_library)
        bar.addWidget(refresh)
        open_folder = QPushButton("Apri cartella")
        open_folder.setObjectName("Ghost")
        open_folder.clicked.connect(self._open_download_folder)
        bar.addWidget(open_folder)
        layout.addLayout(bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self.library_layout = QVBoxLayout(container)
        self.library_layout.setContentsMargins(2, 2, 2, 2)
        self.library_layout.setSpacing(12)
        self.library_layout.addStretch(1)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.library_empty = QLabel(
            "Nessun file scaricato. Scarica qualche episodio e comparirà qui, pronto "
            "da riprodurre nel player interno."
        )
        self.library_empty.setObjectName("Muted")
        self.library_empty.setAlignment(Qt.AlignCenter)
        self.library_empty.setWordWrap(True)
        layout.addWidget(self.library_empty)
        return page

    def _refresh_catalog_if_stale(self) -> None:
        """Rifà la griglia se il portale è cambiato mentre non la si guardava.

        Cambiare portale da un'altra scheda non rifà la ricerca subito, e per una buona
        ragione: strappare da sotto la scheda di un anime che si sta leggendo, o una
        griglia che non si sta nemmeno guardando, sarebbe un dispetto. Ma la griglia
        resta quella del portale di prima mentre l'intestazione dice il portale nuovo —
        due cose che si contraddicono, e tornando al catalogo si leggono come risultati
        del portale sbagliato.

        Peggio: **Carica altri risultati** avrebbe accodato la pagina del portale nuovo
        sotto i risultati del vecchio, mescolandone due in una griglia sola, con una
        numerazione delle pagine che non corrisponde a nessuno dei due.

        Si rifà quindi al momento di tornare a guardarla — cambiando scheda o uscendo
        dalla scheda di un anime. Nulla viene strappato, e non si vede mai la griglia di
        un portale che non è quello scelto.
        """
        if not self._catalog_stale:
            return
        query = self._query
        self._start_query(
            title=query["title"],
            sort=query["sort"],
            dub=query["dub"],
            filters=query["filters"],
        )

    def _on_tab_changed(self, index: int) -> None:
        if index == 0:  # Catalogo
            self._refresh_catalog_if_stale()
        elif index == self._genres_tab_index:
            self._refresh_genres()
        elif index == self._favorites_tab_index:
            self._refresh_favorites()
            self._auto_sync(force=True)
        elif index == self._continue_tab_index:
            self._refresh_continue()
            # Opening these tabs means wanting the current picture, so sync regardless of
            # the throttle — otherwise you stare at a stale list exactly when it matters.
            self._auto_sync(force=True)
        elif index == self._library_tab_index:
            self._refresh_library()

    def _refresh_watch_views(self) -> None:
        current = self.tabs.currentIndex()
        if current == self._continue_tab_index:
            self._refresh_continue()
        elif current == self._library_tab_index:
            self._refresh_library()

    def _clear_history(self) -> None:
        """Svuota la cronologia **del portale in elenco**, non tutta.

        Lo dice anche a cose fatte, perché «Svuota cronologia» da solo promette più di
        quel che fa: senza quella riga l'utente crede di aver cancellato tutto, e le
        voci dell'altro portale gli ricompaiono addosso appena cambia portale.
        """
        fuori = self.history.outside_portal(self.portal)
        self.history.clear(portal=self.portal)
        self._refresh_continue()
        if self.portal is not None and fuori > 0:
            voci = "voce" if fuori == 1 else "voci"
            resta = "resta" if fuori == 1 else "restano"
            self.continue_outside.setText(
                f"↔  Svuotata per {portal_label(self.portal)}. {fuori} {voci} "
                f"dell'altro portale {resta} dove {'era' if fuori == 1 else 'erano'}."
            )
            self.continue_outside.setVisible(True)

    def _open_download_folder(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        Path(self.settings.download_dir).mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.settings.download_dir))

    # --- Continue watching --- #
    def _refresh_continue(self) -> None:
        _clear_widgets_keep_stretch(self.continue_layout)
        entries = self.history.recent(40, portal=self.portal)
        for entry in entries:
            self.continue_layout.insertWidget(
                self.continue_layout.count() - 1, self._continue_row(entry)
            )
        fuori = self.history.outside_portal(self.portal)
        self.continue_empty.setText(
            f"Niente da riprendere su {portal_label(self.portal)}."
            if fuori and self.portal is not None
            else _VUOTO_CONTINUA
        )
        self.continue_empty.setVisible(not entries)
        self._outside_note(self.continue_outside, fuori)

    def _continue_row(self, entry: dict) -> QWidget:
        row = QFrame()
        row.setObjectName("Row")
        outer = QHBoxLayout(row)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        thumb = QLabel("🎬")
        thumb.setFixedSize(64, 90)
        thumb.setAlignment(Qt.AlignCenter)
        thumb.setStyleSheet("background:#15161f;border-radius:8px;color:#5b6079;")
        self._load_thumb(thumb, entry.get("poster", ""))
        outer.addWidget(thumb)

        info = QVBoxLayout()
        info.setSpacing(4)
        name = QLabel(entry.get("title", "?"))
        name.setStyleSheet("font-weight:600;")
        name.setWordWrap(True)
        info.addWidget(name)
        progress = QLabel(format_progress(entry))
        progress.setObjectName("Muted")
        info.addWidget(progress)
        outer.addLayout(info, 1)

        resume = QPushButton("▶  Riprendi")
        resume.setObjectName("Primary")
        resume.clicked.connect(lambda _=False, e=entry: self._resume_entry(e))
        outer.addWidget(resume)
        remove = QPushButton("✕")
        remove.setObjectName("Ghost")
        remove.setFixedWidth(40)
        remove.setToolTip("Rimuovi dalla cronologia")
        remove.clicked.connect(
            lambda _=False, t=entry.get("title", ""): self._remove_continue(t)
        )
        outer.addWidget(remove)
        # Clicking the row itself opens the anime's page (episode list, plot, download),
        # while "Riprendi" stays for jumping straight back into playback.
        row.setCursor(Qt.PointingHandCursor)
        row.mousePressEvent = lambda _e, en=entry: self._open_entry_detail(en)
        return row

    def _open_entry_detail(self, entry: dict) -> None:
        """Open the anime page for a continue-watching entry."""
        title = entry.get("title", "")
        if not title:
            return
        # Favourites and history only keep what a card needs; the detail page reloads
        # episodes and plot from the site when it opens.
        anime = Anime(
            slug=entry.get("slug", ""),
            title=title,
            poster=entry.get("poster", ""),
            anime_type="",
            dubbed=False,
            episodes_count=int(entry.get("total_episodes") or 0),
            year="",
            score="",
            source_id=entry.get("source_id") or "animesaturn",
        )
        self.tabs.setCurrentIndex(0)  # the detail page lives in the Catalogo tab
        self._open_detail(anime)

    def _remove_continue(self, title: str) -> None:
        self.history.remove(title)
        self._refresh_continue()

    def _resume_entry(self, entry: dict) -> None:
        number = str(entry.get("episode_number", ""))
        slug = entry.get("slug", "")
        watch = entry.get("watch_path") or ""
        # La forma `/anime/<slug>/ep-<n>` e' di AnimeSaturn, quindi si costruisce solo
        # per le voci che vengono da la' (comprese le vecchie, che non portano il
        # portale e venivano tutte da la'). Costruirla per una voce di AnimeUnity dava
        # una stringa che nessun portale sa leggere, e che il resoconto di avanzamento
        # riscriveva poi nella cronologia al posto di quella buona.
        if not watch and slug and entry_portal(entry) == LEGACY_PORTAL:
            watch = f"/anime/{slug}/ep-{number}"
        self._launch_player(
            entry.get("title", ""),
            Episode(number, watch),
            slug=slug,
            poster=entry.get("poster", ""),
            total=entry.get("total_episodes", 0) or 0,
            resume_ms=entry.get("position_ms", 0) or 0,
            # Il portale della voce. Senza, l'episodio veniva chiesto al primo
            # portale qualunque fosse la provenienza: un indirizzo di AnimeUnity
            # mandato ad AnimeSaturn fallisce sempre, e si ripartiva solo grazie
            # alla ricerca per titolo -- lenta, e muta quando i due siti scrivono
            # il nome in lingue diverse. Il play nella scheda lo passava gia'.
            source_id=entry.get("source_id") or "animesaturn",
        )

    def _load_thumb(self, label: QLabel, url: str) -> None:
        if not url:
            return
        cached = AnimeCard._pixmap_cache.get(url)
        if cached is not None:
            self._apply_thumb(label, cached)
            return
        worker = PosterWorker(self.client, url)
        # Keep a reference until it finishes: these thumbs are requested after the
        # catalogue posters, so the worker would otherwise be garbage-collected (and
        # its signal lost) while it waits its turn in the pool.
        self._poster_workers.add(worker)

        def _done(u: str, data: bytes, lbl=label, wk=worker) -> None:
            self._poster_workers.discard(wk)
            self._on_thumb_bytes(lbl, u, data)

        def _drop(_u: str = "", wk=worker) -> None:
            self._poster_workers.discard(wk)

        worker.signals.done.connect(_done)
        worker.signals.error.connect(_drop)
        self.io_pool.start(worker)

    def _on_thumb_bytes(self, label: QLabel, url: str, data: bytes) -> None:
        pixmap = QPixmap()
        if pixmap.loadFromData(data):
            AnimeCard._pixmap_cache[url] = pixmap
            self._apply_thumb(label, pixmap)

    @staticmethod
    def _apply_thumb(label: QLabel, pixmap: QPixmap) -> None:
        try:
            label.setText("")
            label.setPixmap(
                pixmap.scaled(
                    64, 90, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
                )
            )
        except RuntimeError:
            pass  # the row was removed before its poster arrived

    # --- Library (downloaded files) --- #
    def _refresh_library(self) -> None:
        _clear_widgets_keep_stretch(self.library_layout)
        groups = self._scan_library()
        for group in groups:
            self.library_layout.insertWidget(
                self.library_layout.count() - 1, self._library_group(group)
            )
        self.library_empty.setVisible(not groups)

    def _scan_library(self) -> list[dict]:
        root = Path(self.settings.download_dir)
        groups: list[dict] = []
        try:
            folders = sorted(
                (p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name.lower()
            )
        except OSError:
            return groups
        for folder in folders:
            files = []
            for file in sorted(folder.glob("*.mp4")):
                match = re.search(r"- Ep (\S+)", file.stem)
                try:
                    size = file.stat().st_size
                except OSError:
                    size = -1
                files.append(
                    {
                        "label": match.group(1) if match else file.stem,
                        "path": str(file),
                        "size": size,
                    }
                )
            if files:
                groups.append({"title": folder.name, "files": files})
        return groups

    def _library_group(self, group: dict) -> QWidget:
        box = QFrame()
        box.setObjectName("Row")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        header = QHBoxLayout()
        title = QLabel(group["title"])
        title.setStyleSheet("font-weight:600;")
        header.addWidget(title)
        header.addStretch(1)
        count = QLabel(f"{len(group['files'])} file")
        count.setObjectName("Muted")
        header.addWidget(count)
        layout.addLayout(header)

        total = len(group["files"])
        for entry in group["files"]:
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(QLabel(f"Episodio {entry['label']}"))
            line.addStretch(1)
            size = QLabel(human_size(entry["size"]))
            size.setObjectName("Muted")
            line.addWidget(size)
            play = QPushButton("▶  Riproduci")
            play.setObjectName("Ghost")
            play.clicked.connect(
                lambda _=False, t=group["title"], lab=entry["label"], p=entry["path"], n=total:  # noqa: E501
                self._play_local(t, lab, p, n)
            )
            line.addWidget(play)
            layout.addLayout(line)
        return box

    def _play_local(self, title: str, label: str, path: str, total: int) -> None:
        entry = self.history.entry(title) or {}
        slug = entry.get("slug", "")
        # L'indirizzo non si fabbrica dallo slug: la forma /anime/<slug>/ep-<n> e' di
        # AnimeSaturn, e su AnimeUnity produce una stringa che nessun portale sa
        # leggere -- che poi finirebbe nella cronologia al posto di quella buona. Si
        # deriva da quella registrata quando la forma lo permette, altrimenti si
        # lascia vuota: `record` conserva la vecchia, e il file si riproduce da disco
        # senza bisogno di nessun indirizzo.
        watch = sibling_watch_path(entry.get("watch_path", "") or "", str(label))
        self._launch_player(
            title,
            Episode(str(label), watch),
            slug=slug,
            total=total,
            resume_ms=self.history.resume_position(title, label),
            local_path=path,
            # Il portale registrato; se la riga non c'e' ancora, quello in uso. Senza,
            # la riga che nasce guardando un file finirebbe fra le voci vecchie, cioe'
            # su AnimeSaturn, e sparirebbe dall'elenco nell'istante in cui si crea.
            source_id=entry.get("source_id", "") or (self.portal or ""),
        )

    # ------------------------------------------------------------------ #
    # Search / browse
    # ------------------------------------------------------------------ #
    def _toggle_filters(self) -> None:
        self.filter_panel.setVisible(self.filter_toggle.isChecked())
        self._update_filter_toggle_text()

    def _update_filter_toggle_text(self) -> None:
        """Keep the 'Filtri' button showing the active-filter count and open state."""
        active = sum(1 for dropdown in self.filter_combos.values() if dropdown.values())
        badge = f"  ({active})" if active else ""
        arrow = "▴" if self.filter_panel.isVisible() else "▾"
        self.filter_toggle.setText(f"🎛  Filtri{badge}  {arrow}")

    # ------------------------------------------------------------------ #
    # Search-as-you-type suggestions
    # ------------------------------------------------------------------ #
    def _on_search_text_edited(self, text: str) -> None:
        if len(text.strip()) < 2:
            self._suggest_timer.stop()
            self._suggest_model.setStringList([])
        else:
            self._suggest_timer.start()  # (re)start the debounce window

    def _fetch_suggestions(self) -> None:
        query = self.search_input.text().strip()
        if len(query) < 2:
            return
        self._suggest_token += 1
        worker = SuggestWorker(self.sources, self._suggest_token, query)
        worker.signals.results.connect(self._on_suggestions)
        self.io_pool.start(worker)

    def _on_suggestions(self, token: object, results: list) -> None:
        if token != self._suggest_token or not self.search_input.hasFocus():
            return
        self._suggest_map = {}
        titles: list[str] = []
        for record in results:
            # Letture morbide: i suggerimenti arrivano da piu' portali, e un campo che
            # un portale non riempie non deve far cadere la tendina di tutti.
            title = str(record.get("title") or "")
            if not title:
                continue
            if title in self._suggest_map:  # disambiguate rare duplicate titles
                year = record.get("year") or ""
                title = f"{title}  ·  {year}" if year else f"{title} ({record.get('slug', '')})"
            self._suggest_map[title] = record
            titles.append(title)
        self._suggest_model.setStringList(titles)
        if titles:
            self.completer.complete()
        else:
            self.completer.popup().hide()

    def _on_suggestion_chosen(self, title: str) -> None:
        record = self._suggest_map.get(title)
        if not record:
            return
        self._suggest_timer.stop()
        self.search_input.setText(str(record.get("title") or ""))
        # Convertito qui e non nella chiamata: `main_window` non ha un aiutante per
        # questo, e un conteggio scritto come testo da un portale non deve far
        # cadere l'apertura della scheda.
        try:
            conteggio = int(record.get("episodes_count") or 0)
        except (TypeError, ValueError):
            conteggio = 0
        # The suggestion already carries everything the detail header needs, so open it
        # straight away (plot/episodes are then loaded from the anime page as usual).
        self._open_detail(
            Anime(
                slug=str(record.get("slug") or ""),
                title=str(record.get("title") or ""),
                poster=str(record.get("poster") or ""),
                anime_type=str(record.get("type") or ""),
                dubbed=bool(record.get("dubbed")),
                episodes_count=conteggio,
                year=str(record.get("year") or ""),
                score="",
                source_id=record.get("source_id") or "animesaturn",
            )
        )

    def _apply_portal_to_filters(self) -> None:
        """Spegne nel pannello i filtri che il portale attivo non sa esprimere.

        Impedire la domanda e' meglio che spiegare la risposta. Finche' il comando
        restava attivo, chiedere la lingua originale su AnimeUnity tornava un elenco
        vuoto indistinguibile da «nessun risultato»: l'utente leggeva «questo anime non
        c'e'» dove la verita' era «qui non si puo' chiedere cosi'», e andava a cercare il
        guasto nel posto sbagliato.

        Niente messaggi: il pannello **e'** la spiegazione, e resta la' da leggere
        invece di passare. Che qualcosa sia cambiato si vede comunque dal contatore sul
        pulsante dei filtri, che scende da se'.
        """
        combos = getattr(self, "filter_combos", None)
        if not combos or getattr(self, "sources", None) is None:
            return
        esprimibili = self.sources.expressible_filters()
        nomi = " / ".join(portal_label(s.id) for s in self.sources.browsing)
        for chiave, dropdown in combos.items():
            if chiave not in esprimibili:
                dropdown.unrestrict()
                continue
            quale = _FILTER_REASONS.get(chiave, chiave)
            dropdown.restrict(
                esprimibili[chiave], f"{nomi} non sa filtrare per {quale}."
            )
        query = getattr(self, "_query", None)
        if query:
            query["filters"] = _prune_filters(query.get("filters"), esprimibili)
        self._update_filter_toggle_text()

    def _current_filters(self) -> dict:
        """Return the non-empty advanced-filter selections (dimension -> [values])."""
        return {
            key: dropdown.values()
            for key, dropdown in self.filter_combos.items()
            if dropdown.values()
        }

    def _reset_filters(self) -> None:
        for dropdown in self.filter_combos.values():
            dropdown.clear()
        self._update_filter_toggle_text()
        self._run_query()

    def _run_query(self) -> None:
        """Gather the search box + sort/dub + advanced filters and run the query."""
        self._start_query(
            title=self.search_input.text().strip(),
            sort=self.order_combo.currentData(),
            dub=self.dub_combo.currentData(),
            filters=self._current_filters(),
        )

    def _browse(self, value: str) -> None:
        """Quick-view chip: clear the search box and advanced filters, then run."""
        self.search_input.clear()
        for dropdown in self.filter_combos.values():
            dropdown.clear()
        self._update_filter_toggle_text()
        # Reflect the value in the sort combo when it is one of the sort options.
        for i in range(self.order_combo.count()):
            if self.order_combo.itemData(i) == value:
                self.order_combo.setCurrentIndex(i)
                break
        self._start_query(
            title="", sort=value, dub=self.dub_combo.currentData(), filters={}
        )

    def _start_query(self, *, title: str, sort: str, dub: str, filters: dict) -> None:
        self.catalog_stack.setCurrentIndex(0)
        # Qualunque ricerca riempie la griglia col portale attivo: da qui non e' vecchia.
        self._catalog_stale = False
        self._search_token += 1
        self._append_next = False
        self._query = {
            "title": title, "sort": sort, "dub": dub, "filters": filters, "page": 1,
        }
        self._result_count = 0
        _clear_layout(self.grid)
        self.load_more_button.setVisible(False)
        self.status_label.setText("Caricamento…")
        self._spawn_search()

    def _on_load_more(self) -> None:
        self._append_next = True
        self._query["page"] += 1
        self.load_more_button.setEnabled(False)
        self.load_more_button.setText("Caricamento…")
        self._spawn_search()

    def _spawn_search(self) -> None:
        worker = SearchWorker(
            self.sources,
            self._search_token,
            title=self._query["title"] or None,
            sort=self._query["sort"],
            page=self._query["page"],
            dub=self._query["dub"],
            filters=self._query["filters"],
        )
        worker.signals.results.connect(self._on_search_results)
        worker.signals.error.connect(self._on_search_error)
        worker.signals.unreachable.connect(self._on_search_unreachable)
        self.io_pool.start(worker)

    def _on_search_results(
        self, token: object, animes: list, page_full: bool = False
    ) -> None:
        if token != self._search_token:
            return  # stale response from a superseded query
        if not self._append_next and not animes:
            self.status_label.setText(self._no_results_text())
            self.load_more_button.setVisible(False)
            return

        for anime in animes:
            card = AnimeCard(anime, self.client, self.io_pool)
            card.clicked.connect(self._open_detail)
            self.grid.addWidget(card)

        self._result_count += len(animes)
        self._append_next = False
        self.status_label.setText(f"{self._result_count} risultati")

        self.load_more_button.setVisible(self._has_more(len(animes), page_full))
        self.load_more_button.setEnabled(True)
        self.load_more_button.setText("Carica altri risultati")

    def _has_more(self, quante: int, page_full: bool) -> bool:
        """Se offrire «Carica altri risultati».

        ``page_full`` arriva da chi lo sa: il registro, che lo misura **prima** di fondere
        i duplicati. Contare le schede rimaste non funziona, e provarci e' costato quasi
        tutto il catalogo di AnimeSaturn — la fusione accorcia la pagina di proposito, un
        anime doppiato e il suo gemello sottotitolato sono lo stesso anime e ne resta una
        scheda sola, quindi trenta schede del sito diventavano ventisei e il confronto
        falliva. Su sei viste misurate, il pulsante compariva in una.

        Resta il caso dei filtri che l'app applica **sui risultati**: il Sub/Dub sugli
        endpoint di sfoglio, che non lo accettano nella richiesta, o una scelta multipla
        di generi. Là la pagina arriva corta dal portale stesso, quindi ``page_full`` è
        falso pur non essendo la fine, e basta che sia arrivato qualcosa.

        Il prezzo è un clic a vuoto sull'ultima pagina vera, dopo il quale il pulsante si
        nasconde da sé: nascondere un catalogo è un danno, sprecare un clic no.
        """
        if page_full:
            return True
        query = getattr(self, "_query", None) or {}
        potato = bool(query.get("dub")) or bool(query.get("filters"))
        return potato and quante > 0

    def _no_results_text(self) -> str:
        """«Nessun risultato», dicendo su quale portale si è cercato.

        Con un portale solo il silenzio diventa visibile: finora l'altro riempiva la
        griglia, e un filtro che questo non sa esprimere non si notava. Senza dirlo,
        l'utente legge «questo anime non c'è» invece di «qui non si può chiedere così»,
        e va a cercare il problema nel posto sbagliato — magari nel dominio di un
        portale che non è stato nemmeno interrogato.
        """
        if len(self.sources.browsing) < len(self.sources.sources):
            return (
                f"Nessun risultato su {portal_label(self.portal)}. L'altro portale non "
                "è stato interrogato: cambia portale in alto per cercare anche lì."
            )
        return "Nessun risultato trovato."

    def _on_search_unreachable(
        self, token: object, message: str, failed: list
    ) -> None:
        """Nessun portale attivo ha risposto: dirlo, e cercare un indirizzo nuovo.

        Finora questo caso tornava una lista vuota e si leggeva «Nessun risultato su
        AnimeUnity»: una risposta a una domanda mai posta, che manda a cercare il
        problema nel catalogo invece che nella rete. E, cosa peggiore, la cura del
        dominio non partiva mai -- era invocata solo all'avvio, quindi un portale che
        traslocava a meta' sessione restava perduto per tutta la sessione.
        """
        if token != self._search_token:
            return
        nomi = ", ".join(portal_label(s) for s in failed) or "Nessun portale"
        # Solo AnimeUnity ha un elenco di domini di ricambio da cui ripartire; per
        # AnimeSaturn, su questa app, non c'e' niente da cercare, e prometterlo
        # sarebbe falso.
        curabili = [s for s in failed if s == "animeunity"]
        if curabili:
            self._retry_after_heal = True
            self._heal_animeunity_domain()
            coda = (
                " Sto cercando l'indirizzo aggiornato: se lo trovo, la ricerca "
                "riparte da sola."
            )
        else:
            coda = " Controlla la connessione e riprova."
        self.status_label.setText(
            f"{nomi} non ha risposto, quindi la ricerca non e' nemmeno partita: "
            f"non e' «nessun risultato».{coda}"
        )
        self.load_more_button.setEnabled(True)
        self.load_more_button.setText("Carica altri risultati")

    def _on_search_error(self, token: object, message: str) -> None:
        if token != self._search_token:
            return
        self.status_label.setText(f"Errore di rete: {message}")
        self.load_more_button.setEnabled(True)
        self.load_more_button.setText("Carica altri risultati")

    # ------------------------------------------------------------------ #
    # Detail / episodes
    # ------------------------------------------------------------------ #
    def _open_detail(self, anime: Anime) -> None:
        self._detail_anime = anime
        self.catalog_stack.setCurrentIndex(1)
        self.detail_title.setText(anime.title)
        self._update_favorite_button()
        meta_bits = [
            bit
            for bit in (
                anime.anime_type,
                anime.year,
                f"{anime.episodes_count} episodi" if anime.episodes_count else "",
                f"⭐ {anime.score}" if anime.score else "",
                "DUB ITA" if anime.dubbed else "SUB ITA",
            )
            if bit
        ]
        self.detail_meta.setText("   ·   ".join(meta_bits))
        plot = anime.plot or ""
        self.detail_plot.setText(plot[:600] + ("…" if len(plot) > 600 else ""))

        self._load_detail_poster(anime.poster)

        self.episode_list.clear()
        self.episodes_status.setText("Caricamento episodi…")
        self.download_button.setEnabled(False)
        # Il sondaggio dell'anime precedente non vale per questo: si riapre tutto e si
        # richiede. Lasciarlo acceso mostrerebbe su «Naruto» cio' che si era scoperto
        # su «Akame ga Kill!».
        self._reset_quality_availability()

        count = max(anime.episodes_count, 1)
        self.range_from.setMaximum(count)
        self.range_to.setMaximum(count)
        self.range_from.setValue(1)
        self.range_to.setValue(count)

        worker = EpisodesWorker(self.sources, anime)
        worker.signals.results.connect(self._on_episodes_results)
        worker.signals.error.connect(self._on_episodes_error)
        self.io_pool.start(worker)

    def _load_detail_poster(self, url: str) -> None:
        self.detail_poster.setText("🎬")
        self.detail_poster.setPixmap(QPixmap())
        if not url:
            return
        cached = AnimeCard._pixmap_cache.get(url)
        if cached is not None:
            self._apply_detail_poster(url, cached)
            return
        worker = PosterWorker(self.client, url)
        worker.signals.done.connect(self._on_detail_poster_bytes)
        self.io_pool.start(worker)

    def _on_detail_poster_bytes(self, url: str, data: bytes) -> None:
        pixmap = QPixmap()
        if pixmap.loadFromData(data):
            AnimeCard._pixmap_cache[url] = pixmap
            self._apply_detail_poster(url, pixmap)

    def _apply_detail_poster(self, url: str, pixmap: QPixmap) -> None:
        # Only apply if the user is still looking at this anime.
        if self._detail_anime and self._detail_anime.poster == url:
            self.detail_poster.setText("")
            self.detail_poster.setPixmap(
                pixmap.scaled(
                    180, 254, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
                )
            )

    def _on_episodes_results(self, key: object, episodes: list, plot: str) -> None:
        if not self._detail_anime or key != self._detail_anime.key:
            return

        # The card carries no synopsis; fill it in now that the anime page is loaded.
        if plot:
            self._detail_anime.plot = plot
            self.detail_plot.setText(plot[:600] + ("…" if len(plot) > 600 else ""))

        # The episode tiles are the authoritative count: refine the range spinboxes.
        self._detail_total = len(episodes)
        if episodes:
            count = len(episodes)
            self.range_from.setMaximum(count)
            self.range_to.setMaximum(count)
            self.range_to.setValue(count)

        # Look at what is already on disk so completed/incomplete episodes are marked.
        folder = Path(self.settings.download_dir) / sanitize_name(
            nome_con_edizione(self._detail_anime.title, self._detail_anime.slug)
        )
        try:
            existing_names = [p.name for p in folder.iterdir()] if folder.is_dir() else []
        except OSError:
            existing_names = []

        self.episode_list.clear()
        done = incomplete = 0
        for episode in episodes:
            status = episode_status(existing_names, self._detail_anime.title, episode)
            text = episode.number_label
            item = QListWidgetItem(text)
            if status == "complete":
                item.setText(f"{text}     ✓ scaricato")
                item.setForeground(QColor(GOOD))
                done += 1
            elif status == "partial":
                item.setText(f"{text}     ⏸ incompleto — riprendi")
                item.setForeground(QColor(WARN))
                incomplete += 1
            item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            item.setCheckState(Qt.Unchecked)
            item.setData(Qt.UserRole, episode)
            self.episode_list.addItem(item)

        summary = f"{len(episodes)} episodi disponibili"
        extra = []
        if done:
            extra.append(f"{done} già scaricati")
        if incomplete:
            extra.append(f"{incomplete} da completare")
        if extra:
            summary += "  ·  " + ", ".join(extra)
        # Tenuta da parte: il sondaggio delle qualità risponde dopo, e allora si
        # aggiunge a questa riga invece di ricostruirla.
        self._episodes_summary = summary
        self.episodes_status.setText(summary)
        # Dove non c'è scelta lo si dice subito: il sondaggio non partirà nemmeno, e
        # nessuno arriverebbe mai a scriverlo.
        self._scrivi_qualita_in_chiaro()
        self.download_button.setEnabled(bool(episodes))
        self._probe_quality_availability(episodes)

    def _on_episodes_error(self, key: object, message: str) -> None:
        if not self._detail_anime or key != self._detail_anime.key:
            return
        self.episodes_status.setText(f"Errore nel caricamento episodi: {message}")

    def _set_all_episodes(self, *, checked: bool) -> None:
        state = Qt.Checked if checked else Qt.Unchecked
        for i in range(self.episode_list.count()):
            self.episode_list.item(i).setCheckState(state)

    def _select_range(self) -> None:
        low = self.range_from.value()
        high = self.range_to.value()
        if low > high:
            low, high = high, low
        for i in range(self.episode_list.count()):
            item = self.episode_list.item(i)
            episode: Episode = item.data(Qt.UserRole)
            value = episode.number_value
            in_range = value is not None and low <= value <= high
            item.setCheckState(Qt.Checked if in_range else Qt.Unchecked)

    def _checked_episodes(self) -> list[Episode]:
        result = []
        for i in range(self.episode_list.count()):
            item = self.episode_list.item(i)
            if item.checkState() == Qt.Checked:
                result.append(item.data(Qt.UserRole))
        return result

    # ------------------------------------------------------------------ #
    # Preview player
    # ------------------------------------------------------------------ #
    def _preview_episode(self, item) -> None:
        episode = item.data(Qt.UserRole)
        if episode is not None:
            self._open_player(episode)

    def _open_player(self, episode: Episode) -> None:
        """Play an episode from the detail view (local file if downloaded, else stream)."""
        if not self._detail_anime:
            return
        anime = self._detail_anime
        total = self.episode_list.count() or anime.episodes_count
        self._launch_player(
            anime.title,
            episode,
            slug=anime.slug,
            poster=anime.poster,
            total=total,
            source_id=anime.source_id,
        )

    def _launch_player(
        self,
        anime_title: str,
        episode: Episode,
        *,
        slug: str = "",
        poster: str = "",
        total: int = 0,
        resume_ms: int | None = None,
        local_path: str = "",
        source_id: str = "",
    ) -> None:
        # Prefer an already-downloaded copy (instant, offline) when we have one.
        if not local_path:
            local_path = self._find_local_file(anime_title, episode.number, slug)
        if resume_ms is None:
            resume_ms = self.history.resume_position(anime_title, episode.number)
        window = PlayerWindow(
            self.sources,
            anime_title,
            episode,
            self.io_pool,
            slug=slug,
            poster=poster,
            total=total,
            resume_ms=resume_ms,
            local_path=local_path,
            source_id=source_id,
            # Vale anche per guardare, non solo per scaricare: con una connessione
            # lenta, 480p parte prima e non si blocca. Letta adesso, cosi' ogni
            # apertura ubbidisce alla scelta corrente.
            quality=self.settings.preferred_quality,
            parent=None,  # unowned top-level: its own taskbar button + working minimise
        )
        window.download_requested.connect(self._enqueue_one)
        # Read progress from the player (its episode changes when it auto-advances).
        window.progress.connect(
            lambda pos, dur, fin, w=window: self._on_player_progress(w, pos, dur, fin)
        )
        window.ended.connect(lambda w=window: self._advance_player(w))
        window.previous_requested.connect(lambda w=window: self._change_episode(w, -1))
        window.finished.connect(lambda _r, w=window: self._on_player_closed(w))
        self._players.add(window)
        window.show()

    def _on_player_closed(self, window) -> None:
        self._players.discard(window)
        self._refresh_watch_views()
        self._auto_sync()  # push where you got to, so the phone can pick it up

    def _on_player_progress(self, player, position, duration, finished) -> None:
        # Push progress while watching, not only when the player closes: otherwise
        # picking up the phone mid-episode finds nothing new on the account. The
        # once-a-minute throttle keeps this to a trickle even though the player reports
        # progress every few seconds.
        self._auto_sync()
        self.history.record(
            title=player.anime_title,
            episode_number=player.episode.number,
            total_episodes=player.total,
            position_ms=position,
            duration_ms=duration,
            finished=finished,
            slug=player.slug,
            poster=player.poster,
            watch_path=player.episode.watch_path,
            file_path=player.local_path,
            source_id=player.source_id,
        )

    def _advance_player(self, player) -> None:
        """When an episode ends, auto-play the next one in the same window."""
        self._change_episode(player, 1)

    def _change_episode(self, player, delta: int) -> None:
        """Load the episode ``delta`` steps away (next/previous) in the same window."""
        try:
            current = int(str(player.episode.number))
        except (TypeError, ValueError):
            return
        target = current + delta
        if target < 1:
            return  # already at the first episode
        if player.total and target > player.total:
            return  # last episode: nothing to advance to
        number = str(target)
        # Prima si guarda nella lista degli episodi, quando e' quella di quest'anime:
        # la' c'e' l'indirizzo **vero**, anche su AnimeUnity dove non e' derivabile.
        watch = self._episode_watch_path(player.anime_title, number)
        if not watch:
            # Nessuna lista a disposizione: si deriva solo se la forma lo permette.
            # Prima qui si fabbricava `/anime/<slug>/ep-<n>` su qualunque portale --
            # su AnimeUnity una stringa illeggibile, che il player non riusciva a
            # risolvere e che il resoconto di avanzamento scriveva poi nella
            # cronologia sopra l'indirizzo che funzionava, degradando la riga anche
            # per le volte successive. Vuoto costa una ricerca per titolo; inventato
            # costava la riga.
            watch = sibling_watch_path(player.episode.watch_path, number)
        player.play_episode(
            Episode(number, watch),
            local_path=self._find_local_file(player.anime_title, number, player.slug),
            resume_ms=self.history.resume_position(player.anime_title, number),
        )

    def _episode_watch_path(self, anime_title: str, number: str) -> str:
        """L'indirizzo vero dell'episodio ``number``, se la sua lista e' caricata.

        Vale solo quando la scheda aperta e' di quest'anime: la lista e' una sola, e
        leggerla per un anime diverso darebbe l'indirizzo di un'altra serie.
        """
        anime = self._detail_anime
        if anime is None or anime.title != anime_title:
            return ""
        for i in range(self.episode_list.count()):
            episode = self.episode_list.item(i).data(Qt.UserRole)
            if episode is not None and str(episode.number) == number:
                return episode.watch_path or ""
        return ""

    def _find_local_file(self, title: str, number: str, slug: str = "") -> str:
        """Path to the downloaded ``.mp4`` for an episode, or ``""`` if not present.

        Lo slug serve per l'edizione: senza, aprire la scheda doppiata riprodurrebbe il
        file sottotitolato che porta lo stesso nome in un'altra cartella.
        """
        folder = Path(self.settings.download_dir) / sanitize_name(
            nome_con_edizione(title, slug)
        )
        if not folder.is_dir():
            return ""
        prefix = f"{sanitize_name(title)} - Ep {episode_label(Episode(str(number), ''))}"
        try:
            for file in folder.glob("*.mp4"):
                if file.stem == prefix or file.stem.startswith(prefix + " "):
                    return str(file)
        except OSError:
            return ""
        return ""

    def _enqueue_one(
        self, anime_title: str, episode: Episode, source_id: str = "", slug: str = ""
    ) -> None:
        dest_dir = Path(self.settings.download_dir) / sanitize_name(
            nome_con_edizione(anime_title, slug)
        )
        self._enqueue_download(anime_title, episode, dest_dir, source_id)
        self.tabs.setCurrentIndex(self._downloads_tab_index)
        self._update_empty_queue()

    # ------------------------------------------------------------------ #
    # Downloads
    # ------------------------------------------------------------------ #
    def _download_selected(self) -> None:
        if not self._detail_anime:
            return
        episodes = self._checked_episodes()
        if not episodes:
            QMessageBox.information(
                self, "Nessun episodio", "Seleziona almeno un episodio da scaricare."
            )
            return

        anime = self._detail_anime
        dest_dir = Path(self.settings.download_dir) / sanitize_name(
            nome_con_edizione(anime.title, anime.slug)
        )

        saltati = 0
        for episode in episodes:
            # Il portale della scheda aperta: e' da la' che vengono questi episodi.
            if not self._enqueue_download(
                anime.title, episode, dest_dir, anime.source_id
            ):
                saltati += 1

        self.tabs.setCurrentIndex(self._downloads_tab_index)
        self._update_empty_queue()
        if saltati:
            # Dirlo, non tacerlo: premere Scarica e non veder succedere niente è il
            # genere di silenzio che fa premere di nuovo — e premere di nuovo era
            # esattamente ciò che rompeva il file.
            dettaglio = (
                "1 era già in download con la stessa qualità e non l'ho accodato "
                "di nuovo"
                if saltati == 1
                else f"{saltati} erano già in download con la stessa qualità e non "
                "li ho accodati di nuovo"
            )
            QMessageBox.information(
                self,
                "Già in coda",
                f"{len(episodes) - saltati} in download.\n\n{dettaglio}: due "
                "download dello stesso file si sovrascrivono a vicenda, e ne esce "
                "un video rotto.",
            )

    def _enqueue_download(
        self,
        anime_title: str,
        episode: Episode,
        dest_dir: Path,
        source_id: str = "",
    ) -> bool:
        """Accoda un episodio, se non sta già scendendo. Vero se l'ha accodato."""
        quality = self.settings.preferred_quality
        chiave = (str(dest_dir), anime_title, str(episode.number), quality)
        if chiave in self._in_flight.values():
            return False
        self._task_counter += 1
        task_id = self._task_counter
        row = DownloadRow(task_id, f"{anime_title}  ·  {episode.number_label}")
        row.cancel_requested.connect(self._cancel_task)
        row.remove_requested.connect(self._remove_task)
        # Insert above the trailing stretch.
        self.queue_layout.insertWidget(self.queue_layout.count() - 1, row)
        self._rows[task_id] = row

        task = DownloadTask(
            self.client,
            self.sources,
            task_id,
            anime_title,
            episode,
            dest_dir,
            source_id=source_id,
            # Letta adesso e non tenuta da parte: cambiandola fra un download e il
            # successivo, il successivo deve ubbidire a quella nuova.
            quality=quality,
        )
        task.signals.progress.connect(self._on_task_progress)
        task.signals.status.connect(self._on_task_status)
        task.signals.finished.connect(self._on_task_finished)
        self._tasks[task_id] = task
        self._in_flight[task_id] = chiave
        self.download_pool.start(task)
        return True

    def _on_task_progress(self, task_id: int, downloaded: int, total: int, speed: float) -> None:
        row = self._rows.get(task_id)
        if row:
            row.set_progress(downloaded, total, speed)

    def _on_task_status(self, task_id: int, text: str) -> None:
        row = self._rows.get(task_id)
        if row:
            row.set_status(text)

    def _on_task_finished(self, task_id: int, success: bool, message: str) -> None:
        row = self._rows.get(task_id)
        if row:
            row.set_finished(success, message)
        self._tasks.pop(task_id, None)
        self._in_flight.pop(task_id, None)
        self._update_empty_queue()
        if success:
            self._refresh_watch_views()  # a new file may belong in the library

    def _cancel_task(self, task_id: int) -> None:
        task = self._tasks.get(task_id)
        if task:
            task.cancel()

    def _remove_task(self, task_id: int) -> None:
        row = self._rows.pop(task_id, None)
        if row:
            row.deleteLater()
        self._tasks.pop(task_id, None)
        self._in_flight.pop(task_id, None)
        self._update_empty_queue()

    def _clear_finished(self) -> None:
        for task_id, row in list(self._rows.items()):
            if task_id not in self._tasks:  # finished tasks are removed from _tasks
                self._rows.pop(task_id, None)
                row.deleteLater()
        self._update_empty_queue()

    def _update_empty_queue(self) -> None:
        self.empty_queue_label.setVisible(not self._rows)
        active = len(self._tasks)
        self.tabs.setTabText(
            self._downloads_tab_index,
            f"Download ({active})" if active else "Download",
        )

    # ------------------------------------------------------------------ #
    # Settings
    # ------------------------------------------------------------------ #
    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Scegli la cartella di download", self.settings.download_dir
        )
        if folder:
            self.settings.download_dir = folder
            self.folder_button.setToolTip(folder)
            self._refresh_folder_label()

    def _refresh_folder_label(self) -> None:
        if hasattr(self, "folder_label"):
            self.folder_label.setText(f"Cartella:  {self.settings.download_dir}")

    def _on_concurrency_changed(self, value: int) -> None:
        self.settings.concurrency = value
        self.download_pool.setMaxThreadCount(value)

    # ------------------------------------------------------------------ #
    def closeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        # Close any open preview windows first (stops their media playback cleanly).
        for window in list(self._players):
            window.close()
        # Cancel in-flight downloads (this also closes their live streams), then give
        # the pool a bounded moment to unwind before closing the shared HTTP client.
        for task in self._tasks.values():
            task.cancel()
        self.download_pool.clear()  # drop queued-but-not-started tasks
        self.download_pool.waitForDone(3000)
        self.client.close()
        super().closeEvent(event)


def create_window(portal: str | None = None) -> MainWindow:
    """Create and return the main window (style applied by the caller)."""
    window = MainWindow(portal=portal)
    window.setStyleSheet(APP_QSS)
    return window
