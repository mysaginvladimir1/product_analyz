"""Desktop console for the Bitrix24 production analyst bot (no local HTTP server)."""

from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from bitrix_bot import BitrixBotService, BotSettings, IntegrationError
from bitrix_delivery import (
    DIGEST_DESTINATION_FILE,
    normalize_dialog_id,
    save_weekly_digest_destination,
    weekly_digest_destination,
)
from bitrix_desktop_api import DesktopBitrix, Dialog, Message
from winnum_setup_monitor import load_environment, runtime_dir


BACKGROUND = "#edf2f7"
PAPER = "#ffffff"
INK = "#16283b"
MUTED = "#455d74"
ACCENT = "#185ca8"
FONT = "Segoe UI"


class BotConsole:
    def __init__(self, root: tk.Tk, api: DesktopBitrix, base_dir: Path):
        self.root = root
        self.api = api
        self.base_dir = base_dir
        self.digest_dir = base_dir
        self.dialog = None
        self.dialogs: dict[str, Dialog] = {}
        self.drafts: dict[str, str] = {}
        self.outgoing: dict[str, list[Message]] = {}
        self.views: dict[str, tuple[str, list[Message]]] = {}
        self.busy = False
        self.network_buttons = []
        self.status = tk.StringVar(value="Выберите получателя или откройте входящие бота.")
        self.query = tk.StringVar()
        self.search_kind = tk.StringVar(value="Чаты")
        self.manual_id = tk.StringVar()
        self.hide_history = tk.BooleanVar(value=True)
        self.digest_status = tk.StringVar()
        self.build()
        self.refresh_digest()
        self.update_actions()

    def build(self):
        root = self.root
        root.title("Консоль бота · Битрикс24")
        root.geometry("1120x740")
        root.minsize(930, 645)
        root.configure(bg=BACKGROUND)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10), background=BACKGROUND, foreground=INK)
        style.configure("TButton", padding=(10, 6))
        style.configure("Accent.TButton", background=ACCENT, foreground=PAPER)
        style.map("Accent.TButton", background=[("disabled", "#dbe3ed"), ("active", "#11497f")],
                  foreground=[("disabled", MUTED)])
        style.configure("Card.TFrame", background=PAPER)
        style.configure("Card.TLabel", background=PAPER)
        style.configure("Heading.TLabel", font=(FONT, 16, "bold"), background=PAPER)
        style.configure("Hint.TLabel", foreground=MUTED, background=PAPER)
        style.configure("Treeview", rowheight=32, fieldbackground=PAPER)
        style.map("Treeview", background=[("selected", "#d9e9fa")], foreground=[("selected", INK)])

        header = ttk.Frame(root, padding=(20, 14))
        header.pack(fill="x")
        ttk.Label(header, text="Консоль бота", font=(FONT, 23, "bold")).pack(side="left")
        self.button(header, "Настроить бота", self.setup).pack(side="right")
        ttk.Label(header, text=self.api.service.settings.bot_name, foreground=MUTED).pack(side="right", padx=15)

        body = ttk.Panedwindow(root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=20)
        sidebar = ttk.Frame(body, style="Card.TFrame", padding=14, width=345)
        panel = ttk.Frame(body, style="Card.TFrame", padding=16)
        body.add(sidebar, weight=1)
        body.add(panel, weight=3)

        ttk.Label(sidebar, text="Диалоги", style="Heading.TLabel").pack(anchor="w")
        sources = ttk.Frame(sidebar, style="Card.TFrame")
        sources.pack(fill="x", pady=(8, 8))
        self.button(sources, "Недавние", self.recent).pack(side="left", padx=(0, 5))
        self.button(sources, "Входящие бота", self.inbox).pack(side="left")

        search = ttk.Frame(sidebar, style="Card.TFrame")
        search.pack(fill="x")
        ttk.Combobox(search, textvariable=self.search_kind, values=("Чаты", "Сотрудники"),
                     width=10, state="readonly").pack(side="left")
        search_entry = ttk.Entry(search, textvariable=self.query, width=13)
        search_entry.pack(side="left", fill="x", expand=True, padx=5)
        search_entry.bind("<Return>", lambda _event: self.search())
        self.button(search, "Найти", self.search).pack(side="right")

        choices = ttk.Frame(sidebar, style="Card.TFrame")
        choices.pack(fill="both", expand=True, pady=9)
        self.tree = ttk.Treeview(choices, columns=("id",), selectmode="browse", show="tree headings")
        self.tree.heading("#0", text="Чат или сотрудник")
        self.tree.heading("id", text="ID")
        self.tree.column("#0", width=175, minwidth=110)
        self.tree.column("id", width=85, minwidth=55, stretch=False)
        scrollbar = ttk.Scrollbar(choices, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.select_row)

        ttk.Label(sidebar, text="Или открыть по ID: chat123 / 123", style="Hint.TLabel").pack(anchor="w")
        manual = ttk.Frame(sidebar, style="Card.TFrame")
        manual.pack(fill="x", pady=(4, 0))
        manual_entry = ttk.Entry(manual, textvariable=self.manual_id)
        manual_entry.pack(side="left", fill="x", expand=True, padx=(0, 5))
        manual_entry.bind("<Return>", lambda _event: self.open_manual())
        ttk.Button(manual, text="Открыть", command=self.open_manual).pack(side="right")

        top = ttk.Frame(panel, style="Card.TFrame")
        top.pack(fill="x")
        self.title = ttk.Label(top, text="Выберите диалог", style="Heading.TLabel", wraplength=390)
        self.title.pack(side="left", anchor="w")
        self.refresh_button = self.button(top, "Обновить", self.refresh)
        self.refresh_button.pack(side="right")
        controls = ttk.Frame(panel, style="Card.TFrame")
        controls.pack(fill="x", pady=(8, 6))
        self.connect_button = self.button(controls, "Добавить бота в чат", self.connect)
        self.connect_button.pack(side="left", padx=(0, 8))
        self.hide_check = ttk.Checkbutton(controls, text="Скрыть старую историю",
                                          variable=self.hide_history)
        self.hide_check.pack(side="left")
        self.read_mode = ttk.Label(panel, text="", wraplength=510, style="Hint.TLabel")
        self.read_mode.pack(anchor="w", pady=(0, 6))

        self.history = ScrolledText(panel, wrap="word", state="disabled", height=10, relief="flat",
                                    bg="#f1f5fa", fg=INK, padx=13, pady=10, font=(FONT, 11))
        self.history.tag_configure("author", foreground=ACCENT, font=(FONT, 10, "bold"))
        self.history.pack(fill="both", expand=True)
        ttk.Label(panel, text="Сообщение от имени бота", style="Card.TLabel").pack(anchor="w", pady=(8, 3))
        self.compose = ScrolledText(panel, wrap="word", height=3, relief="solid", bd=1,
                                    bg=PAPER, fg=INK, padx=7, pady=4, font=(FONT, 11))
        self.compose.pack(fill="x")
        self.send_button = self.button(panel, "Отправить", self.send, accent=True)
        self.send_button.pack(anchor="e", pady=(8, 0))

        delivery = ttk.Frame(root, style="Card.TFrame", padding=(14, 10))
        delivery.pack(fill="x", padx=20, pady=(12, 0))
        self.destination_button = ttk.Button(delivery, text="Назначить выбранный диалог",
                                             command=self.save_destination)
        self.destination_button.pack(side="right")
        ttk.Button(delivery, text="Папка дайджеста…", command=self.choose_digest_dir).pack(side="right", padx=6)
        ttk.Label(delivery, textvariable=self.digest_status, wraplength=510,
                  style="Card.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Label(root, textvariable=self.status, wraplength=1000, padding=(20, 8)).pack(fill="x")

    def button(self, parent, text, command, *, accent=False):
        button = ttk.Button(parent, text=text, command=command,
                            style="Accent.TButton" if accent else "TButton")
        self.network_buttons.append(button)
        return button

    def update_actions(self):
        for button in self.network_buttons:
            button.state(["disabled"] if self.busy else ["!disabled"])
        selected = self.dialog is not None
        group = selected and self.dialog.is_group
        if not selected:
            self.refresh_button.state(["disabled"])
            self.send_button.state(["disabled"])
        if not group:
            self.connect_button.state(["disabled"])
        self.hide_check.state(["!disabled"] if group and not self.busy else ["disabled"])
        self.destination_button.state(["!disabled"] if selected else ["disabled"])
        self.compose.configure(state="normal" if selected else "disabled")

    def run(self, label, operation, on_success):
        if self.busy:
            return
        self.busy = True
        self.update_actions()
        self.status.set(label)
        result = Queue(maxsize=1)

        def work():
            try:
                result.put((operation(), None))
            except Exception as exc:
                result.put((None, exc))

        def finish():
            try:
                value, error = result.get_nowait()
            except Empty:
                self.root.after(75, finish)
                return
            self.busy = False
            self.update_actions()
            if error is None:
                on_success(value)
            else:
                self.show_error(error)

        Thread(target=work, daemon=True).start()
        self.root.after(75, finish)

    def show_error(self, error):
        message = str(error) if isinstance(error, (IntegrationError, OSError, ValueError)) else (
            f"Не удалось завершить операцию ({type(error).__name__})."
        )
        for secret in (self.api.service.settings.webhook_url, self.api.service.settings.bot_token):
            if secret:
                message = message.replace(secret, "[скрыто]")
        self.status.set(message)

    def setup(self):
        self.run("Настраиваю бота…", self.api.setup,
                 lambda bot_id: self.status.set(f"Бот настроен · ID {bot_id}."))

    def show_dialogs(self, dialogs, label):
        self.dialogs = {dialog.id: dialog for dialog in dialogs}
        for item in self.tree.get_children():
            self.tree.delete(item)
        for dialog in self.dialogs.values():
            self.tree.insert("", "end", iid=dialog.id, text=dialog.name, values=(dialog.id,))
        self.status.set(f"{label}: {len(self.dialogs)}.")

    def recent(self):
        self.run("Загружаю недавние диалоги владельца вебхука…", self.api.recent,
                 lambda dialogs: self.show_dialogs(dialogs, "Недавние диалоги владельца вебхука"))

    def inbox(self):
        def show(inbox):
            self.show_dialogs(inbox.dialogs, "Диалоги с входящими событиями бота за 24 часа")
            if inbox.truncated:
                self.status.set(self.status.get() + " Показана первая порция очереди.")

        self.run("Проверяю входящие бота…", self.api.inbox, show)

    def search(self):
        query = self.query.get().strip()
        if len(query) < 2:
            self.status.set("Для поиска введите как минимум два символа.")
            return
        group = self.search_kind.get() == "Чаты"
        self.run("Ищу в Битрикс24…", lambda: self.api.search(query, group),
                 lambda dialogs: self.show_dialogs(dialogs, "Найдено"))

    def select_row(self, _event):
        selection = self.tree.selection()
        if selection:
            self.open_dialog(self.dialogs[selection[0]])

    def open_manual(self):
        try:
            dialog_id = normalize_dialog_id(self.manual_id.get())
        except ValueError as exc:
            self.show_error(exc)
            return
        self.open_dialog(self.dialogs.get(dialog_id, Dialog(dialog_id, dialog_id)))

    def open_dialog(self, dialog):
        if self.dialog and self.dialog.id == dialog.id:
            return
        if self.dialog:
            self.drafts[self.dialog.id] = self.compose.get("1.0", "end-1c")
        self.dialog = dialog
        title = dialog.name if dialog.name == dialog.id else f"{dialog.name} · {dialog.id}"
        self.title.configure(text=title)
        self.update_actions()
        self.compose.delete("1.0", "end")
        self.compose.insert("1.0", self.drafts.get(dialog.id, ""))
        self.render_messages(dialog.id, *self.views.get(dialog.id, (
            "Нажмите «Обновить», чтобы прочитать сообщения.", [],
        )))
        if not self.busy:
            self.refresh()

    def render_messages(self, dialog_id, caption, messages):
        self.views[dialog_id] = (caption, messages)
        if not self.dialog or self.dialog.id != dialog_id:
            return
        self.read_mode.configure(text=caption)
        by_id = {message.id: message for message in messages}
        outgoing = [message for message in self.outgoing.get(dialog_id, []) if message.id not in by_id]
        rows = sorted([*by_id.values(), *outgoing], key=lambda message: message.id)
        self.history.configure(state="normal")
        self.history.delete("1.0", "end")
        if not rows:
            self.history.insert("end", "Нет сообщений для показа.")
        for message in rows:
            timestamp = message.date[:16].replace("T", " ")
            self.history.insert("end", f"{message.author}  {timestamp}\n", "author")
            self.history.insert("end", f"{message.text}\n\n")
        self.history.see("end")
        self.history.configure(state="disabled")

    def refresh(self):
        dialog = self.dialog
        if not dialog:
            return

        def show(result):
            self.render_messages(dialog.id, *result)
            self.status.set(f"Сообщения для {dialog.id} обновлены.")

        digest_dir = self.digest_dir
        self.run(f"Читаю сообщения для {dialog.id}…",
                 lambda: self.api.history(dialog.id, digest_dir), show)

    def connect(self):
        dialog = self.dialog
        if not dialog or not dialog.is_group:
            return
        hide_history = self.hide_history.get()
        self.run(f"Добавляю бота в {dialog.name}…", lambda: self.api.connect(dialog, hide_history),
                 lambda _: self.status.set(f"Бот добавлен в {dialog.name} ({dialog.id})."))

    def send(self):
        dialog = self.dialog
        if not dialog:
            return
        draft = self.compose.get("1.0", "end-1c")
        text = draft.strip()
        if not text:
            self.status.set("Введите текст сообщения.")
            return
        if len(text) > 20_000:
            self.status.set("Сообщение слишком длинное: Битрикс24 принимает до 20 000 символов.")
            return

        def sent(message):
            self.outgoing.setdefault(dialog.id, []).append(message)
            if self.dialog.id == dialog.id:
                if self.compose.get("1.0", "end-1c") == draft:
                    self.compose.delete("1.0", "end")
                self.render_messages(dialog.id, *self.views[dialog.id])
            elif self.drafts.get(dialog.id) == draft:
                self.drafts.pop(dialog.id)
            self.status.set(f"Сообщение отправлено в {dialog.name} ({dialog.id}).")

        self.run(f"Отправляю в {dialog.name} ({dialog.id})…",
                 lambda: self.api.send(dialog.id, text), sent)

    def refresh_digest(self):
        if self.digest_dir != self.base_dir and not (self.digest_dir / DIGEST_DESTINATION_FILE).is_file():
            self.digest_status.set(f"Недельный дайджест → по настройкам задачи\n{self.digest_dir}")
            return
        try:
            destination = weekly_digest_destination(self.digest_dir)
        except (OSError, ValueError):
            destination = "не настроен"
        self.digest_status.set(f"Недельный дайджест → {destination}\n{self.digest_dir}")

    def choose_digest_dir(self):
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.digest_dir,
                                          title="Папка запуска WinnumWeeklyDigest")
        if folder:
            self.digest_dir = Path(folder)
            self.refresh_digest()
            if self.dialog:
                self.refresh()

    def save_destination(self):
        dialog = self.dialog
        if not dialog or not messagebox.askyesno(
            "Получатель дайджеста",
            f"Отправлять следующие дайджесты в «{dialog.name}» ({dialog.id})?\n\n{self.digest_dir}",
            parent=self.root,
        ):
            return
        try:
            save_weekly_digest_destination(self.digest_dir, dialog.id)
        except (OSError, ValueError) as exc:
            self.show_error(exc)
            return
        self.refresh_digest()
        self.status.set("Получатель сохранён. Расписание Windows не изменилось.")


def main():
    root = tk.Tk()
    base_dir = runtime_dir()
    try:
        load_environment(base_dir)
        api = DesktopBitrix(BitrixBotService(BotSettings.from_env(base_dir)), base_dir)
    except (IntegrationError, OSError, ValueError) as exc:
        root.withdraw()
        messagebox.showerror("Консоль бота", str(exc), parent=root)
        root.destroy()
        return 1
    console = BotConsole(root, api, base_dir)
    if api.service.settings.webhook_url and api.service.settings.bot_token:
        root.after_idle(console.recent)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
