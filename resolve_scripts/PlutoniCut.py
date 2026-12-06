"""
PlutoniCut - la casa degli strumenti Plutonic per DaVinci Resolve
(Workspace > Scripts > Utility > PlutoniCut)

Una sola finestra con tutti gli strumenti, come AutoCut: a sinistra l'elenco
(BeaTonic, PlutonicEdit, SubFinder...), a destra lo strumento aperto. Si passa
dall'uno all'altro senza perdere niente: ogni strumento resta com'era.

Gli strumenti sono gli stessi plugin di sempre, inclusi qui dentro da build.py:
per aggiungerne uno nuovo basta metterlo nell'elenco TOOLS di build.py.

Self-contained: gira con il Python interno di Resolve, zero dipendenze esterne.
"""

import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zlib

try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
except ImportError:                      # Python < 3.7
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn

    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

# --------------------------------------------------------------------------
# Connessione a Resolve
# --------------------------------------------------------------------------
try:
    resolve  # iniettata quando si lancia da Workspace > Scripts
except NameError:
    import DaVinciResolveScript as _dvr
    resolve = _dvr.scriptapp("Resolve")

APP = "PlutoniCut"
VERSION = "1.0"

# --------------------------------------------------------------------------
# Finestra a parte (Chrome/Edge in modalita' "app", oppure il browser predefinito)
# servita da un piccolo server DENTRO il plugin, SOLO su questo computer.
# Gli script Utility girano in un processo a parte (fuscript), quindi il plugin
# puo' tenere il suo ciclo: la finestra manda i comandi, il plugin li esegue.
# --------------------------------------------------------------------------
_LOGO = os.path.join(os.environ.get("APPDATA", ""), "Blackmagic Design",
                     "DaVinci Resolve", "Support", "Fusion", "Scripts", "Utility",
                     "plutonic_logo.png")
_NOWIN = 0x08000000 if os.name == "nt" else 0   # niente console che lampeggia
_PL = os.path.join(os.environ.get("APPDATA", ""), "Plutonic")
_THEME_FILE = os.path.join(_PL, "theme.txt")     # condiviso con BeaTonic
_SET_FILE = os.path.join(_PL, APP.lower() + ".json")
WEB = os.path.join(tempfile.gettempdir(), "Plutonic", APP)
LOOKS = ("studio", "labs", "notte")

STATE = {"log": "", "status": "Pronto.", "busy": "", "quit": False, "pinged": 0.0}
CMDQ = queue.Queue()      # comandi dalla finestra, eseguiti dal plugin uno alla volta
SERVER = {"srv": None, "port": None}


def load_theme():
    try:
        with open(_THEME_FILE, "r") as f:
            t = f.read().strip()
        return t if t in ("studio", "labs") else "studio"
    except Exception:
        return "studio"


def save_theme(name):
    try:
        os.makedirs(_PL, exist_ok=True)
        with open(_THEME_FILE, "w") as f:
            f.write(name)
    except Exception:
        pass


