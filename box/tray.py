import os
import secrets
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

import pystray
from PIL import Image, ImageDraw

from .addresses import listener_addresses
from .config import Settings, read_json
from . import windows_boot, windows_startup


def attach_tooltip(widget, text):
    timer = None
    popup = None

    def hide(_event=None):
        nonlocal timer, popup
        if timer is not None:
            widget.after_cancel(timer)
            timer = None
        if popup is not None:
            popup.destroy()
            popup = None

    def show():
        nonlocal timer, popup
        timer = None
        popup = tk.Toplevel(widget)
        popup.withdraw()
        popup.overrideredirect(True)
        tk.Label(popup, text=text, wraplength=260, justify="left", font=("Segoe UI", 10),
                 bg="#23436c", fg="#edf3ff", padx=10, pady=7).pack()
        popup.update_idletasks()
        x = min(widget.winfo_rootx(), widget.winfo_screenwidth() - popup.winfo_reqwidth())
        y = widget.winfo_rooty() + widget.winfo_height() + 5
        if y + popup.winfo_reqheight() > widget.winfo_screenheight():
            y = widget.winfo_rooty() - popup.winfo_reqheight() - 5
        popup.geometry(f"+{max(0, x)}+{max(0, y)}")
        popup.deiconify()

    def schedule(_event):
        nonlocal timer
        hide()
        timer = widget.after(450, show)

    for event in ("<Enter>", "<FocusIn>"):
        widget.bind(event, schedule, add="+")
    for event in ("<Leave>", "<FocusOut>", "<Escape>", "<ButtonPress>", "<Destroy>"):
        widget.bind(event, hide, add="+")


