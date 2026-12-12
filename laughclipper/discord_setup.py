"""The "Connect Discord" window (Audio → Discord → Set Up): the three steps in Discord's Developer Portal, the two
values to paste, and Connect. Discord only lets an application see who's talking for its own developer, so
everyone makes their own; it takes a couple of minutes and is free."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from . import discord, winutil
from .config import S
from .theme import T

STEPS = (
    "<b>1.</b>&nbsp; Open Discord's Developer Portal and click <b>New Application</b>. Call it anything, "
    "like “Laugh Clipper”.",
    f"<b>2.</b>&nbsp; In the application, open <b>OAuth2</b>. Under <b>Redirects</b> add "
    f"<code>{discord.REDIRECT}</code> and save.",
    "<b>3.</b>&nbsp; Still on <b>OAuth2</b>, copy the <b>Client ID</b>, then click <b>Reset Secret</b> and copy "
    "the <b>Client Secret</b>. Paste both below.",
    "<b>4.</b>&nbsp; Click <b>Connect</b>, then <b>Authorize</b> in the Discord app.",
)


class DiscordSetup(QDialog):
    def __init__(self, ctrl, parent=None):
        super().__init__(parent)
        self.ctrl = ctrl
        self.setObjectName("content")
        self.setWindowTitle("Connect Discord")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(480)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)
        title = QLabel("Connect Discord", self)
        title.setObjectName("statusTitle")
        lay.addWidget(title)
        intro = QLabel("Discord can tell Laugh Clipper who is talking in your voice channel, so you can leave "
                       "some people's laughs out. Discord asks that you use an application of your own for "
                       "this. It's free and you only do it once.", self)
        intro.setObjectName("secondary")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        for i, text in enumerate(STEPS):
            step = QLabel(text, self)
            step.setWordWrap(True)
            step.setTextFormat(Qt.TextFormat.RichText)
            lay.addWidget(step)
            if i == 0:
                portal = QPushButton("Open Developer Portal", self)
                portal.clicked.connect(lambda: winutil.open_url(discord.PORTAL_URL))
                row = QHBoxLayout()
                row.setContentsMargins(22, 0, 0, 0)
                row.addWidget(portal)
                row.addStretch(1)
                lay.addLayout(row)
            if i == 2:
                self.client_id = self.field("Client ID", S["discord_client_id"])
                self.secret = self.field("Saved. Paste a new one to replace it." if S["discord_secret"]
                                         else "Client Secret", "", hidden=True)
                for w in (self.client_id, self.secret):
                    row = QHBoxLayout()
                    row.setContentsMargins(22, 0, 0, 0)
                    row.addWidget(w)
                    lay.addLayout(row)
        self.status = QLabel("", self)
        self.status.setObjectName("secondary")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        note = QLabel("The secret and your sign-in are stored encrypted on this PC and only ever sent to "
                      "discord.com. Who is talking never leaves your PC.", self)
        note.setObjectName("footer")
        note.setWordWrap(True)
        lay.addWidget(note)
        buttons = QHBoxLayout()
        self.forget = QPushButton("Disconnect", self)
        self.forget.clicked.connect(self.disconnect_discord)
        buttons.addWidget(self.forget)
        buttons.addStretch(1)
        close = QPushButton("Close", self)
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        self.connect_btn = QPushButton("Connect", self)
        self.connect_btn.setObjectName("prominent")
        self.connect_btn.setDefault(True)
        self.connect_btn.clicked.connect(self.connect_discord)
        buttons.addWidget(self.connect_btn)
        lay.addLayout(buttons)
        self.client_id.textChanged.connect(self.refresh)
        self.secret.textChanged.connect(self.refresh)
        ctrl.changed.connect(self.on_changed)
        self.refresh()

    def field(self, placeholder, text, hidden=False):
        f = QLineEdit(text, self)
        f.setObjectName("field")
        f.setPlaceholderText(placeholder)
        if hidden:
            f.setEchoMode(QLineEdit.EchoMode.Password)
        return f

    def showEvent(self, e):
        super().showEvent(e)
        winutil.style_titlebar(int(self.winId()), T.dark, T.p["window"], T.p["text"])

    def on_changed(self, key):
        if key in ("discord", "discord_on"):
            self.refresh()

    def ready(self):
        """Both values are here (a secret saved earlier counts)."""
        cid = self.client_id.text().strip()
        return cid.isdigit() and len(cid) >= 15 and bool(self.secret.text().strip() or S["discord_secret"])

    def refresh(self):
        d = self.ctrl.discord
        busy = S["discord_on"] and d.status in ("connecting", "authorize")
        self.connect_btn.setEnabled(self.ready() and not busy)
        self.connect_btn.setText("Reconnect" if d.status == "connected" else "Connect")
        self.forget.setVisible(bool(S["discord_token"]))
        cid = self.client_id.text().strip()
        if cid and not (cid.isdigit() and len(cid) >= 15):
            self.status.setText("The Client ID is a long number (the Application ID works too).")
        elif not S["discord_on"] or d.status in ("off", "setup", "signin"):
            self.status.setText("")
        else:
            self.status.setText(d.status_text())

    def connect_discord(self):
        if self.ready():
            self.ctrl.discord_app(self.client_id.text(), self.secret.text())
            self.secret.clear()
            self.secret.setPlaceholderText("Saved. Paste a new one to replace it.")
            self.refresh()

    def disconnect_discord(self):
        self.ctrl.discord.forget()
        self.ctrl.on_discord()
        self.refresh()