def _save_settings():
    try:
        os.makedirs(_PL, exist_ok=True)
        with open(_SET_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(SET, f)
        os.replace(_SET_FILE + ".tmp", _SET_FILE)
    except Exception:
        pass


def _app_windows(title):
    """Finestre di Chrome/Edge visibili con quel titolo (solo Windows)."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    found = []

    def cb(h, _l):
        n = u.GetWindowTextLengthW(h)
        if n and u.IsWindowVisible(h):
            b = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(h, b, n + 1)
            if b.value == title:
                c = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(h, c, 64)
                if c.value.startswith("Chrome_WidgetWin"):
                    found.append(h)
        return True
    u.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return found


def _pin_windows(titles, on, front=False):
    """Tiene le finestre del plugin SEMPRE DAVANTI (anche quando clicchi in Resolve).
    Tocca solo le finestre che non lo sono gia' (cosi' non rimescola l'ordine);
    front=True le porta comunque in cima, nell'ordine di 'titles' (l'ultima sopra)."""
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        flags = 0x0001 | 0x0002 | 0x0010          # niente spostamenti, non ruba il fuoco
        n = 0
        for title in titles:
            for h in _app_windows(title):
                top = bool(u.GetWindowLongW(h, -20) & 0x8)   # WS_EX_TOPMOST
                if on and (front or not top):
                    u.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, flags)
                elif not on and front:             # in cima una volta sola, poi normale
                    u.SetWindowPos(h, wintypes.HWND(-1), 0, 0, 0, 0, flags)
                    u.SetWindowPos(h, wintypes.HWND(-2), 0, 0, 0, 0, flags)
                elif not on and top:
                    u.SetWindowPos(h, wintypes.HWND(-2), 0, 0, 0, 0, flags)
                n += 1
        return n
    except Exception:
        return 0


def _bring_front(title, on, wait=10.0):
    """Appena la finestra appare, la porta sopra le altre del plugin (in un thread)."""
    def run():
        end = time.time() + wait
        while time.time() < end:
            if _pin_windows((title,), on, front=True):
                return
            time.sleep(0.2)
    threading.Thread(target=run, daemon=True).start()


def _apply_look(d):
    """Impostazioni comuni: aspetto e "sempre davanti"."""
    if d.get("look") in LOOKS and d["look"] != SET["look"]:
        SET["look"] = d["look"]
        save_theme("labs" if SET["look"] == "labs" else "studio")
    if "ontop" in d and bool(d["ontop"]) != SET.get("ontop", True):
        SET["ontop"] = bool(d["ontop"])
        _pin_windows(TITLES, SET["ontop"])


def _load_settings():
    try:
        with open(_SET_FILE, "r", encoding="utf-8") as f:
            _apply_settings(json.load(f), save=False)
    except Exception:
        pass


def set_status(m):
    STATE["status"] = m


def set_log(m):
    STATE["log"] = m


class _Handler(BaseHTTPRequestHandler):
    """Server SOLO su 127.0.0.1: la pagina (/), lo stato (/api/state) e i comandi."""

    def log_message(self, *a):
        pass

    def _send(self, data, ctype="application/json", code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        STATE["pinged"] = time.time()
        p = self.path.split("?")[0]
        try:
            if p == "/":
                self._send(PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif p == "/api/state":
                self._send(json.dumps(_state()).encode("utf-8"))
            elif p in GETS:
                out = GETS[p]()
                if isinstance(out, tuple):              # (byte, tipo): es. un'immagine
                    self._send(out[0], out[1])
                else:
                    self._send(json.dumps(out).encode("utf-8"))
            elif p in ("/logo", "/favicon.ico"):
                with open(_LOGO, "rb") as f:
                    self._send(f.read(), "image/png")
            else:
                self._send(b"not found", "text/plain", 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._send(str(e).encode("utf-8"), "text/plain", 500)
            except Exception:
                pass

    def do_POST(self):
        STATE["pinged"] = time.time()
        n = int(self.headers.get("Content-Length") or 0)
        try:
            d = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8", "replace") or "{}")
        except Exception:
            d = {}
        p = self.path.split("?")[0]
        if p == "/api/set":
            _apply_settings(d)
        elif p == "/api/cmd":
            _apply_settings(d.get("set") or {})
            CMDQ.put((d.get("cmd"), d.get("arg")))
        else:
            return self._send(b"not found", "text/plain", 404)
        self._send(b"ok", "text/plain")


def start_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    SERVER.update(srv=srv, port=srv.server_address[1])
    return SERVER["port"]


def _url(path=""):
    return "http://127.0.0.1:%d/%s" % (SERVER["port"], path)


def _open_window(url, size):
    """Finestra pulita (senza schede ne' barra) con Chrome o Edge; se mancano, il browser
    predefinito. Icona della finestra e della barra = logo Plutonic (favicon)."""
    flags = ["--app=" + url, "--new-window", "--no-first-run", "--no-default-browser-check",
             "--window-size=%d,%d" % size, "--user-data-dir=" + os.path.join(WEB, "profilo_browser")]
    cands = []
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                cands += [os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                          os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")]
    elif sys.platform == "darwin":
        cands += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    else:
        cands += [shutil.which(n) for n in ("google-chrome", "chromium", "microsoft-edge")]
    for c in cands:
        if c and os.path.exists(c):
            try:
                subprocess.Popen([c] + flags, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=_NOWIN)
                return True
            except Exception:
                pass
    import webbrowser
    return webbrowser.open(url)


def on_close(ev=None):
    STATE["quit"] = True


def run_app(size, idle=None, quiet=()):
    """Avvia il server, apre la finestra ed esegue i comandi finche' la finestra e'
    aperta: poi si chiude da solo. 'idle' gira ogni 2 s quando non c'e' niente da fare;
    i comandi in 'quiet' (istantanei) non accendono l'indicatore di lavoro."""
    os.makedirs(WEB, exist_ok=True)
    port = start_server()
    print("%s: finestra su http://127.0.0.1:%d/" % (APP, port))
    _open_window(_url(), size)
    _bring_front(TITLES[0], SET.get("ontop", True))
    started = last_idle = time.time()
    while not STATE["quit"]:
        try:
            cmd, arg = CMDQ.get(timeout=0.25)
        except queue.Empty:
            cmd, arg = None, None
        if cmd in CMDS:
            STATE["busy"] = "" if cmd in quiet else cmd
            try:
                CMDS[cmd](arg)
            except Exception as e:      # mai finestre bloccate: l'errore va nel log
                import traceback
                set_log("ERRORE durante '%s':\n%s" % (cmd, traceback.format_exc()[-1800:]))
                set_status("Errore: %s" % e)
            finally:
                STATE["busy"] = ""
        elif time.time() - last_idle > 2.0:
            last_idle = time.time()
            if SET.get("ontop", True):
                _pin_windows(TITLES, True)   # anche le finestre appena aperte
            try:
                if idle:
                    idle()
            except Exception:
                pass
        last = STATE["pinged"] or started
        if time.time() - last > (25 if STATE["pinged"] else 180):
            break                        # nessuna finestra aperta da un po': fine
    time.sleep(1.0)                      # la finestra fa in tempo a vedere "chiuso"
    try:
        SERVER["srv"].shutdown()
    except Exception:
        pass


# --------------------------------------------------------------------------
# Gli strumenti (sorgenti incluse da build.py, compresse)
# --------------------------------------------------------------------------
TOOLS = [
    {
        "id": "nosilence",
        "name": "NoSilence",
        "tag": "togli i silenzi",
        "color": "linear-gradient(135deg, #ef4444, #f97316)",
        "desc": "Ascolta la voce e toglie le pause tra le parole: soglia, ritmo e margini regolabili con anteprima. Video e audio vengono tagliati insieme, in una timeline nuova.",
        "intro": "Toglie i silenzi tra le parole: dove la voce tace, NoSilence taglia audio E video insieme, senza toccare la timeline originale.",
        "steps": [
            "Apri la timeline in Resolve e scegli le tracce audio con la voce (e se vuoi solo un tratto).",
            "Premi Analizza: vedi la voce, la soglia del rumore e i silenzi che verranno tolti.",
            "Regola soglia (o «Trova da sola»), ritmo e margini guardando l'anteprima.",
            "Scegli cosa fare dei silenzi (rimuovi, taglia e lascia, muta…) e premi «Togli i silenzi»."
        ]
    },
    {
        "id": "plutonicamera",
        "name": "PlutoniCamera",
        "tag": "cambi camera automatici",
        "color": "linear-gradient(135deg, #0ea5e9, #6366f1)",
        "desc": "Più camere in sync (es. un'intervista): alterna gli angoli sulle pause, su chi parla e sui momenti di enfasi, con priorità e durata minima. Tocca solo il video.",
        "intro": "Monta da solo i cambi camera di un'intervista girata con più camere in sync: tu decidi le regole, PlutoniCamera alterna gli angoli. L'audio resta com'è.",
        "steps": [
            "Apri la timeline con le camere in sync, una per traccia video.",
            "Scegli le tracce camera, la loro priorità e (se c'è) il microfono di chi è inquadrato.",
            "Scegli quando cambiare (pause, chi parla, enfasi, tagli esistenti) e la durata minima.",
            "Premi «Monta i cambi»: i cambi arrivano su una traccia video nuova in cima, l'audio non si tocca."
        ]
    },
    {
        "id": "zoomtonic",
        "name": "ZoomTonic",
        "tag": "zoom dinamici",
        "color": "linear-gradient(135deg, #22c55e, #14b8a6)",
        "desc": "Zoom automatici sulle clip di una traccia video: su tagli, inizi di frase ed enfasi della voce, con ritmo, intensità, punto d'ancoraggio e stile (scatto, morbido, rapido).",
        "intro": "Aggiunge zoom dinamici alle clip di una traccia video, dove vuoi tu e come vuoi tu: solo il video cambia, l'audio resta com'è.",
        "steps": [
            "Apri la timeline e scegli la traccia video su cui mettere gli zoom.",
            "Scegli il ritmo, quando zoomare (tagli, inizio frase, enfasi) e quanto (min e max).",
            "Clicca sull'immagine il punto da tenere al centro e scegli gli stili di zoom.",
            "Premi «Applica gli zoom»: puoi toglierli in ogni momento con «Togli gli zoom»."
        ]
    },
    {
        "id": "beatonic",
        "name": "BeaTonic",
        "tag": "montaggio a tempo di musica",
        "color": "linear-gradient(135deg, #7c3aed, #c026d3)",
        "desc": "Clip e canzone dal Media Pool: BeaTonic trova scene e beat e ti propone quattro montaggi a tempo, da ritoccare nell'editor dei marker o montare subito.",
        "intro": "Monta in automatico le tue clip a tempo di musica: ogni stacco cade sul beat, senza ripetere lo stesso pezzo di video.",
        "steps": [
            "Nel Media Pool seleziona le clip video e la canzone.",
            "Scegli durata (o canzone intera), ritmo, formato e ordine. Se vuoi, adatta la canzone alla durata: resta la stessa, solo più corta o più lunga.",
            "Premi Analizza: trovi quattro montaggi già pronti con le tue impostazioni.",
            "Aprili nell'editor dei marker per ritoccare i tagli, oppure Monta: nasce la timeline."
        ]
    },
    {
        "id": "plutonicedit",
        "name": "PlutonicEdit",
        "tag": "sgrossatura di interviste",
        "color": "linear-gradient(135deg, #F7A541, #EE3A5B)",
        "desc": "Scrivi gli in/out dei pezzi da tenere (o prendili dalla playhead) e PlutonicEdit costruisce la timeline montata, multicam e audio compresi. L'originale non si tocca.",
        "intro": "Tiene solo i pezzi dell'intervista che ti servono e taglia il resto, in una timeline nuova: l'originale resta intatta.",
        "steps": [
            "Apri in Resolve la timeline dell'intervista (anche con più camere e audio separato).",
            "Scrivi in e out dei pezzi da tenere: ◎ li prende dalla playhead, oppure trascina un cut.json.",
            "Premi Monta: nasce una timeline con solo quei pezzi, tutte le tracce allineate e un marker per ogni capitolo."
        ]
    },
    {
        "id": "subfinder",
        "name": "SubFinder",
        "tag": "cerca nei sottotitoli",
        "color": "linear-gradient(135deg, #14b8a6, #3b82f6)",
        "desc": "Scrivi una parola e la playhead salta al sottotitolo che la contiene; con Invio e le frecce scorri tutti i punti in cui compare.",
        "intro": "Trova una parola nei sottotitoli della timeline e porta lì la playhead: il «trova» per chi monta interviste e parlato.",
        "steps": [
            "Apri in Resolve una timeline con una traccia sottotitoli.",
            "Scrivi la parola: la playhead salta al primo sottotitolo che la contiene.",
            "Invio o ↓ per il successivo, ↑ per il precedente, clic su una riga per andarci."
        ]
    }
]
_SRC = {
    "nosilence": (
        "eNrNvd1yG0m2LnbPp6hGbw2rWiAIgKREgSLnUBLVrX30wxHZrR5zGIwCUCBLBFAYFEBRrVHECV+cK4cvbIcd4XCEfeU4EccX"
        "vrMd+27vN5kn8CP4+9bKrMoqFPjT3RPHvfdQqKr8Xbly/efKWq228jY5iofRuBd5a95kOD+Px94kmnovwp/icS/23kdpMryK"
        "PP9DMr1MJyHK7XlHvWk8maX49eMsHsazz/iVtROsvAy9STidRV4/9g6H81kyjp/PZ3VvGHq9MA29fnQ+jL10Np2PovEsK9Nr"
        "rKwcJ/gUefjKxn6Jvdk09IYR20uGUccL014ynMkrfOlhNOG8Hyde2ouGs6iOl8kVOkgwYvR2lfSiFXwa9yMvTWazhC9TdhF6"
        "kdebRqE3H4feLB5Fw3gceW9/fPfTvpei49D76zyKAYlffonr3lXcjxLP9LUyC9kAxh2P0zgaRfwwZH2+C4feIJkl59NwNAo9"
        "f7iaTGPANMSAp1GKkcfjWTibhQEmexQNB2u9BC9Qud/xzmNMFs9ePPQOP88u+Gs8i6bjhJA0K7GD8U0xvcFgNInOGys1rOFK"
        "PJok05n3MU3G9vconF3Y30lqf2FW88g+pBdzLF/2NO9OpgBYmhVOP2c/Z9FoMsCSZM8XAF4/Hp9nLwDDlZXZ9HNnxcN/g2ky"
        "8i5ms0lDRjv1TLFnYRr9cHx8+D7CSNLZD+G4P4ymde/YtsePR1JlJbruRZOZ90pqHkynybTjVf73rYXWU2+j8fhX9e90m1VP"
        "k95lNCvWz8b5Jr5+NV6Rwr1hmKZVM/CLpd1eAgUT/+uH0SgZnylEU2/XO57OXVBOzQ7ENONxHAF3ZsROjBxoHwOjsU2B8qFX"
        "sUMtDN+Go0ghKE2ayZg9bhBLq2CHeWf9q2mh61151UilRDiZ+DVTpxasrOwfHqJALdv/QMdvvbXf7T809hLbIyUhsHTFf36B"
        "BYrWD/rnoBVjb5T0Q5ChcNWrYXS1updMJvNpxH3UnSafsITeZBr1owEAOEsCNMlVRQWCbQ6CF/dAVhLPrPWLg7fH79+xthLE"
        "unf07vU7bBBPkCbBHh1N5tiYDbT0PUmZgs4SQ+5j7FkMjG3rnkrywQ/mWj6oo714jK2d9YT2JvNkFdttHOn40zm6i3vDpEPa"
        "NbCQGGH5QUs4EvwCicqa8DCeKI3O51Hj912Hs9fvvn+HlU7SxgS0pfExicc+HqLxVTxNxo3zaObXgAwv9o/3sQS1GuZXezYM"
        "e5ej8DzueS+iND4f1+orlXu4VmI4bOFoPiGe8ufLeRonY3mpmM2fBt5Lm5wYvnI2TM6TxmR8DnQ9e/vuw6u3mEbzurndlP+8"
        "eMBJjbFHvF1g8nhW86JhGnlNoS3YcyDCpMsYGP69IGsh7T2Pw5Wzw9f3BYnldhzM8Q8Hbw7OXr56fVBuBQ2j7OwC/KUxu57V"
        "AkPpMIx+fBWniTCKZ1F4zLZWzo4Ojpe3gyE0hsknUKTAe+jVGuQT6P7DwbNycUvnOXT+7seo4w5aGgtWXr979++PUNmvpTMy"
        "Rc5uGHZlWcbgtEIZjo73jzmgLzUsQK2D+eMreOBsnvLpECCaJQ2+7M7Tz7YA9sQMv1+GWAI8TkA+oz5eNBvNryvP37z4E1oU"
        "Ntb4E//6gZeBRvYC9vTQ2Sp13Q3xTD7YTTLH/pRiVxQnVo4O3v908F6Gmk6v0NnbZCydE/306evKygooiDdMwv6ZrItviHhG"
        "qfnfp3h2AfITAfL54qKlKVYQpHXQKeDqDF0OGiT8ftDAaOOJH2QFptFsPh2jDPBzRmqyAOxA8dS+lpqG4h/IP9gznXJ7WWmd"
        "TxpeRWY+3AFVcwKGjMLLCLiQKj5F13E6O0sud8mqglvn/qly7oPGp2k8M73eMvQJOKwZ75kMOAV6AjFS/3cab7Z9uD1mI/IQ"
        "DBs1x72EDHy3Np8N1rYrJ8Ld1OjPRxMfrdS9QeAOZBpNQAKjyh6yd/eZPhjc2SdwDbA1fxbPhnbFIAcaPilyt8shQS7iLkil"
        "kAxsnSGktRn5nZ/y7wdtLWhQlHTEg97s8yRKc3lIn+1XjCH/Pgce6+cGxzYcNubgpRttrZzMx30UODlVeYnT6HX9CwBg6MhB"
        "YxSZN76PZjqe4+h69joan88uPvgXOUixF8YetjmKvkq15E+c3jBCqeK6dPNBUdSfRWdzULCkH51154MBiOEYa9EKCnVKA/jA"
        "UXbrXkVJDKTbuAqHc2EashKdBT7Uu20IjzaDhUoyhucUKim2yRB6da+qJMbQ0zGAeEC4SInRfk3X/uxDjMXnZGpBp5JDysI0"
        "gFBQkFwYG0IhcqgO6GA8Hxk08c18wEVf/vj2+fGfDw98iwuNZ+/eYbtljz98ePvCeXx9uP9+/03g97pgKc1gxelLhmJRHCS/"
        "iOIpJDpIYQMyjF1hDDnSH4M9R9QHBxn2RxmZPzp4c/j+wHux/9P+2+NXng9ZGezbCM+9IcS+C6pxVuiAUsZWj5Nej3oi9obb"
        "LquOsYMoKCbgH+D/q57fS9J4Vd5PoQJRPYV2Cq0PVCMKduzuwbgJTlFlsXuo5o3mY+xF9t6LR2BT42ho63EDr+rMV6lDzodQ"
        "rziiyTR0tmkutnyjYssCrW8uEsfFzX2XDX7rJlc8ObKb5xAjC6fn2iC2/jKU0Ee7Rc7wuvRULdqVdtny6vkTJO3ZaT7fYXie"
        "qhTYbLa8v+mPtvnRarrKpREA00mCTSYWi7qu97wbUu4ezJNeUiBjzbyfZKq0geusK1rigihwwY9LCXtBXkgmaL6bJEPfoVSv"
        "k/G5kIm1djPw/oApbAcy8g9HZwc/nx2/O3zz7ui4inokSkt9wVAPQ4Hsxk6WEIziArPHwkL6ay1ubOf/BcyLdAvWloF0ZfqX"
        "7jslnd5sDLHQiJTGHYl9Mkli1J2OYFL5hw7yTm21f92EAeLOP7RDMKxdr1UmB+O7SYhNS4i7U4g+Z7I6ipJKhz+F8Wy3BXk8"
        "p8L7ZCJhQUUFPofTSKx+SvKEfJEChsMSmfZVVVYTSE7gOIbpfOw72BiJJEFjU4N/RJ/hcHKZ7iKmbdAp8JSVOmXeXWAyZnKB"
        "y2ZEVFxcJAVRUYhnZ+kwiiZ+s9HWtcjsYw21Aflgz2DGu5hO3Vh8tAdl3JD6c/Fu+BkKa3Lp93Pw0gaGgr9gtWJlHTFtoZOI"
        "Nk0qAFDVCNLwKgR5qrksoq9aKFuE9ApAq+pGLOyf6OtT8g/IovYxn7XzEmDPymffHeVBNRL2WKi0a1SVoqYS2NHVqAJOahxX"
        "X8YktA0d6fvTwAxNJ6Ev615pbaRDU8GSR6eJrFxhzY9fHb8+OKoXKmerIErejTpGhe4gWt7dVAazzFkPokKwU38AJCRUjZhz"
        "d8UAbZ2pbu2PzIBF/z6xGjdBM3IKQycvl6SaboupVfPMWEj9asNpjqFq1swMZa324wYIRKMlZqtJSBO4569jcpSeMCAoH+vh"
        "JF7n7wh6bG7LEuTN9j+GdAaxKg3PIz+FvbzufRcGZQDYwgAoJFkt1oeZ1LD/XVoFIeyFBN66GD/wBVL4brvZdBpjxQabOIPh"
        "cwJ7T+SzVFBR4AJ7GlCpPQfmQCJYO0Y3NdPdXcqrZoMaIJU+zKY+hxsEN1YNIYCusQG4QtTOsgZj5DSqlWrllVK/9OmT2HZU"
        "75Yec9j1k7PvD44FeO7WUsQwRpjTIu3NVwHvpX0xJKWANTbrH2vBSTMnFYXdY3b/ROjDem2RzEprupyH+98fnP1w/OZ1Q3YW"
        "KI3ZV7SPQUdbv5iNhjuQzsMp0HrXfFxZYL+mswzpbu41U+phQpDifhCUB1DZCSgZ4Hi02Hgyp7WH304mp36lMgdFdozOYET3"
        "EzrMZvMJxcCyt8PvfhZfVzxJ8BGiAZjnajyimXVcLRM5E0PDWJY6h3PSOq0SVdKoc1sjDnTQzp0B49fWaYol8q4PwitowuMG"
        "/lTppw59pd2ZtLVbSUorRmctaqgEAfI8WlfT7+2zdNro0oypamnNIhosOTFJx2bT0cUNcfafTZPLaHwYT9TRUvewU8dRjyQH"
        "2mU0W3i734VUFPXlfQkAQtVKHWTUnzAojX1hb5UmQyITBcv2j53WVrNZAtJSvlNNfkFCDqFo/DoaQr0Joq5UbhjypVy/RDMD"
        "6inOSBcmTwkxY6gQ7qTFqVA+wYtxoFYkkUi6tS9fa0GjH7mgIbap3U57kzIrdwMLe//y9V6ksUScolntZmmh74ylRNl6o/5t"
        "lRWo7EXm9uVrcdFpYW/Au+XbkmwSuGKeIMbWXD61uJGMEvFr9lKhDuTHYmErnYnEfKa+OiubwWpPz2mFD9avZbJIjVaneibT"
        "BLZmo9oFe5Mcz1oygjMo8NEVXciVUr2Kp3QuNOaTPtkIarJ2XZSivJ3pWdjvQ+xIM6Js4Ki1T9QVcWoF1Pl06BOjdmuWeFrr"
        "Pp3enfX1XAB70F9/APn7gecXm8II0EAm8pLWGuHYR+uQTOJfFm3LkOXm9LTCdCxREilkEgRXjKNVrxtOYZ0SG7MaIL3Eo/mZ"
        "AQv0V/bgE607Lllp2XHLNrxXqMvoENd940XmhTSPpSEDySJGYLlQNpIrjdayc1JbWwPq79agIcp88DyOPq3pFGv6nKwN4CSY"
        "rUEty95gPCEMbmtmmGuYYe+y7GNEUW1ojWDafdCvP+gTxnyShmgaW6OItQY3hAyi4GeD643upWkCspScma5qgdIEQEqw8OS0"
        "bOfbLdv5aD7qQjQX7lr2PMLBxjiUl6B8KbfwTd/96+1HAQpV29vKNV+/e77/2jo2g2BBsOOQKqzhMi8YJk4KsGBhAOP7BIE5"
        "4vdV9OGv/Vxu52NPPjSi62jpSO1wF5p/E/emSZoMxJ1MvKxof5RG+KDtK+yFviIOpgESNAOwR7IE/XCK1XeWIZ9Zbd1pM13X"
        "SZkNQVP7uuFm6fqbsPfuqFig0pNdajGbh2yuqiaLJWp2Iu6K5OPVGKAGzCa9C3JGItRYZbVzGdpaL1sN+RXPRwIq28kaQWbB"
        "xdo9sdyxg47L4Xqi3tuVEY8cfAnBXQSZLDCpcSgS4UnvFPtJNjoVKJDnXafMi4Of3v74+vUdLMeoCum1qi4/RdPpr2tWPD1Y"
        "KxngrgYcBEsMSTmnuafQ5ZjyP0Vdl6SahvO3DQEaaKCl9WB1CCiBdhtd7dK1XTQCiP/9NItDWjFWOMoRvpK3GNxzVz3kKAxu"
        "6AeOJfDqKhazuLK1OuyA06hgGIz6JkAl1/n5EXR2tVhuVdoMEY44Czti90W8Ezw28z5NXeKgaXirHM2qxs4l5zCPtb3Uenho"
        "pe+t4qsx4aPSADZJ9crknQNfV2UicLbE1L/w/1EcSHXGGKIpuHuGq4zVwTZM1MM6DK+SaZLxHdfpLNS9wuksy7VbEmAMH6Ts"
        "W3uQdvL5w4xSxcyFlYP2qgRhRLEC+xbpIDAcXD+7lly1fIkSWG1ZM4IRRxlRnIUlaHZGMFeI7mpvpXxXQJ/OcvEc8iSQYnqO"
        "xkTWZP9skFsR9tOtBUFbgz0ORpPZ8pYUG/m3QHNGfS4uuinp42asEnZCVK/VnOKCCqod4M3t9InNn6DkqY+x3KxBqe5m9fhR"
        "GOfexe6QXscZvg5XI+qE8NuHdApS4lk0FpioS8TARl2EWFVof2rhqx28f/8OLtD+HDFp2AKrD9LVzl/GRiIUCGaNNMjgwtkZ"
        "Ru0HJ2stxEd1ToOgsm1jaqyJ+opBa4NRsfCAga/DCpAtwr+o0bj2+zUH//a8dqNZbO4m5HRQ4TYb8o02YikrS6YOZNcrHKrn"
        "Q6hUdDuy0MrTHy6xsPCLH/xadmChAUCUVW6wZbOd3e2xCGUA2G9vCbxKLch2AEaUYyzA6y6XMUK4TsE56b9znEIk5jbsMllV"
        "crdScqO04Fpa1qTLIQahuFXh/GB45RVUCSxIjRwiNdFQhTWw+g9DvE4blHywymP/bkb23zmm9djEnNdNADvCw6HHMCaeTp6I"
        "cQXw8gC98sD6uvdfJclI4v3qWVw9tAJoXb9zpOf7/eNX797uvz57ecggvy/tjcaTx486XnuT4ZLrXgsu8rrXfoK3HW+j6b7c"
        "fNx4stXueJvbzttFZN9C3c2O96hQt9V60tje7sB54Ly2cXd0+Z4NYHDE/wwSDhg9ByPPTAxcfG+jHLOwqxreauSlDa8LMkEV"
        "O3eaXJNRhz2JryvMuwEb+Sh1fY/YFfBk+QPsFa1K3yLYcqvS/iGtFkJczESAvf0zjd63rWcK37T2ovMX/faXbjw2P0UhqXvT"
        "2vPlH2v6VHNVxoLK9vLlm8OD711Tq/TagMUZW9JvuurhiS19Gtwo1i9QOEdepuP2pEddGFKOBO9C3uiFE8AiOgOvh4lJJKNf"
        "KcFXCdl1z8oR7ZIl0yxB7442PJ7JiMdGMDd1RbZYWVHAEPHcZTRL25tPpxA0zzCRjzDy+kXTjImmZ9zGoRZ4E45hnia+MuJL"
        "Kx/auqU27SEV2+jkI8Nxyh26/U0+Os0eZ9XF3PhRCbqZFPuZDc8uo8/+bFjl7bTGpQfp34zkMBuy8R/HMaSzV2Jr1zcMWbOb"
        "7NZAA7eKMKShcRPX8kFxy984qIwwaGtHauj0axZgL2HiiN7T4XPXYbU3GzYEYsDK6dksOZv1fHlAfEBOgGI6S8NrH8SL8vuU"
        "Jk4hRJbMGKO2+cD6QWGNag+a7X6n+EfgO/DW1/E39r7zNkAlAV/nzSOwxwf4a17inX16gAeLObMex60z8Gc9d+BQWlZ/+KHz"
        "5k3n6Kjz8iX0nsRb3VmFGLDnHl8C40vIZ6juzDKGRaShTY/qEYIP436uBIm1G7R41svobU6Kd0imOjXnTX3hTcO+MZbyTh4q"
        "QC/pROIBNhdWLBP8CwiC6JkRyEtdlsHnOlyrgeOatGxSwIafGEXpHJGpavzW5TYVfP9CFglGilFgf6X8hRYeZoyAcvclotQG"
        "SY7gDGjUc22FM2fGBpqvAa2s40TOniE0M5rKEiGgcZLro+Ju/FKTdhDDfgLyW5PG5OGrBatEfA0XJo3qGem/BKlTk5A2ljUU"
        "FA2RoklDzYCrHhAy+5HTuXwOSM18tmO8NxJPewfbj1o9PacpoRZsCWugzpnaPQVm02apnrD7rKtXeHoN/f3VWDotdHhyevu4"
        "k7ENRDHtpdLOwThEpHI/a+6+sr40u2AyoiuXLZ7aWN4vtRiLHDNGAHPFT5kyYfUgVTu1jAAmAHglJpEc8YjpD4RNU/aZAIMv"
        "Er5Jxl8L+E3csHEk4srEJOH/yFH4UE9/woSD2J9kGlJBnM1nMwkQy05bAmfDdXgS+ELiLBree/gBpowUQehGF8D2VBPOkDoE"
        "kes2s1U6ok4j9D1nQAfjvnnjYrjxXglyumhrZqTt1i1OYEtLH5b5aN91iSgvUFXTLKNn7fkekoN6ZalZ4paxo4MKkypJpSnf"
        "Piwf4bGBlieGqxjaAsBEjcihx57vEHe4Rtzxk37hZ0iWMqJ5nO1mo+l6T3e9cHnvr1X7Aj3CscCraBzTFpZM1DrGwZjObD2J"
        "nhd2/ts1FJxsuwIZTMwx3IO3P1Fg5wEj6AkVmmIeEB6ihDdKV85Y5/n+8x8O1ElrXF+km2cQfaMhrGjiVqtbG12dhpMzh22+"
        "NmNgwNozsuNSHwHXhbGM03CmjJOOZyXYRmC3yAxxi3xJ+1NekvW6EdhX0j9fZGvEetRWssksLFf+6QSFlVyNq3iXNA6+ZGFp"
        "GZkyD5iAmtBvTlFg7G4mIwObcOGSSV+cikvZSVGAo7RQ0hi0bVEbuFtk/4trLhU97kFjY0D6xZlgaNk6kVatzdwSCrcbrfW1"
        "tbimXlDpT12AIc+41Vr6W7qmJiuPAzm/1nqkXqo1KDQ3aij30nWqFZqb2re6DkFB4c+uZdvhKtPwE2CMk7vi6bib9GsLfkDN"
        "7aZ3l/++9UTb/+EX1dmXHjqAqDL5TBvoeJJ9ok93PGmQhJozMRj0SYdcCD8CyrdtzgriS1+D+Z7GbQiIsFbhyWdVmgDc4zEj"
        "ojpIG0Jt2UwojXwonCEalXR2Yf1oK/0rdGE/POmM0OeHUwim6QVsVj7kyA8Q4AjdxigK0SiwfbcVoGlvo/340XajWYwCIalt"
        "N7lzJjBKnLeaHCmWKh7NRz66g7UjWtsqCQBk5J0RDaInatdw5dV+99RdQPdYfBnOdJV/Lr9kQgA53T0qwF7KNuSvX7twwlxC"
        "XROEmqXLlqQAUnpJWRpHWBAISjdpNz4vBaOEUiL9FLrnHEuiY8XKlSRFOI848BOqQh86fizCpKxXxaKejXRRU8D9GoWuc4ii"
        "Ha7fh2WLyOWIT+1CoiFdSG648gqWKC6P1c5n1TKTiv0Zu6HoxBMlyiondMmDLrh+OYfrGDWAGgKcbKoa4KDQqvgJDMs5UdnJ"
        "Udmq2FQeL1El69hgLL9LYxfhw2IOnyDIFRvHV5WcwkjTJ/FM11cPsFYL10abIByMgC3WgHhm5DkYB/aAq/Qf67sjja6B+a2b"
        "+50v66aXSDQixtrIKOoFTYPGDwPjUsydeQs5zYB3/wFyclA28B70CU4jOXOxLuuOmOxs4tGEKqIO8g18geEhVABO1w2W5T7c"
        "ZVE95xdPYPKhWRz7j6EY3mEoUW6kUmjOGkTcA5DgumzlBqOVbBOYNrPRGJDVXahmJa/BPq5bRkBAtdDIhhExacUJPGVDyXza"
        "i6S5Y3Ud9HEMLh56s0wwFSTtiWVaT0rJEZA0Vss2UZUykRP2Ne01RUPXkeYdGEHeqIzrshiCpwCMI0UrVMW1Wi3Lsf2Hnn/d"
        "BDanBpuhoGLKa5i7eeEQs2bBbKP1qnZBkYZ9RKKYIv5xUIvBMU3K2DFH9BEYrAeCroDhGPWJvj5d1PycjxjclUta8MmQFnR7"
        "HnH2qc8/pmuDMXyzwOyNLmufuP5QIVJlO/zFCf0CO8530qCNPwvntIhdkDsmwz47c04CaH4dHu8xSXwY8Y9AXDrx6bUBriDz"
        "j/GiDxI66iXVxbBA5Ji7JyNSpDGphMv6Dv0m7cHkrgG7tSdbBUPRFYlDu7kw37XNpiHyYLCMx71K4h53CaCLBTdVv4NZv9UM"
        "IHIsvH7SDAogUxQh3NYei0DKfbPWajfkbBa6wJI1GxsbqOxrX2v6PiDdMFr0JIp6F2fC/mTl6ow7lKbOAELzQwoVzEQz5jSI"
        "ifpDOVAh8Qmx6hzGQwacwZaHnNIxx680+xGlXkSoIfHJfBWEQ3M1ScumT8T3BVBjYs2pJD1lZaWHfEhSNO0B1SG/ZisGYR5b"
        "jCclJZBNzqoRjEQVJ3Ag5g4oUGdB9FMsKUBQOmfPXVl4o23ku4h1P1bW1fqFM3F2lNZocoLBfiwFxJOaf7wh1jXOmzwPJ6A0"
        "FxrhkRMPC0+XatTL3xWOC4RFtnM/DwQk4k9FUMKwC0AzJQmDKaw6wDF9A758ioBSAAjDKw69WABKAv65YaZa3MJqWrAHnUzz"
        "oZmRYExsEAOR8eztKmgs/YDH9iJM4/QMQT0IXFOcZ+4inptqNbZyNH+TaI4woFw0HqBOR7L14Nh2TiY8f0Rey4AZOCNFCVdk"
        "N/lztrf+9f9kUrMeWxrmVIVHGRneYtASgsJWRjCZSwor8mkZxUyhEUBMsMhtiApCnWhrPqEslC2ZYQpXeVOs+FC5Lea9ts2j"
        "lDknQxsWziiYe+AcGXnscJUhomovrGWaux1A/2QY+JiPOCFZTF+Qjmz7Pjs7uYi5UPJzmJySz/kXbGWYGEQUwtWvpMHpKCPB"
        "j5oFk5tWWgY/7FBSXSmT01h5VEK7vWUILZL91G1cA2G91oqerFSbnEHfy8JeOhJqsisdcn9kL/iD5U/d1/r2oX3rxyYwgkDJ"
        "DE6srLhaEiFnGTGJg4UglYx6WffcLP19zGKSpM7a/1fou160cS1ITmeuy0HkLI8iixXeKPX6ce4Lirn053oOXvKIzJjhyuQT"
        "wSm0XJ8o6P1q4jKibu4svMUQobXiPgdbsHoRrWj5yqZ4gyua+zBzDVYL24dH7lGlm63vg8Kx/nwEVt0bcIwDIFBLJXYFsbve"
        "pTqW90+Rngqor6ZiaBbOqlQAn6kZV7Xsqrs6BW3vkuOBpCqrqEKr/WgyXNisjlD70QZTibHhfjyITJJEhovNNLrG1OwwLo6L"
        "X6wT9SS7Wc73dbKOpZF2h0Yviodmjtjdl9x30dqjXASaxFEPprIBdACoInXvRV1ldCpbIzlUmZ+FzjVdFLx++KKo607oZjc5"
        "oDKwOVi9Gs9WmWzDRW5zgollnr9+dYjgGwR5SSI2nMSFnAp77sDZIjEjGmwfOWQtCG5TAtNmrpUt6DoW3dmI4xhAnWWegcw9"
        "yWVf1JAUAbTjojs6VaUIa1FQEUl+L621Gc5J8SKO3HnAJSTN19Js4HiVDmivNd4XeabX06D3C2I2j/NQ4X+FfJzXKMHFrZ1d"
        "4tdl5o6UxXYoOAZwor3LEVs5ncwiLrKxEPDo+P3+26OX796/Ofv3B3/W5GSHoRh1j+Oh2IYZP/Wz/fFn++N7sA/+fp/MxAK7"
        "PzbnEPYR7JdMDymi/Fx6/nN1qP5hPOvxVG/tz6EcMXmJ5fjZ/pAOn4P8vI70FAJ/v4/PL7KHY4lMlJ/PmK50VN0Lvx8h9J7R"
        "dVk70UwPVNXekTUhK14WQJJMTEIBLgb3V58RkzPHusR0NBPqbOK6ID9JTLbSHn3MThJTJCmd4mieJ+lXU4kXlaQE1eRfO2w8"
        "xwi+Z7XUP9G+T+8Uc7fQHmw0Yq0y7WogjVJzc5atoJBfkn4VsWJBGZcy0u6iwqBjZUaOrJvLuhY+uTy9x9l8nDvK43dG0BPc"
        "TGtD4ZCN55IfSqKcs1idPDUa93bb0ZtQy1IHyimXEFdhgXPY4Q2twgns+Q/6gVizxhLScunwwctcp8nCdKynjAYvCRPK0Kcq"
        "IkeX5s7s3tbqs9UsA0M8vjw7B6ECLVMzW4au30/htM4EHqDocBidkzD7GjPx0Mr9YlYMJLGS43a2TCFDWeklP7Wp5kocEyRm"
        "SNeOZEITkwuElTIqSWO3GOakDDAIjV0uF2AIARG6FZyv5fGVBiWWwhBuFl2yhpwanKQ4MfVjsYKMD8cSZ+YonJ9POQmILC5y"
        "SGG7alOC+FJs2pMQJyHq+jlfu/exWS4yVCgYCFwxWZbhHEquYkmyBb/yOU9c9MPyCpscWYYYZSvY/VxcPtAHsvhPsrc5jnx+"
        "3c/uxHSm9M7nU0RlHhItPOMFjNJWuEfLjlYmlm50hJYlFVs5ZjQ3FFM6vEPMC4zkRyqrprro1o5dzF54nxPaeogn6s5jWOtI"
        "PblCcH+kSoqwpgi7PoONIN01eTc/DnepTDJKYIlP4riYNVvyVltb0SrbXi1FLWU7ry7BIJGTxNsEO2mcgng1bEbtqJxRWyPw"
        "BS/Cu0hlK8ZjhJM1J746Wb5kcVCM0OHBNpwkmlJkmU3/ZjJ/jsLpZcR3PsOsaMZGtgz5+DU4bRj/vYFZRw8eGalUGWeoJIhp"
        "e5hncQI26V3NE80Qrm9pIZ2q8iTtfRx2OL0ZbHgT6PRI0hFO+6BfhOKqQiUeu0K/L5nIE++fIeOZn6957GduwFoAJ/OIh0aD"
        "mCR4kjR2V9OQOXadEJsb4kpHpJIaVZrJteZTwYukCGY8SVdEMcOzFyLCTECZWvjrS8qYWDMpo+aIzLsk6gK9RppnrWgMuFK/"
        "oON+yttfcEHZyLbcBaXEMrxbX+F9+lp0d50WDCfaJfk6H8MSD3LEfg3IyfYXXS0XoQkDVO7cLEB+QdEQwYSiQrWEko1Ki92k"
        "gWAokqRKMo1qbn099pePDvQ9bFgkExJXCk3WbrRXWKfPPnJk/schLYj0rwx5Nj6DS7b99E1YkaNJRCXT7A2Y16KzwGismScj"
        "ixbU2vv9fgFTnMQVUdQ/kyiGkEb+NgFmRq+HZoK7DchBcxmQtnvLYEInndYSm9hVRaylaefIjanMtkC8sBFL34Mb+wvv2p/d"
        "Bsv6y74Hd9YWxqnF5Wp8NyzwTImiidDUDRYUZMGC/Gk25EPPLdmlDi3KSGTpY0FyLFVyJBCp2EC6B7+ody8vId5a/Q7KnNJv"
        "JfHSiCEdhPFQEllqQsBsHLD8Gm6XINN80S1JbljtEtetBL0AQQKI4Gguc5Grilhwi0uKXPXxSPtBQTYuxxVWysW8UiSzMX/h"
        "6L8iIecXx9psgC5hk0/xCgEATvoSyeVgDoMWMBR2os/WkSnmZPw5aeFsY3FAL1D3M13ChbdXE6H+NFZwcW+yVLXE71HAMU0k"
        "H1Sll7ToorzE4EsW95DFOOxinnnogwmHwEBPF0dpQHcykbYl5RLec31P2qenlPI+7yJ3fZe2O/hRQFeL4wonRS3BLF5xRnKM"
        "fzIz6WDMHl1ymlIbNJzzZtghbK0EEd04S0Lgfi2c8lE5QApzIJXnLgx5kjPjirydC3islIa+oXFqTWyzZqBWbMu0BDHku27p"
        "UgIooLKsxc1hd77IwblcrfuSnJaZwSjqTa3CNR3G5bldTTq3R/ZB3kYEd8eI6MUAJHEJI79GGi7CWGxldPEQzQDZJSUakwTX"
        "iZwx14+oF1UHZnNBuxIZtKETpGzCSI35UTyaUW9Rt6pSuITwJzO1mEgm0/5xkkklJ9p+Vaq0W7WvvOUCTSrhF0osSdAtxH3B"
        "a30j4t04S4BEAkUxIHTK+H83NCh/9YLmfwb2/9pJax8vFr6NaDwEXmtXpxXqKhA/804q7rRO7dAqyGiC7KO6VXzR+q+UipzV"
        "1QhwpTSQxP50MQHcHQJbJQt4pnyZ+19U01u5z6TrzkhP62UimxktxOCOjrRwxfFxsYffBdO1ZGaPPxXTP185RvtTx0KPwWv3"
        "2Y6sgPby7bNs87DF06pjMwWMAIqfV35VQvgwW96RLu9ITG2nvxI5Cyfmi5w4X4EqSn9pgJiDaBGBp8Rv1VmwvX2jCZB/XFOk"
        "Co2ItceINhUOFttIRIwRfafcyGc20jWNPM3FLfF8L21QBsWAgAkzMptAgUXPT7BsKFIVP7O6LpNd8z5X1KxAtjXX+8QxfVcw"
        "PP8GzMUT23vo6SAvg7tvHI18qCLNDtQpEreX5GyQhh2/liY4xFigCRkiogZOtcHETPBhLq2LMwvMOPr/1V7jZvjHbDVrIlYl"
        "rWQmLgsomZipBroKATMbIadWPYSlcBSIWFPrc/bgo8MT09lpdUb4u027cuoMEBANZcGOUlZgFC3HxeoqJpqvD4XZLJRRrbAo"
        "MbjdUtrInEYZdI2t807nMTMDxBupJKdqpXl6d//M+M1Pcv8a4GiaPdV0s4U3ZOktOQz3a5Od2MPfBo18zeBj5q8x028l+YiR"
        "iUcMWeFtUwxd92vUXY3bQW7uwJVsMaMXeYBahC5CTX6Y+Ovgd4rVGYafmdx05fD1/p9/ONh/oXdORX/lBVfM4hBHw769CWvW"
        "k19f87Rdtrov5YoxEcXwa1vSuTnS5hNCZDYO7K0ybBv/hKuljIu5K3foWILz9APLDg67WYHemrwvmfFP8740auVLZuTRwiJL"
        "kRn9dde+OxHgnKpxQWa9K38VreUHDybbE5izJLsUS19Vk4TerjmK4JggJQGsOVFccWrdSZ4GYTThEff8vKvcb7AE6jDHz8f5"
        "8vgmGfpBH+7D+8E6u6Cj16kCY/HE1cDNN2FzSzCLemDDqPwajPgSe9Cbz8q731Z+ByYj1bTw3f32w5KFV8BrcgMEv3s6nSxJ"
        "zu/b8OH+8wPJgCNsfJbIvbXmZlpRfofz8TljUWMKjzgOmwVjZ18T+QjKd67RSXLXjxyZ9Y0lsdYLhyN6o3CicZtGvMaG/G3r"
        "3y2T6hIpF1OqZabklvnKv622/M1K9sAMkZ3VFt3Yyptrbtc1uN0U5UWT58zBLSVNc/K3qX8f25LAs64ppgVa2uCG/N1Esa8r"
        "b969ONDImymS4eotjtTeJWMkbszkv1TkgUdIyGWuBkwYAeReq1e310J0PD01qeJVarMY6Cnu/IpA2emWZib6y2IkrlCkF29t"
        "Y5sR+TVej8oCGSwllaWEaMsVg4RqLY/JlncECir2z7rySGDLY6iPW3lfuIdUWs8nj4GP5bJDsBl5gfdAkImtihJDc0afhF4T"
        "jgkA8/tU6wDW++cCrKyowDW7MpFJjjqStsSF1fLcDxzHpQXgV56k1lQR4vBsShjXVVbNvOpaDlXoa5hd6xifF5jVQtppc62F"
        "Yygs3nWyspgD356b1wnx7gh40cr3fpivcmiynOKj73xmLDCoz3XQiNM+Agig7zhnx5QeKmLVi7Zx+VaKkGDPl85dI5dOoqTL"
        "BY6Ur3Kx5YWpMkQOgwyWdMZ+bFqVk852s3D2zYSBs29fkF4Cy/EHVAHDsUhudzYpgH2tqC5fsg+K7+JUaC/NteubfWCL4YXF"
        "b2kNO4XB/EHnxlsgqgBcmDd1Tk6PWuhFXDc5vwTqi/G7PuMETbL9PKnLsgT7+QU5E832LiEx6cwXyk9ZEfrAPGUoXvlaHKlg"
        "rsXR36UWhRpIi0IWS9Xlq6muv0vVlXQEik2WfHyUuz9rFZtgnNrWzINtjtsuL16+PjOXahD+z/NcpaSw9xQCQaisFEeE3yVt"
        "oNeB/yIVqqHYuil3lxOooFKq3Af3dG7rK3iX4dLAvkBucoYyBEtjZMvjczNQ6UjzPFjinNjNT8Zm4y4m7pGJ5aE5BihF2sRs"
        "c2M0CrMPLRYYRf7xxEz81EQWeHJvoVP7JooHpSrGr7xiZcuSW+sE2V2MEdQFahbG86//+UH6r//SoWZkonKkdkNTx7NdIWGn"
        "9ZumUEyE5AQOSmbLO6GUn69AMSeY3gXFfsn6nO3oIG8WPwh+VEq/5txZcpK3Ui/C1DwqI7BPQsqzkpjmqbNtkMJt+PmXci5l"
        "JkLmXZCz0IlySnvRUIPYbKyQvIEkaI8+ShxR6YC2gKswxRsUMEn5evd9suPqD4XsHhXNavoSUZhxBdEVpKeOJnkWR1Oo02XQ"
        "hzFv4VQWY8FMNebh7fzF5i9kAsNgyQAKC1IxjqNeRDkcQnOEIEFRMwsH4vthPphyF+oSR1YRcdznyYvQZwZXfF3sFS+LLfE8"
        "rOzAm47zG2frqFOkYzK6xAIKYpNkCnMjiwowOHVO2peP+MonCHCWqoH97uLxRIQ5ozaj4K6csAt3OazdbgVlG5ZIIfbPrm6i"
        "YKWIXApa4HGJUFDnVRqC6GLgr3ckd9Z5Q3voVAyfcFOKDiQnSXCFuqR7KmbiqiE9it4HweO1OFzi5UqXhociWcUYS487jNVi"
        "z1d9HiZVNUvtOP6CQCF0q0BZi1kLAZbR7AyGNSfvgcCSMm9G2woric0PKQ6mohlPN0+j8ySbrqR0nY0SvbHyX//zsWiP2VT+"
        "9V8aNZeM4ET1Ig0xZ6nN8Wm5wHzx6DTf3nB2Ghgtk6CELjf96bJaY4J8o7xfJKiWrAWFNkrlFJgXU+FFpTPheflgufBRxeXN"
        "nJXEhMKP+s9kRfPuLODsetlwlrR4wKWca7GcZDFlehGmVwS+8ycS9WkixVT+Ff6TMoiAZQwbelCu75Q3oxJ/tXua+2jx2DYm"
        "SNU7qjq1Tde9MSM8tChdl9PYMfMuAt9mzBU+zk9dpRL9sXiM/MjAS35ZFcB5UsnfrNCE+UfCAgSPTowicLr0ALMpEpaKuGmk"
        "cj1FT6PLuVHHvXaJt5ct5wQr8y1MuuYMa348FzXh4QkLgUXsQk5ASFYFZmzRE82dhUwu2Uln9pK/YNc3XWeEktkJcR3o6ZJk"
        "eMlYNdrFbXxciIH09OqcjBJ0SrkeJZQ3FD6QxjCI/BeRBH4zyXCGVlW+ZLuUMCCToS4nuXX9HWa/ukatGUzlWgJhrrwJlWc+"
        "MoyM3bO638khuCAL2JZIgQH8Fk7+Oz4iRUJQQlF3G+dTUFmhELDLghXAf25Px2Yc4d/+k0S+J1liDAy9K/EzOZf0fF7oJ0Qv"
        "MLJ3TmXXqJ4X12qG8c5a90mJqHH/1DlNMIKjj+ZZCZFEoelO6jwPy2CXWCvcHBYsiZpQFt8vC7odnifD7QahuQ2D5DrMjRhK"
        "BgzkizaYJsbD8tzqMnLRigumRXNP4rdy+scmHtFgfF9ceqSn6x7KJkE5nVQ+N3RSl5HkhwSkP96wbi2Y9rhA7Z3qCXJuUcC5"
        "a8ydeXblr4U7PZ2OdLYKxRXH3c5DQS27DHx+atz9S6e9snwi3d99HhrLCYxb0m2X2OjMKrkqMhS5bdfYiE4Lu1OjvZMrHjrJ"
        "rhHODBu7tH3ocCRX+VV1maFTxqQjMOletaia4UQhLySffoiDqLnFdUHOe0N7dIF6muvPFM/+/h/+95obUG81DHviZvlpGz+D"
        "t5rF5eANIOGuhLEmuxO7KTFgdlynWvmQqWQqh0vGdOx3UH26ES+942q56cEMiZ3IDTdItnbJ7ErYuItb263A26NEjwqprJxc"
        "5yZUodaZKfdSPpt0X5pSRbtplWPQbaIZNhzQLCk6HZ9sZoc9+3hqU9GEmivZQLpDqy1Ui8x7wReWKZOJwlnMn7jvBcZbHn8N"
        "su1I3wKAH5POxCX3o66xbd20QxmeR3F4QiipfT3hsp8WVS45xBm6BhqrDj0ASuE0J1yMeqbzwQPoXS/07H5OfXk7i/f3//jf"
        "4Z/Gg/Qv47+MSwrX6/xMnVXhwKpieszptK1UpvIoe6s8mWRFhGauSRlcWRPMCMrvKxBZ6QQzuuIwRbE2qTdkN30pBuZWcJcm"
        "bQFBTruz1OBvHDXGZ2xbYIAANwgx31gErBGqlOd+USV8qRBXMArsypDKbVR6r3DBSvVFbubskFzR0pvQq+Lezq2n7nmfd6d8"
        "vzedNLxQp1O8XqeEg3I/U6d4WxMbnTLYAHYxOreMFxsvrBtefULqIMrNC6WmRSq1BVR23LWyo/G9cdhiWs9vrNBTeL6anQL6"
        "j3hHsuxHudJUfVFKzDqZl8oZhPqocklRXFVWXMw8Vq5UWZvK/c+ZlHjbpW7WH+akbTKpe548sXKjRJrmYuLp168rvBjK0BUL"
        "mlx657BVYNbX5kHs4OLENEYBvqBWYd7wZz5cd6mc8BB6WRPbCH/Vs3W3d799XfnTj6/EBevnjdh6wNDs1m2yMSggT7/pJ3K7"
        "ucfrtvdWnvIfrArvuUfDfIEW8A+MfmF2Gbe5TxevZ/FsGO1lLPbpur5YecpoMCD/EM0gnhkySH+3hks9ax4sCYNdc2F0odyE"
        "UXxyi7ItxGvSUtyTBosIUvDovYVAnbQBcbNYF0ljcdnlRRTdqe56L03bfxyEo3j4efcVTFfTzieka/h3uAZnB7cl78AqsPMY"
        "/0P22z+YUu9hu7p8CCabPHw3juzbI+L+w++ROCVKL7UNp/4f+nHKNdhlYlSOV0a5t9KZJmDLXxDQMMWlOI8m1zv4yURe5uHr"
        "ynf42k2ueQkpsxHhN5OvruEVv3KJIAMm/c8opnYE+HB3qPasXURMPNFh1oAHLGtKEQp4uTm5Xm81NrcQMjT119b4FiKAyIsd"
        "++4cb3hr2LnsCPu6y9dfVxrd88E12mPaR4kQgXHjOurvUKeNZjKKX9ZixkvCN9/a8SQPGEaOtOJYhg6NzFF184NrdEAJEl7A"
        "Tx24PPuIdWCXK+vfOaEfMAFPJJnN0fGPL169gwwEjwP2wVU04z9dOS4L5fgqpsXOqffdusCiQbf0WjoTjfwLNpxCAcxb8IBb"
        "5QjWvsj78RV+I/ctzqqszXmUDcLoGszi8YCrdaGVsMi41WhyvaR2XkU6kq2hFYFZyGl2h4q22hDAW4PnNRrxVW8W3jTqUr9d"
        "YNC3zbAZttr2xQDrg8wdcThcY+IPXqPoP2lyQFvyF4JT8wFWsPkAB5bPu6Hfam/Wt7br7Y3H9cbGtvrMxhBu6OyBiexBgT2X"
        "W94uttxCs17e8pN2fQMtt1r1Rrt9z5Z1zI9sy1toGLdM2aYfP6k/btbb7Sd1CbdZaFmhMSB4cIDpyaBL2FLcA15+G248GfSa"
        "stiggHjR2+xuDfp8AdollfqP+q1BU1tBokQUkm7bW1t1+z9E0GwFuorMslL1XT5Djaj8umUGie9rF5Ulnkj97mxc+fWx/Vpd"
        "u9U27Xcx+BaACHtS3L+hm377lnLbdsAXYZ8buYl0nbL4+CPFm3X+H4KXtMHhHKSHf31SJ1NZbucEen+73d3qDR7tZK8ElyWD"
        "wDRHgtbGVj86r3vfPu5thDw8+W2v2X7U35AOcPW0bWwwMBsC9+1mo9vGuNqbdnAumm9a2MsGrOr4SVP7RcN1ix9ELL5qht1B"
        "LzDYknC/9ZFgxoDFb3qg9Lh3L+vX2QToFx1/XUL3Xu8/O4K9hWk568IXGLEW0ZCMpN5TeiFnJrnnSJTbZSQQN3ikhgCSC2F5"
        "diqp4eG8i0uKvSPq4jdRKUMRNzOKKBzTI8f03mmQAw6S4+60mwnjZkYY71bfpY/NImm8xwCEQr7ceNl8+XhnKX38tr/d246Q"
        "aLuB+RWJCXgqcBfYJLfbbZuldchL86C52dp2ycvms83NrW2HvDxrttqPDlzy0t5sNTdeuuTl25fPXm6+fJnTE2fQQkEEx3Ny"
        "8e3L1sH2y/2MQNjPhh58i8aaj5/nFKDd2Mr2tjNm2fXtqi92HxGb+b9moZrsbWH5xV19cLCxv/Xsll1tN5eOkT8e729ttrzN"
        "Le4vbaK8w03fpU2+gYFtFAZ387bGdZima+kx683bkq51oQpbW+f4tby9GoCzleSWjsWrrNYBosL3p2Ke+41J8rs0Ntsi6EBQ"
        "kUm7OvpzSP1zg0i6QZJaGIBKYMuoy9t3x8cHLMQ8LiJDOaQk1CQ9CLuXQ6nnsC2IF/PzGJnPl9EZbaogaYnU7BmpWfblrTLQ"
        "70ld2r+OulQIX/elMM1ejn3VNObxI9K+jW1XnmluW3mmvfm43nq0Vcf/N7Yo0OhbMA7wrCctYarexlYmWT1+VG9t1yFugdFv"
        "B8qZXLL1eKsoXS3dCJCpHrdeisz2bavf7G48Mnuhvd98trkv2oYrTQ1gcVFKY8ld70l3oz9wyJ3uLZfcDdr9nuXQrjTVrG+T"
        "NzYet393QcqBZ6t9oxz1aFGOysHe2r5BinL6aG/fTYhqLcpQmyLmlmQoogB5zmb2obTkZQmruShh/SZavNHMabH3qEAdDQ3O"
        "+lEU2ilJX01H9nIAeqvklZPo8oi2bh5RtTDWFM27cpMFRbqu5EzU4E4nHIBuCW3jkW2ZZ6224yjHoNi8aBEEFxQIX9e2qJVP"
        "VUXXh64khBThxerum+0HHGyuJa/B63YeLUKhDDbgF/GqJJtgzasNYUtW+c6tlgbJa+khCXA9N9u0YzhsCZFk4DDCr/wtKgQB"
        "DMI0k/7sP2qj18ApvaZG644Bjazbp6h7Gc/WRmF6uQwYzuiw6Ly3iOQNVpH711lZsDrwAucZDLllk0IDxxnAgI2hB9aQYYSJ"
        "I3jofLym+WE84n803fHUwLNJwCCwoi92nVamfYjhB9bHtU9xHzeAgMuRB+zk5h2JwyHj/pYojD4zbKGk6ZlqWgjXcNCmZWwr"
        "ivLGfDOly7EhvjNrFdJSGZcMiKwzGm1sMmy3BO6QqLLfmI0auIvloAbTWUA2ia5nbuXCa2OEclZkR5Yrt2iBhrtzgOcGUyjY"
        "roTZYHychkHHloi0i1MCuyA3R3N8xV0sa4cK8pJ7PV1cWFnD4hLKk7HPEa3mWPInT57I2wUwpYLpWjozffXbgdMnhkOZUVEo"
        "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"),
    "plutonicamera": (
        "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"),
    "zoomtonic": (
        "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"
        "kEec8l/j5bP7p+9f7B810Za2s/L/AZJL8bM="),
    "beatonic": (
        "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"
        "UxVOLmVomwO3GvKULCYCKtvJJkFmwcXaA9aWDkp21f+PuHfpbuvK0gTn/BUwFAriWiAEgqQekKhIWqLCqtIrRNrOTJrJBYIA"
        "CQsEYACkJDtVK0c16lFXr+ph16pBr+5VPe7uWjmL+CfxC/on9Pftvc/r3guQtB1ZirAEXNx77nnss89+frsLR+dJ3urWza4j"
        "agZT4FuRRIhofEd5xBJz4dW4FHiU5sQyUyN+gsH0lzV7tfkxYvv+wLqhWCyzes4DoYLIoJgbW8PhakMmDeyTR8b+i/2Xu3ti"
        "vXYBaVxOj3ABlLhXik2biew5B1MfqtzZc/wckNvOHulskf40Aj3aYYTK4IP5sFc4fcTvoPR+lwRKDDliaQzk1IFhdKgvha1T"
        "Si59p62Fw8GGLSYnnQgiCtp3PymQ9v3vF1IfnF8b7Ntw2CB73mgZzWqFAXBbr2t0j2vwER4NI/KkBnHR+GNvrv0hzqaqDN/V"
        "zrLEgSCEftF4MdM7PXJdjtaPQ6fUjXJ0gQWAdHqklcprI4GJTJ7JdeA79vKYBWYKd5IJezjdiqxECUO+qgv3NouEK3146iIq"
        "pAuAYi27k7te+5Ao37r2R4DgPJXBlGnhfmEs2i+e4/zOuWjsoj6WkUnNxoM99/yb10/3/+Htbs3RQuOrN2+wt/3Xr797/Sz6"
        "+vLtzrudV1mte5z5SiD2LumKI3GomimJgwsxfLxPj+e2eDYD0e8DLK1XifeORMeo73Fv99Xbd7uVZzvf7rzef0FXG/1lVmOM"
        "4TxdANPjPsOwRS0itro/ZtCR7I24XT46Erj5igQHoKbiKkM6Z4NVC2OzgAofZuGKWki/OZ1sj7unQ0fCxQh7UXg57Bx1qZK+"
        "6usqVVZ15HiDYU6zRxPIjmGbBrHli7zYYtPaXCkw/eLmvs4Gv3KTK53suc3zFj2DPqANYusvIgn96rbIES7nvl0H/GjJ4+Hb"
        "Bb4GC4GTf5sfASG6jopq8qFlH5DxGVkHrKC91rNiDMWgrut9cdyhpA4k8u44YWPNRHyUheQ664qme5E3nPHHhYw9Ob7HNH8g"
        "jGxYizjVS9gXhU2swYxe+T2G8EDPlu/2jnb//mj/zdtXsOuUcY+x8tKaUCh1XqqjeMkChpEuMN+YLCSzUh0kv/5fprnIt0To"
        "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"),
    "plutonicedit": (
        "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"
        "5f8HEl/tzA=="),
    "subfinder": (
        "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"
        "kG9sNjv40A0ftckSgxiRerY5VE55oJaCZpX0dW/sxIw/l/kX+7bQF5wrGVjeX/HamSkBN7aEHZFmiNDTqJI6h6BG4a0yqgqR"
        "J0GNki2PRlpCtCqzjsOMyK3b2rIWUQvrpTGX5H2yaM9UaLb84VIAiVfA3N0v6gduV/xAWvUUOgWd0NhAazcn8lV821p334TY"
        "XJmi5bI8EfCR2eeNkkLDpcNHRqyJVw14qqfIWscXNMY7XjV1UV4Hv1b74UIDjbsUNDp4tJN77Bzvr32VJsGnLwWoejoSYMag"
        "+Xmt1/swd1n8hE3zOpVdvI9m2AbLlAvE9UK3udVvmil3URUr6JVt+Nwj/KzAxaYySuVqS3hykZHaMSjGHGJvGAcsSlVPJYA/"
        "wUviFmk/vxWOhNjmMgusbFmM1tkBf3Boka9iBcpIcrn08AbDLKbjye6oOCUuWktv0tKnEOejqvmwUa9zlmwQ3i4KyxaIk5bH"
        "YRWOpKLDzXKMUEcvzLKRQbXbJW1WU7riOmmbGJohzYV9S16qZTLTnZdlohVa/7w/yJfLtikHhTym2+W8Qc16ia+qgItnFWZZ"
        "pQowopl/cefQI43U+FXE+sXKWUUu1IXyK5dItxxb1GIZefULNnNXLSqa7WxX4pEdsU7qvNT/rLVGGsEigXAgWilFSv/u0Vmt"
        "CFT/XhbkaMwTzO9AbHWm/GrvMu/ssqJctus5fYX5s+wY5nSZz018aU4Vx3gDOr4JAaJdsxQt/LN5jDYzbFA0IUDBt+ef4cOX"
        "ZqPsfxeBXfr4hr8Au1lC0gZs4vWUo/h59RVryVGaKZshX7PfvhhXvtfo1hqdv9rwu0l+RNmdxccmK+A26+LK8kU5Eiw+U1Ub"
        "1KOviBjr5JdKMhTWFZv6n9fZ1FDfLZaKr/g/bwFVGlhJd8vVta8HvHqzO68NmMKOM4KMzj3sUK8vs5tjtFt511lZRX2G1FAN"
        "kmRYwfZLa0kh7Wpleuci4+sk+godq/yynm5pyTuoMfy3N7XhLzrxTkqQXIBC1tevzlrabKhCoT6/wnj7ISWhxDiH1Xhwv//9"
        "osxeVK8SITMbUH6IQpvEbjoq4vF4XX0w9nhdfYTHX3PxrvB7tvEhk807rbfoyZ7e3h+lcUidLkz5avb+43U8Up/0gZHUO9qC"
        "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"),
}

_SET_FILE = os.path.join(_PL, "plutonicut_casa.json")   # (plutonicut.json era del vecchio strumento)
SET = {"look": load_theme(), "ontop": True, "tool": "home", "seen": []}
TITLES = ("PlutoniCut", "BeaTonic · Marker")   # finestre da tenere davanti
MODS = {}                                    # id -> strumento caricato (il suo spazio di nomi)
ERRS = {}                                    # id -> errore di caricamento


def _apply_settings(d, save=True):
    """Impostazioni della casa; aspetto e 'sempre davanti' valgono per tutti gli strumenti."""
    before = (SET["look"], SET.get("ontop", True))
    _apply_look(d)
    if d.get("tool") in ["home"] + [t["id"] for t in TOOLS]:
        SET["tool"] = d["tool"]
    if isinstance(d.get("seen"), list):          # schede iniziali da non mostrare piu'
        SET["seen"] = [x for x in d["seen"] if x in [t["id"] for t in TOOLS]]
    if (SET["look"], SET["ontop"]) != before:
        for ns in MODS.values():
            try:
                ns["_apply_settings"]({"look": SET["look"], "ontop": SET["ontop"]})
            except Exception:
                pass
    if save:
        _save_settings()


def _load_tool(t):
    """Carica uno strumento nel suo spazio di nomi (come se fosse lanciato da solo, ma senza
    aprire la sua finestra) e avvia il suo piccolo server: la casa lo mostra al suo interno."""
    src = zlib.decompress(base64.b64decode(_SRC[t["id"]])).decode("utf-8").rstrip()
    if not src.endswith("main()"):
        raise RuntimeError("sorgente inattesa")
    ns = {"__name__": "plutonic_" + t["id"], "resolve": resolve}
    exec(compile(src[:-len("main()")], "<%s>" % t["name"], "exec"), ns)
    ns["setup"]()
    ns["_apply_settings"]({"look": SET["look"], "ontop": SET["ontop"]})
    ns["start_server"]()
    return ns


def _run(ns, cmd, arg, quiet):
    """Esegue un comando di uno strumento (uno alla volta: l'API di Resolve e' una sola)."""
    st = ns["STATE"]
    st["busy"] = "" if cmd in quiet else cmd
    try:
        ns["CMDS"][cmd](arg)
    except Exception as e:              # mai finestre bloccate: l'errore va nel log
        ns["set_log"]("ERRORE durante '%s':\n%s" % (cmd, traceback.format_exc()[-1800:]))
        ns["set_status"]("Errore: %s" % e)
    finally:
        st["busy"] = ""


def _state():
    tools = []
    for t in TOOLS:
        ns = MODS.get(t["id"])
        st = ns["STATE"] if ns else {}
        tools.append(dict(t, port=ns["SERVER"]["port"] if ns else None, busy=st.get("busy", ""),
                          status=st.get("status", ""), error=ERRS.get(t["id"], "")))
    return {"set": SET, "tools": tools, "version": VERSION, "status": STATE["status"],
            "busy": STATE["busy"], "quit": STATE["quit"], "log": STATE["log"]}


GETS = {}
CMDS = {"quit": on_close}

PAGE_HTML = r"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<title>PlutoniCut</title>
<link rel="icon" id="fav" href="/logo">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Rubik+Mono+One&family=Space+Grotesk:wght@500;600;700&display=swap">
<style>
:root { --r: 16px; --gap: 16px; }
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; }
body { font: 14px/1.45 var(--font); color: var(--fg); background: var(--bg); }
.bgfx { position: fixed; inset: 0; z-index: -1; pointer-events: none; background: var(--bgfx); overflow: hidden; }