class Desktop:
    def __init__(self, config, *, minimized=False):
        self.config = config
        self.root = tk.Tk()
        if minimized:
            self.root.withdraw()
        self.root.title("Inference Box")
        self.root.resizable(False, False)
        self.root.configure(bg="#111f37")
        self.status = tk.StringVar(value="Server fermo")
        self.api_label = tk.StringVar()
        self.settings_label = tk.StringVar()
        self.api_url = tk.StringVar()
        self.settings_url = tk.StringVar()
        self.launch_at_logon = windows_startup.enabled()
        self.startup_check = tk.BooleanVar(value=self.launch_at_logon)
        self.launch_at_boot = False
        self.boot_start_deadline = None
        self.boot_failed = False
        self.boot_setup = None
        self.pending_boot_setup = None
        self.resume_after_boot_setup = False
        self.boot_check = tk.BooleanVar()
        self.launcher = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "box"]
        self.arguments = ["--home", str(config.base), "--root", str(config.root),
                          "--profiles", str(config.profile_path.absolute())]
        self.working_directory = config.base if getattr(sys, "frozen", False) else Path(__file__).parent.parent
        self.process = None
        self.control_port = None
        self.key = secrets.token_urlsafe(34)
        self.stopping = False
        self.quitting = False
        self.make_window()
        self.make_tray()
        self.show_addresses(config.settings)
        self.refresh_boot_option()
        self.root.after(500, self.poll)

    def show_addresses(self, settings):
        addresses = listener_addresses(settings)
        self.api_label.set(f"Endpoint API · porta {settings.api_port}")
        self.settings_label.set(f"Impostazioni · porta {settings.admin_port}")
        self.api_url.set(addresses["api"][0]["url"] + "/v1")
        self.settings_url.set(f"http://127.0.0.1:{settings.admin_port}/")

    def copy(self, value):
        self.root.clipboard_clear()
        self.root.clipboard_append(value.get())

    def make_window(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("Box.TFrame", background="#111f37")
        style.configure("Box.TLabel", background="#111f37", foreground="#edf3ff", font=("Segoe UI", 11))
        style.configure("Box.TCheckbutton", background="#111f37", foreground="#edf3ff", font=("Segoe UI", 11))
        style.map("Box.TCheckbutton", background=[("active", "#111f37")])
        style.configure("Box.TButton", background="#233757", foreground="#edf3ff", padding=(12, 7))
        style.map("Box.TButton", background=[("active", "#304a73")])
        style.configure("Open.Box.TButton", background="#81afff", foreground="#0f2345")
        style.map("Open.Box.TButton", background=[("active", "#a9c8ff")])
        frame = ttk.Frame(self.root, padding=25, style="Box.TFrame")
        frame.grid()
        ttk.Label(frame, text="Inference Box", style="Box.TLabel", font=("Segoe UI", 22, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(frame, textvariable=self.status, style="Box.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(8, 18))
        for row, (label, value) in enumerate(((self.api_label, self.api_url),
                                             (self.settings_label, self.settings_url)), start=1):
            ttk.Label(frame, textvariable=label, style="Box.TLabel").grid(
                row=2 * row, column=0, columnspan=4, sticky="w", pady=(0, 4))
            entry = ttk.Entry(frame, textvariable=value, state="readonly", width=39)
            entry.grid(row=2 * row + 1, column=0, columnspan=3, sticky="ew", padx=(0, 7), pady=(0, 10))
            copy = ttk.Button(frame, text="Copia", command=lambda current=value: self.copy(current), style="Box.TButton")
            copy.grid(row=2 * row + 1, column=3, sticky="ew", pady=(0, 10))
            attach_tooltip(entry, "Indirizzo da usare nei client OpenAI compatibili." if row == 1
                           else "Indirizzo della console amministrativa su questo PC.")
            attach_tooltip(copy, "Copia negli appunti l’endpoint API." if row == 1
                           else "Copia negli appunti l’indirizzo della console.")
        for column, (text, action, appearance, help_text) in enumerate((
            ("Apri console", self.open_settings, "Open.Box.TButton", "Apre le impostazioni di Inference Box nel browser."),
            ("Avvia", self.start, "Box.TButton", "Avvia il gateway e i listener configurati."),
            ("Arresta", self.stop, "Box.TButton", "Arresta il gateway e scarica i modelli in memoria."),
            ("Nascondi", self.root.withdraw, "Box.TButton", "Riduce la finestra nell’area di notifica. Il server resta in esecuzione."),
        )):
            button = ttk.Button(frame, text=text, command=action, style=appearance)
            button.grid(row=6, column=column, padx=(0, 7), pady=(7, 0))
            attach_tooltip(button, help_text)
        startup = ttk.Checkbutton(frame, text="Avvia con Windows", variable=self.startup_check,
                                  command=lambda: self.set_startup(self.startup_check.get()), style="Box.TCheckbutton")
        startup.grid(row=7, column=0, columnspan=4, sticky="w", pady=(16, 0))
        attach_tooltip(startup, "Avvia il server all’accesso a Windows e mostra solo l’icona nell’area di notifica.")
        boot = ttk.Checkbutton(frame, text="Avvia prima dell’accesso", variable=self.boot_check,
                               command=self.toggle_boot, style="Box.TCheckbutton")
        boot.grid(row=8, column=0, columnspan=4, sticky="w", pady=(6, 0))
        attach_tooltip(boot, "Avvia il servizio Windows anche senza login. La tray si apre dopo l’accesso.")
        self.root.protocol("WM_DELETE_WINDOW", self.root.withdraw)

    def make_tray(self):
        image = Image.new("RGBA", (64, 64))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, 60, 60), 13, fill="#182e56")
        draw.rounded_rectangle((16, 17, 48, 29), 4, fill="#81afff")
        draw.rounded_rectangle((16, 35, 48, 47), 4, fill="#edf3ff")
        def action(fn):
            return lambda *_: self.root.after(0, fn)
        self.icon = pystray.Icon("InferenceBox", image, "Inference Box",
                                menu=pystray.Menu(
                                    pystray.MenuItem("Mostra stato", action(self.root.deiconify), default=True),
                                    pystray.MenuItem("Impostazioni", action(self.open_settings)),
                                    pystray.MenuItem("Avvia server", action(self.start)),
                                    pystray.MenuItem("Arresta server", action(self.stop)),
                                    pystray.MenuItem("Avvia con Windows", action(self.toggle_startup),
                                                     checked=lambda _: self.launch_at_logon),
                                    pystray.MenuItem(self.boot_menu_label, action(self.toggle_boot),
                                                     enabled=lambda _: self.boot_setup is None and self.pending_boot_setup is None),
                                    pystray.MenuItem("Esci", action(self.quit)),
                                ))

    def running(self):
        return self.process is not None and self.process.poll() is None

    def boot_menu_label(self, _item):
        if self.launch_at_boot:
            return "Disattiva avvio prima dell’accesso"
        return "Avvia prima dell’accesso"

    def refresh_boot_option(self):
        try:
            self.launch_at_boot = windows_boot.enabled(self.config.base)
        except (OSError, windows_boot.pywintypes.error, windows_boot.pywintypes.com_error):
            self.status.set("Gestione servizi Windows non disponibile")
        self.boot_check.set(self.launch_at_boot)
        self.icon.update_menu()

    def toggle_boot(self):
        self.boot_check.set(self.launch_at_boot)
        if self.boot_setup is not None or self.pending_boot_setup is not None:
            return
        enabling = not self.launch_at_boot
        if enabling and not messagebox.askokcancel(
                "Avvio prima dell’accesso",
                "Windows chiederà il consenso amministrativo per registrare il servizio. "
                "Se il server è già in esecuzione, verrà riavviato in modalità servizio.",
                parent=self.root):
            return
        self.resume_after_boot_setup = enabling or self.background_running()
        if enabling and self.running():
            self.pending_boot_setup = "enable"
            self.stop()
        else:
            self.open_boot_setup("enable" if enabling else "disable")

    def open_boot_setup(self, operation):
        self.pending_boot_setup = None
        try:
            self.boot_setup = windows_boot.request_configuration(
                self.launcher, self.arguments, self.working_directory, operation)
        except (OSError, windows_boot.pywintypes.error) as exc:
            if getattr(exc, "winerror", None) != 1223:
                messagebox.showerror("Inference Box", "Impossibile aprire la configurazione di avvio.", parent=self.root)
            if operation == "enable":
                self.start()
            return
        self.icon.update_menu()

    def background_running(self):
        return windows_boot.running(self.config.base)

    def toggle_startup(self):
        self.set_startup(not self.launch_at_logon)

    def set_startup(self, value):
        try:
            windows_startup.set_enabled(value, [*self.launcher, "--start-minimized", *self.arguments],
                                        self.working_directory)
        except OSError:
            messagebox.showerror("Inference Box", "Impossibile aggiornare l’avvio con Windows.", parent=self.root)
        self.launch_at_logon = windows_startup.enabled()
        self.startup_check.set(self.launch_at_logon)
        self.icon.update_menu()

    def start(self):
        if self.running() or self.stopping or self.background_running() or self.boot_start_deadline is not None:
            return
        args = [*self.launcher, "--serve", *self.arguments]
        self.boot_failed = False
        try:
            settings = Settings.model_validate(read_json(self.config.settings_path, {}))
            self.control_port = settings.admin_port
            if self.launch_at_boot:
                windows_boot.start(self.config.base)
                self.boot_start_deadline = time.monotonic() + 30
                self.show_addresses(settings)
                self.status.set("Avvio in background")
                return
            self.process = subprocess.Popen(
                args, cwd=self.working_directory,
                env={**os.environ, "INFERENCE_BOX_TRAY_KEY": self.key},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, ValueError, windows_boot.pywintypes.error, windows_boot.pywintypes.com_error):
            self.status.set("Avvio non riuscito")
            return
        self.show_addresses(settings)
        self.status.set("Avvio in corso")

    def update_boot_setup(self):
        if self.boot_setup is None:
            return
        try:
            finished = windows_boot.configuration_completed(self.boot_setup)
        except (OSError, windows_boot.pywintypes.error):
            self.boot_setup.Close()
            finished = True
        if finished:
            self.boot_setup = None
            self.refresh_boot_option()
            if self.quitting:
                self.root.after(0, self.finish_quit)
            elif self.resume_after_boot_setup:
                self.start()

    def poll(self):
        self.update_boot_setup()
        if self.stopping:
            pass
        elif self.background_running():
            self.boot_start_deadline = None
            self.boot_failed = False
            self.status.set("Server in background")
            self.icon.title = "Inference Box · background"
        elif self.running():
            self.status.set("Server in esecuzione")
            self.icon.title = "Inference Box · attivo"
        elif self.boot_start_deadline is not None:
            if time.monotonic() >= self.boot_start_deadline:
                self.boot_start_deadline = None
                self.boot_failed = True
                self.status.set("Avvio in background non riuscito")
        elif not self.boot_failed:
            self.status.set("Server fermo")
            self.icon.title = "Inference Box · fermo"
        self.root.after(1000, self.poll)

    def stop(self):
        local = self.running()
        if self.stopping or not (local or self.launch_at_boot or self.background_running()):
            return
        self.stopping = True
        self.status.set("Arresto in corso")
        threading.Thread(target=self.stop_server if local else self.stop_background, daemon=True).start()

    def stop_background(self):
        try:
            windows_boot.stop(self.config.base)
        except (OSError, windows_boot.pywintypes.error):
            self.root.after(0, self.stop_failed)
        else:
            self.root.after(0, self.stopped)

    def stop_failed(self):
        self.stopping = False
        self.quitting = False
        messagebox.showerror("Inference Box", "Windows non ha arrestato il servizio.", parent=self.root)

    def stop_server(self):
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{self.control_port}/tray/shutdown",
                                             method="POST", headers={"X-Tray-Key": self.key})
            with urllib.request.urlopen(request, timeout=3):
                pass
        except OSError:
            pass
        try:
            self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            import psutil
            try:
                parent = psutil.Process(self.process.pid)
                children = parent.children(recursive=True)
                for child in reversed(children):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            except psutil.NoSuchProcess:
                pass
            if self.running():
                self.process.terminate()
        finally:
            self.root.after(0, self.stopped)

    def stopped(self):
        self.stopping = False
        self.boot_start_deadline = None
        self.status.set("Server fermo")
        self.icon.title = "Inference Box · fermo"
        if self.quitting:
            self.close()
        elif self.pending_boot_setup is not None:
            self.open_boot_setup(self.pending_boot_setup)

    def open_settings(self):
        webbrowser.open(self.settings_url.get())

    def quit(self):
        self.quitting = True
        self.finish_quit()

    def finish_quit(self):
        if self.boot_setup is not None or self.stopping:
            return
        if self.running() or self.launch_at_boot or self.background_running():
            self.stop()
        else:
            self.close()

    def close(self):
        if self.boot_setup is not None:
            self.boot_setup.Close()
        self.icon.stop()
        self.root.destroy()


def desktop(config, *, minimized=False):
    window = Desktop(config, minimized=minimized)
    window.icon.run_detached()
    window.root.after(0, window.start)
    window.root.mainloop()