/* ---------- aspetto STUDIO: scuro, vetro, bagliori viola ---------- */
body.look-studio {
  --font: "Inter", "Segoe UI", system-ui, sans-serif; --hfont: 700 12px "Inter", "Segoe UI", sans-serif;
  --titlefont: 800 30px "Inter", "Segoe UI", sans-serif; --titlels: -.02em; --ctafont: "Inter", "Segoe UI", sans-serif;
  --bg: #0a0a12;
  --bgfx: radial-gradient(900px 500px at 0% -10%, rgba(124,58,237,.38), transparent 60%),
          radial-gradient(800px 500px at 110% 0%, rgba(192,38,211,.22), transparent 60%),
          radial-gradient(900px 600px at 50% 120%, rgba(79,70,229,.25), transparent 60%);
  --fg: #ece9fb; --muted: #a39fc0; --head: #c4b5fd; --logfg: #d6d1f0;
  --card: rgba(255,255,255,.045); --tile: rgba(255,255,255,.04); --seg: rgba(255,255,255,.05);
  --seg-h: rgba(255,255,255,.09); --btn: rgba(255,255,255,.07); --btn-h: rgba(255,255,255,.12);
  --bd: 1px solid rgba(255,255,255,.09); --bd2: 1px solid rgba(255,255,255,.08);
  --shadow: 0 20px 50px rgba(0,0,0,.35); --blur: blur(14px);
  --accent: #8b5cf6; --accent-bg: linear-gradient(135deg, #7c3aed, #c026d3); --onaccent: #fff;
  --onshadow: 0 8px 24px rgba(124,58,237,.45);
  --titlebg: linear-gradient(90deg, #fff, #c4b5fd 60%, #f0abfc); --logofx: drop-shadow(0 6px 18px rgba(192,38,211,.45));
}
/* ---------- aspetto LABS: carta, bordi pieni, ombre nette, tramonto ---------- */
body.look-labs {
  --r: 10px;
  --font: "Inter", "Public Sans", "Segoe UI", sans-serif; --hfont: 400 12px "Rubik Mono One", "Impact", sans-serif;
  --titlefont: 400 30px "Rubik Mono One", "Impact", sans-serif; --titlels: 0; --ctafont: "Rubik Mono One", "Impact", sans-serif;
  --bg: #F3F0F7; --bgfx: radial-gradient(#d8c8ea 1.2px, transparent 1.4px) 0 0 / 18px 18px;
  --fg: #0E0418; --muted: #4B4458; --head: #B0126E; --logfg: #24103F;
  --card: #FBF4FF; --tile: #F3F0F7; --seg: #fff; --seg-h: #F1E8FA; --btn: #fff; --btn-h: #F4F07C;
  --bd: 2.5px solid #0E0418; --bd2: 2px solid #0E0418; --shadow: 6px 6px 0 #0E0418; --blur: none;
  --accent: #EE3A5B; --accent-bg: linear-gradient(90deg, #F4F07C, #F7A541 45%, #EE3A5B); --onaccent: #0E0418;
  --onshadow: 3px 3px 0 #0E0418;
  --titlebg: linear-gradient(180deg, #F7A541, #EE3A5B 55%, #B0126E); --logofx: none;
}
body.look-labs .btn { box-shadow: 3px 3px 0 #0E0418; }
body.look-labs .btn:active, body.look-labs .seg button:active { transform: translate(3px, 3px); box-shadow: none; }
/* ---------- aspetto NOTTE: notte viola, tramonto all'orizzonte, griglia synth ---------- */
body.look-notte {
  --font: "Space Grotesk", "Inter", "Segoe UI", sans-serif; --hfont: 400 12px "Rubik Mono One", "Impact", sans-serif;
  --titlefont: 400 32px "Rubik Mono One", "Impact", sans-serif; --titlels: .02em; --ctafont: "Rubik Mono One", "Impact", sans-serif;
  --bg: #0c0418;
  --bgfx: radial-gradient(760px 380px at 50% 108%, rgba(247,165,65,.55), rgba(238,58,91,.35) 35%, rgba(176,18,110,.18) 60%, transparent 75%),
          linear-gradient(180deg, #12071F 0%, #1d0b36 55%, #2A0B4A 100%);
  --fg: #fbefff; --muted: #c9b3df; --head: #F7A541; --logfg: #f2dcff;
  --card: rgba(20,8,38,.72); --tile: rgba(255,255,255,.04); --seg: rgba(255,255,255,.05);
  --seg-h: rgba(247,165,65,.12); --btn: rgba(255,255,255,.06); --btn-h: rgba(238,58,91,.18);
  --bd: 1px solid rgba(247,165,65,.28); --bd2: 1px solid rgba(255,255,255,.1);
  --shadow: 0 24px 60px rgba(0,0,0,.5), 0 0 40px rgba(176,18,110,.18); --blur: blur(10px);
  --accent: #EE3A5B; --accent-bg: linear-gradient(90deg, #F4F07C, #F7A541 30%, #EE3A5B 65%, #B0126E);
  --onaccent: #12071F; --onshadow: 0 0 24px rgba(238,58,91,.5);
  --titlebg: linear-gradient(180deg, #F4F07C, #F7A541 35%, #EE3A5B 65%, #B0126E);
  --logofx: drop-shadow(0 0 16px rgba(247,165,65,.55));
}
body.look-notte .bgfx::after {
  content: ""; position: absolute; left: -50%; right: -50%; bottom: 0; height: 42%;
  background-image: linear-gradient(rgba(238,58,91,.28) 1px, transparent 1px),
                    linear-gradient(90deg, rgba(238,58,91,.28) 1px, transparent 1px);
  background-size: 64px 42px; transform: perspective(520px) rotateX(62deg); transform-origin: bottom;
  -webkit-mask-image: linear-gradient(transparent, #000 75%); mask-image: linear-gradient(transparent, #000 75%);
}

/* ---------- struttura ---------- */
.top { display: flex; align-items: center; gap: 14px; padding: 18px 24px 6px; max-width: 1280px; margin: 0 auto; }
#logo { height: 48px; width: auto; filter: var(--logofx); }
.brand .name { font: var(--titlefont); letter-spacing: var(--titlels); background: var(--titlebg);
  -webkit-background-clip: text; background-clip: text; color: transparent; line-height: 1.05; }
.brand .tag { color: var(--muted); font-size: 12.5px; letter-spacing: .04em; }
.spacer { flex: 1; }
.looks { display: flex; gap: 4px; padding: 4px; border-radius: 999px; background: var(--seg); border: var(--bd2); }
.looks span { align-self: center; padding: 0 6px 0 8px; font-size: 11px; color: var(--muted); }
.looks button { all: unset; cursor: pointer; padding: 6px 12px; border-radius: 999px; font-weight: 700; font-size: 12px; color: var(--muted); }
.looks button.on { background: var(--accent-bg); color: var(--onaccent); }
.pin { all: unset; cursor: pointer; padding: 7px 13px; border-radius: 999px; font-weight: 700; font-size: 12px;
  color: var(--muted); background: var(--seg); border: var(--bd2); white-space: nowrap; }
.pin.on { background: var(--accent-bg); color: var(--onaccent); }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: var(--gap); padding: 14px 24px 24px; max-width: 1280px; margin: 0 auto; }
.card { background: var(--card); border: var(--bd); border-radius: var(--r); padding: 16px 18px; box-shadow: var(--shadow);
  backdrop-filter: var(--blur); -webkit-backdrop-filter: var(--blur); display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.wide { grid-column: 1 / -1; }
h2 { margin: 0 0 2px; font: var(--hfont); letter-spacing: .12em; text-transform: uppercase; color: var(--head);
  display: flex; align-items: center; gap: 10px; }
h2 .n { display: inline-grid; place-items: center; width: 24px; height: 24px; border-radius: 50%;
  background: var(--accent-bg); color: var(--onaccent); font-size: 12px; letter-spacing: 0; }
label { font-size: 12px; color: var(--muted); font-weight: 600; letter-spacing: .03em; }
.tiles { display: grid; grid-template-columns: 1fr 1.7fr; gap: 10px; }
.tile { background: var(--tile); border: var(--bd2); border-radius: calc(var(--r) - 4px); padding: 10px 12px; min-width: 0; }
.tile .k { font-size: 11px; text-transform: uppercase; letter-spacing: .12em; color: var(--muted); }
.tile .v { font-size: 30px; font-weight: 800; line-height: 1.15; }
.tile .v.song { font-size: 15px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin: 6px 0 2px; }
.tile .sub { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.seg { display: flex; flex-wrap: wrap; gap: 6px; }
.seg button { all: unset; cursor: pointer; flex: 1 1 0; min-width: 84px; text-align: center; padding: 8px 10px;
  border-radius: calc(var(--r) - 6px); background: var(--seg); border: var(--bd2); transition: background .15s, transform .1s; }
.seg button b { display: block; font-weight: 700; font-size: 13px; }
.seg button small { display: block; font-size: 11px; color: var(--muted); }
.seg button:hover { background: var(--seg-h); }
.seg button.on { background: var(--accent-bg); color: var(--onaccent); box-shadow: var(--onshadow); }
.seg button.on small { color: inherit; opacity: .8; }
.switch { all: unset; cursor: pointer; width: 54px; height: 32px; border-radius: 999px; background: var(--seg); border: var(--bd2); position: relative; display: block; }
.switch i { position: absolute; top: 4px; left: 4px; width: 22px; height: 22px; border-radius: 50%; background: var(--muted); transition: .2s; }
.switch.on { background: var(--accent-bg); }
.switch.on i { left: 26px; background: var(--onaccent); }
.btn { all: unset; cursor: pointer; text-align: center; padding: 11px 16px; border-radius: calc(var(--r) - 4px); font-weight: 700;
  background: var(--btn); border: var(--bd2); transition: background .15s, transform .1s; }
.btn:hover { background: var(--btn-h); }
.btn.primary, .btn.cta { background: var(--accent-bg); color: var(--onaccent); box-shadow: var(--onshadow); }
.btn.cta { font-family: var(--ctafont); font-size: 24px; padding: 24px; letter-spacing: .04em; }
.btn.ghost { padding: 6px 12px; font-size: 12px; }
.btn[disabled] { opacity: .45; pointer-events: none; }
.btn.working { position: relative; overflow: hidden; opacity: 1 !important; }
.btn.working::after { content: ""; position: absolute; inset: 0; background: linear-gradient(90deg, transparent, rgba(255,255,255,.4), transparent); animation: sh 1.1s infinite; }
@keyframes sh { from { transform: translateX(-100%); } to { transform: translateX(100%); } }
.hint { margin: -4px 0 4px; font-size: 12px; color: var(--muted); }
.link { all: unset; cursor: pointer; margin-top: 4px; font-size: 12px; font-weight: 700; color: var(--head); }
.link:hover { text-decoration: underline; }
.link[hidden] { display: none; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; min-height: 28px; }
.chip { padding: 4px 10px; border-radius: 999px; background: var(--tile); border: var(--bd2); font-size: 12px; color: var(--muted); }
.chip b { font-size: 14px; color: var(--fg); }
.go { justify-content: center; }
.status { display: flex; align-items: center; gap: 10px; font-weight: 600; }
.dot { width: 10px; height: 10px; border-radius: 50%; background: #22c55e; box-shadow: 0 0 0 4px rgba(34,197,94,.18); flex: none; }
body.busy .dot { background: var(--accent); box-shadow: 0 0 0 4px rgba(238,58,91,.2); animation: pulse 1s infinite; }
@keyframes pulse { 50% { opacity: .35; } }
pre.log { margin: 0; max-height: 240px; overflow: auto; white-space: pre-wrap; font: 12.5px/1.55 ui-monospace, Consolas, monospace;
  color: var(--logfg); background: var(--tile); border: var(--bd2); border-radius: calc(var(--r) - 6px); padding: 12px 14px; }
.overlay { position: fixed; inset: 0; display: grid; place-items: center; background: rgba(0,0,0,.6); z-index: 9; }
.overlay[hidden] { display: none; }
.overlay .card { max-width: 520px; }
@media (max-width: 760px) { .grid { grid-template-columns: 1fr; } }
html.embed .top, html.embed #bQuit { display: none !important; }
html.embed .grid { padding-top: 18px; }

html, body { height: 100%; }
body { display: grid; grid-template-columns: 252px 1fr; overflow: hidden; }
.side { display: flex; flex-direction: column; gap: 4px; padding: 18px 12px 14px; min-height: 0;
  background: var(--card); border-right: var(--bd); backdrop-filter: var(--blur); -webkit-backdrop-filter: var(--blur); }
.brandbox { display: flex; align-items: center; gap: 10px; padding: 0 6px 14px; }
.brandbox img { height: 40px; width: auto; filter: var(--logofx); }
.brandbox .name { font: var(--titlefont); font-size: 18px; letter-spacing: var(--titlels); background: var(--titlebg);
  -webkit-background-clip: text; background-clip: text; color: transparent; line-height: 1; }
.brandbox .tag { font-size: 11px; color: var(--muted); margin-top: 3px; }
.navlbl { font: var(--hfont); font-size: 10.5px; letter-spacing: .14em; text-transform: uppercase; color: var(--head);
  padding: 14px 10px 6px; }
.nav { all: unset; cursor: pointer; display: grid; grid-template-columns: 38px 1fr; gap: 10px; align-items: center;
  padding: 8px 10px; border-radius: calc(var(--r) - 4px); border: 1px solid transparent; transition: background .15s; }
.nav:hover { background: var(--seg-h); }
.nav.on { background: var(--accent-bg); color: var(--onaccent); box-shadow: var(--onshadow); }
body.look-labs .nav.on { border: var(--bd2); }
.nav b { display: block; font-size: 14px; font-weight: 700; }
.nav small { display: block; font-size: 11.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.nav.on small { color: inherit; opacity: .8; }
.nav .txt { min-width: 0; }
.ico { width: 38px; height: 38px; border-radius: 11px; display: grid; place-items: center; color: #fff; position: relative;
  box-shadow: inset 0 0 0 1px rgba(255,255,255,.18); }
body.look-labs .ico { box-shadow: 2px 2px 0 #0E0418; border: 2px solid #0E0418; }
.ico svg { width: 21px; height: 21px; }
.ico.home { background: var(--seg); color: var(--fg); box-shadow: none; border: var(--bd2); }
.nav.on .ico.home { background: rgba(255,255,255,.2); color: inherit; }
.ico i { position: absolute; right: -3px; top: -3px; width: 11px; height: 11px; border-radius: 50%; border: 2px solid var(--bg);
  background: var(--accent); display: none; }
.busy .ico i { display: block; animation: pulse 1s infinite; }
.err .ico i { display: block; background: #ef4444; animation: none; }
.sidefoot { margin-top: auto; display: flex; flex-direction: column; gap: 8px; padding: 12px 4px 0; border-top: var(--bd2); }
.sidefoot .looks { justify-content: space-between; }
.sidefoot .looks span { display: none; }
.sidefoot .looks button { flex: 1; text-align: center; padding: 6px 4px; }
.pin { width: 100%; text-align: center; box-sizing: border-box; }
.ver { font-size: 10.5px; color: var(--muted); text-align: center; }
.main { position: relative; min-width: 0; min-height: 0; }
.view { position: absolute; inset: 0; display: none; }
.view.on { display: block; }
iframe.view { width: 100%; height: 100%; border: 0; background: transparent; }
#home { overflow: auto; padding: 34px 38px 40px; }
.hero h1 { margin: 0; font: var(--titlefont); font-size: 38px; letter-spacing: var(--titlels); background: var(--titlebg);
  -webkit-background-clip: text; background-clip: text; color: transparent; line-height: 1.1; }
.hero p { margin: 8px 0 0; color: var(--muted); font-size: 15px; max-width: 640px; }
.cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 16px; margin-top: 28px; }
.tcard { background: var(--card); border: var(--bd); border-radius: var(--r); padding: 20px; box-shadow: var(--shadow);
  display: flex; flex-direction: column; gap: 12px; backdrop-filter: var(--blur); -webkit-backdrop-filter: var(--blur);
  cursor: pointer; transition: transform .15s; min-width: 0; }
.tcard:hover { transform: translateY(-3px); }
.tcard .top2 { display: flex; align-items: center; gap: 14px; }
.tcard .ico { width: 54px; height: 54px; border-radius: 15px; }
.tcard .ico svg { width: 28px; height: 28px; }
.tcard h3 { margin: 0; font: var(--titlefont); font-size: 22px; letter-spacing: var(--titlels); line-height: 1.1; }
.tcard .tg { font-size: 12.5px; color: var(--head); font-weight: 700; margin-top: 3px; }
.tcard p { margin: 0; color: var(--muted); font-size: 13.5px; line-height: 1.5; flex: 1; }
.tcard .st { font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 7px; min-height: 1.4em; }
.tcard .st .d { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; flex: none; }
.tcard.busy .st .d { background: var(--accent); animation: pulse 1s infinite; }
.tcard.err .st .d { background: #ef4444; }
.tcard .go { align-self: flex-start; }
.tcard.soon { border-style: dashed; box-shadow: none; cursor: default; opacity: .8; }
.tcard.soon:hover { transform: none; }
.tcard.soon .ico { background: var(--seg); color: var(--muted); border: var(--bd2); box-shadow: none; }
.tips { margin-top: 26px; display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }
.tip { font-size: 13px; color: var(--muted); padding: 12px 14px; border: var(--bd2); border-radius: calc(var(--r) - 6px); background: var(--tile); }
.tip b { color: var(--fg); }
pre.err { white-space: pre-wrap; font-size: 11px; max-height: 120px; overflow: auto; color: #ef4444; margin: 0; }
@keyframes pulse { 50% { opacity: .35; } }
.intro { position: absolute; inset: 0; z-index: 5; display: grid; place-items: center; padding: 24px;
  background: color-mix(in srgb, var(--bg) 78%, transparent); backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px); }
.intro[hidden] { display: none; }
.icard { width: min(560px, 100%); background: var(--card); border: var(--bd); border-radius: var(--r); box-shadow: var(--shadow);
  padding: 26px 28px; display: flex; flex-direction: column; gap: 14px; backdrop-filter: var(--blur); }
body.look-labs .icard, body.look-studio .icard { background: var(--bg); }
.icard .top2 { display: flex; align-items: center; gap: 14px; }
.icard .ico { width: 58px; height: 58px; border-radius: 16px; }
.icard .ico svg { width: 30px; height: 30px; }
.icard h2 { margin: 0; font: var(--titlefont); font-size: 28px; letter-spacing: var(--titlels); line-height: 1.05; background: var(--titlebg);
  -webkit-background-clip: text; background-clip: text; color: transparent; text-transform: none; }
.icard .tg { font-size: 13px; color: var(--head); font-weight: 700; margin-top: 4px; }
.icard .what { margin: 0; font-size: 15px; line-height: 1.55; }
.icard ol { margin: 0; padding: 0; list-style: none; counter-reset: s; display: flex; flex-direction: column; gap: 9px; }
.icard li { counter-increment: s; display: grid; grid-template-columns: 26px 1fr; gap: 10px; font-size: 13.5px; color: var(--muted); line-height: 1.45; }
.icard li::before { content: counter(s); width: 24px; height: 24px; border-radius: 50%; display: grid; place-items: center;
  background: var(--accent-bg); color: var(--onaccent); font-weight: 800; font-size: 12px; }
.icard .row2 { display: flex; align-items: center; gap: 12px; margin-top: 4px; }
.icard .row2 label { display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted); cursor: pointer; margin-right: auto; }
.infob { display: none; margin: 10px 4px 0; }
.infob.on { display: block; }
@media (max-width: 800px) { body { grid-template-columns: 76px 1fr; } .nav { grid-template-columns: 38px; } .nav .txt, .brandbox div,
  .navlbl, .sidefoot .looks span, .ver { display: none; } .looks { flex-direction: column; } }
</style>
</head>
<body class="look-studio" data-look="studio">
<div class="bgfx"></div>
<aside class="side">
  <div class="brandbox"><img src="/logo" alt=""><div><div class="name">PlutoniCut</div><div class="tag">strumenti Plutonic per Resolve</div></div></div>
  <button class="nav" data-id="home"><span class="ico home"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 11l9-7 9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/></svg></span>
    <span class="txt"><b>Home</b><small>tutti gli strumenti</small></span></button>
  <div class="navlbl">Strumenti</div>
  <div id="navTools"></div>
  <button class="btn ghost infob" id="bInfo" title="Rivedi la scheda iniziale di questo strumento">ⓘ Come si usa</button>
  <div class="sidefoot">
    <div class="looks" title="Aspetto di tutti gli strumenti"><span>Aspetto</span>
      <button data-look="studio">Studio</button><button data-look="labs">Labs</button><button data-look="notte">Notte</button></div>
    <button class="pin" id="pin" title="Tiene PlutoniCut davanti a Resolve anche quando clicchi nel Media Pool o nella timeline">📌 Sempre davanti</button>
    <button class="btn ghost" id="bQuit" title="Chiude PlutoniCut e tutti gli strumenti">Chiudi PlutoniCut</button>
    <div class="ver" id="ver"></div>
    <span id="status" hidden></span><pre id="log" hidden></pre>
  </div>
</aside>
<main class="main" id="main">
  <div class="intro" id="intro" hidden><div class="icard">
    <div class="top2" id="iTop"></div>
    <p class="what" id="iWhat"></p>
    <ol id="iSteps"></ol>
    <div class="row2"><label><input type="checkbox" id="iSkip"> Non mostrarla più</label>
      <button class="btn primary" id="iGo">Inizia →</button></div>
  </div></div>
  <section class="view on" id="home">
    <div class="hero"><h1>I tuoi strumenti</h1>
      <p>Tutti gli strumenti Plutonic in un'unica finestra. Scegline uno a sinistra o qui sotto: passando
        dall'uno all'altro ognuno resta esattamente com'era.</p></div>
    <div class="cards" id="cards"></div>
    <div class="tips">
      <div class="tip"><b>📌 Sempre davanti</b> — PlutoniCut resta sopra Resolve anche quando lavori nel Media Pool o in timeline.</div>
      <div class="tip"><b>Un solo aspetto</b> — Studio, Labs o Notte vale per tutti gli strumenti, editor dei marker compreso.</div>
      <div class="tip"><b>Nuovi strumenti</b> — arriveranno qui, nello stesso posto: basta aggiornare PlutoniCut.</div>
    </div>
  </section>
</main>
<div id="off" class="overlay" hidden><div class="card"><h2>PlutoniCut è chiuso</h2>
  <p>Per riaprirlo, in DaVinci Resolve: <b>Workspace ▸ Scripts ▸ Utility ▸ PlutoniCut</b>.</p></div></div>
<script>
"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
let ST = null, inited = false, lastLog = null, fails = 0, lastLocal = 0;
const post = (p, d) => fetch(p, {method: "POST", body: JSON.stringify(d)}).catch(() => {});
const full = () => Object.assign({look: document.body.dataset.look, ontop: $("pin").classList.contains("on")}, collect());
function push(extra) { lastLocal = Date.now(); post("/api/set", Object.assign(full(), extra || {})); }
function cmd(c, arg, quiet) {
  if (ST && ST.busy && !quiet) return;
  lastLocal = Date.now();
  post("/api/cmd", {cmd: c, arg: arg, set: full()});
  if (ST && !quiet) { ST.busy = c; renderCommon(); render(); }
}
function setLook(l) {
  document.body.className = "look-" + l;
  document.body.dataset.look = l;
  for (const b of document.querySelectorAll(".looks button")) b.classList.toggle("on", b.dataset.look === l);
}
function favicon() {                          // logo Plutonic quadrato: icona della finestra e della barra
  const im = new Image();
  im.onload = () => {
    const c = document.createElement("canvas"), g = c.getContext("2d");
    c.width = c.height = 128;
    const s = Math.min(128 / im.width, 128 / im.height);
    g.drawImage(im, (128 - im.width * s) / 2, (128 - im.height * s) / 2, im.width * s, im.height * s);
    $("fav").href = c.toDataURL("image/png");
  };
  im.src = "/logo";
}
function renderCommon() {
  if (ST.log !== lastLog) { const L = $("log"); L.textContent = ST.log; L.scrollTop = 0; lastLog = ST.log; }
  $("status").textContent = ST.busy ? (BUSY[ST.busy] || "Lavoro…") : ST.status;
  document.body.classList.toggle("busy", !!ST.busy);
  for (const [c, id] of Object.entries(BTN)) {
    $(id).disabled = !!ST.busy && c !== ST.busy;
    $(id).classList.toggle("working", ST.busy === c);
  }
}
async function poll() {
  try {
    const r = await fetch("/api/state", {cache: "no-store"});
    ST = await r.json();
    fails = 0; $("off").hidden = true;
    if (!inited) { inited = true; setLook(ST.set.look || "studio"); $("pin").classList.toggle("on", ST.set.ontop !== false); init(); }
    renderCommon();
    render();
    if (ST.quit) { $("off").hidden = false; setTimeout(() => window.close(), 400); return; }
  } catch (e) { if (++fails > 3) $("off").hidden = false; }
  setTimeout(poll, ST && ST.busy ? 300 : 600);
}
for (const b of document.querySelectorAll(".looks button")) b.onclick = () => { setLook(b.dataset.look); push(); };
// Dentro PlutoniCut (la casa degli strumenti): niente intestazione propria, l'aspetto arriva dalla casa
if (new URLSearchParams(location.search).has("embed")) document.documentElement.classList.add("embed");
window.addEventListener("message", e => { if (e.data && e.data.look) setLook(e.data.look); });
$("pin").onclick = () => { $("pin").classList.toggle("on"); push(); };
function start() {
  for (const [c, id] of Object.entries(BTN)) if (!$(id).onclick) $(id).onclick = () => cmd(c);
  favicon();
  poll();
}


const BUSY = {quit: "Chiudo…"};
const BTN = {quit: "bQuit"};
const ICONS = {
  beatonic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M3 10v4M7 6v12M11 9v6M15 4v16M19 8v8"/></svg>',
  plutonicedit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4L8.1 15.9M14.5 14.5L20 20M8.1 8.1L12 12"/></svg>',
  subfinder: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L21 21M7.5 9h6M7.5 12h4"/></svg>',
  nosilence: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M3 12h2M7 8v8M11 5v14M15 12h6"/><path d="M15.5 9.5l5 5M20.5 9.5l-5 5"/></svg>',
  plutonicamera: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="7" width="13" height="10" rx="2"/><path d="M15 10.5l6-3.5v10l-6-3.5"/><path d="M6 4h4M8 2v4"/></svg>',
  zoomtonic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/><rect x="9" y="9" width="6" height="6" rx="1"/></svg>',
  soon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>'};
const collect = () => ({tool: cur});
let cur = "home", frames = {}, built = false;
const icon = (t, cls) => "<span class='ico " + (cls || "") + "' style='background:" + t.color + "'>" + (ICONS[t.id] || ICONS.soon) + "<i></i></span>";

function build() {                            // elenco a sinistra e schede della Home
  built = true;
  $("navTools").innerHTML = ST.tools.map(t => "<button class='nav' data-id='" + t.id + "'>" + icon(t) +
    "<span class='txt'><b>" + esc(t.name) + "</b><small data-st='" + t.id + "'>" + esc(t.tag) + "</small></span></button>").join("");
  $("cards").innerHTML = ST.tools.map(t => "<div class='tcard' data-id='" + t.id + "'><div class='top2'>" + icon(t) +
    "<div><h3>" + esc(t.name) + "</h3><div class='tg'>" + esc(t.tag) + "</div></div></div><p>" + esc(t.desc) + "</p>" +
    "<div class='st'><span class='d'></span><span data-cst='" + t.id + "'></span></div>" +
    (t.error ? "<pre class='err'>" + esc(t.error) + "</pre>" : "") +
    "<button class='btn primary go'>Apri " + esc(t.name) + " →</button></div>").join("") +
    "<div class='tcard soon'><div class='top2'>" + icon({id: "soon", color: ""}) + "<div><h3>Prossimamente</h3>" +
    "<div class='tg'>nuovi strumenti</div></div></div><p>Qui arriveranno i prossimi strumenti e le nuove funzioni Plutonic, " +
    "tutti nello stesso posto.</p></div>";
  for (const el of document.querySelectorAll(".nav[data-id], .tcard[data-id]")) el.onclick = () => open(el.dataset.id);
}
function open(id) {
  const t = ST.tools.find(x => x.id === id);
  if (id !== "home" && (!t || !t.port)) id = "home";
  cur = id;
  for (const el of document.querySelectorAll(".nav")) el.classList.toggle("on", el.dataset.id === id);
  if (id !== "home" && !frames[id]) {          // ogni strumento si carica la prima volta che lo apri
    const f = document.createElement("iframe");
    f.className = "view"; f.src = "http://127.0.0.1:" + t.port + "/?embed=1"; f.title = t.name;
    f.onload = () => f.contentWindow.postMessage({look: document.body.dataset.look}, "*");
    $("main").appendChild(f); frames[id] = f;
  }
  for (const el of document.querySelectorAll(".view")) el.classList.remove("on");
  $("bInfo").classList.toggle("on", id !== "home");
  if (id !== "home" && !shown.has(id) && !(ST.set.seen || []).includes(id)) showIntro(t); else $("intro").hidden = true;
  (id === "home" ? $("home") : frames[id]).classList.add("on");
  document.title = "PlutoniCut";            // (titolo fisso: serve al "sempre davanti")
  push();
}
let shown = new Set();
function showIntro(t) {                       // scheda iniziale: cosa fa lo strumento, in poche righe
  shown.add(t.id);
  $("iTop").innerHTML = icon(t) + "<div><h2>" + esc(t.name) + "</h2><div class='tg'>" + esc(t.tag) + "</div></div>";
  $("iWhat").textContent = t.intro;
  $("iSteps").innerHTML = t.steps.map(x => "<li><span>" + esc(x) + "</span></li>").join("");
  $("iSkip").checked = (ST.set.seen || []).includes(t.id);
  $("intro").hidden = false;
  $("iGo").focus();
}
$("iGo").onclick = () => {
  const seen = new Set(ST.set.seen || []);
  if ($("iSkip").checked) seen.add(cur); else seen.delete(cur);
  ST.set.seen = [...seen];
  push({seen: ST.set.seen});
  $("intro").hidden = true;
};
$("bInfo").onclick = () => { const t = ST.tools.find(x => x.id === cur); if (t) showIntro(t); };
document.addEventListener("keydown", e => { if (e.key === "Escape" && !$("intro").hidden) $("iGo").click(); });
function init() {
  build();
  open(ST.set.tool || "home");
}
function render() {
  $("ver").textContent = "PlutoniCut " + ST.version;
  for (const t of ST.tools) {
    const busy = !!t.busy, txt = t.error ? "non si è caricato" : (busy ? "al lavoro…" : (t.status || "pronto"));
    for (const el of document.querySelectorAll("[data-id='" + t.id + "']")) {
      el.classList.toggle("busy", busy); el.classList.toggle("err", !!t.error);
    }
    const s = document.querySelector("[data-st='" + t.id + "']");
    if (s) s.textContent = busy || t.error ? txt : t.tag;
    const c = document.querySelector("[data-cst='" + t.id + "']");
    if (c) c.textContent = txt;
  }
}
// l'aspetto scelto qui vale anche dentro gli strumenti
for (const b of document.querySelectorAll(".looks button")) b.addEventListener("click", () => {
  for (const f of Object.values(frames)) try { f.contentWindow.postMessage({look: b.dataset.look}, "*"); } catch (e) {}
});
start();
</script>
</body>
</html>
"""


def main():
    if not os.path.exists(_SET_FILE):            # la prima volta: l'aspetto che usavi in BeaTonic
        try:
            with open(os.path.join(_PL, "beatonic.json"), encoding="utf-8") as f:
                _apply_look({"look": json.load(f).get("look")})
        except Exception:
            pass
    _load_settings()
    for t in TOOLS:
        try:
            MODS[t["id"]] = _load_tool(t)
        except Exception:
            ERRS[t["id"]] = traceback.format_exc()[-1500:]
    set_status("Pronto: %d strumenti." % len(MODS))
    os.makedirs(WEB, exist_ok=True)
    port = start_server()
    print("PlutoniCut: finestra su http://127.0.0.1:%d/" % port)
    _open_window(_url(), (1360, 900))
    _bring_front(TITLES[0], SET["ontop"])
    started = last_idle = time.time()
    while not STATE["quit"]:
        did = False
        try:                                    # comandi della casa (es. Chiudi)
            cmd, arg = CMDQ.get_nowait()
            if cmd in CMDS:
                CMDS[cmd](arg)
            did = True
        except queue.Empty:
            pass
        for t in TOOLS:                         # comandi degli strumenti, uno per giro
            ns = MODS.get(t["id"])
            if not ns:
                continue
            try:
                cmd, arg = ns["CMDQ"].get_nowait()
            except queue.Empty:
                continue
            did = True
            if cmd == "quit":                   # dentro la casa si chiude solo la casa
                continue
            if cmd in ns["CMDS"]:
                _run(ns, cmd, arg, ns.get("QUIET", ()))
        if time.time() - last_idle > 2.0:
            last_idle = time.time()
            if SET["ontop"]:
                _pin_windows(TITLES, True)       # sempre davanti, anche le finestre nuove
            for ns in MODS.values():
                if "_idle" in ns:
                    try:
                        ns["_idle"]()            # es. un'altra timeline aperta in Resolve
                    except Exception:
                        pass
        pings = [STATE["pinged"]] + [ns["STATE"]["pinged"] for ns in MODS.values()]
        last = max(pings) or started
        if time.time() - last > (25 if max(pings) else 180):
            break                                # nessuna finestra aperta da un po': fine
        if not did:
            time.sleep(0.04)
    time.sleep(1.0)                              # la finestra fa in tempo a vedere "chiuso"
    for ns in list(MODS.values()) + [globals()]:
        try:
            ns["SERVER"]["srv"].shutdown()
        except Exception:
            pass


main()
