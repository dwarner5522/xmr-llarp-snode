#!/usr/bin/env python3
"""xmr-llarp-snode: GTK front end for an LLARP service node with a built-in Monero wallet.

Wallet, Router and Monero node tabs over the same SnodeController xmr-snodectl uses, so
either front end can control services the other one started.
"""

import json
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xmrsnode import __version__  # noqa: E402
from xmrsnode.core import SnodeController  # noqa: E402
from xmrsnode.ledger import LedgerError  # noqa: E402
from xmrsnode.llarp_core import LlarpError  # noqa: E402
from xmrsnode.settings import NETWORKS  # noqa: E402
from xmrsnode.wallet import WalletError, to_xmr  # noqa: E402

APP_NAME = "XMR LLARP Snode"
REFRESH_EVERY = 5  # seconds
ERRORS = (LlarpError, WalletError, LedgerError, OSError, ValueError, KeyError)

# LLARP Control's palette, with Monero orange for wallet amounts
THEME_CSS = b"""
window, .background, dialog { background-color: #191919; color: #e4e8e2; }
label { color: #e4e8e2; }
label.brand { color: #6fb34c; font-size: 20px; font-weight: 800; letter-spacing: 3px; }
label.dim { color: #8e968c; }
label.problem { color: #e5735f; }
label.good { color: #86cf5f; }
label.balance { color: #ff8a3d; font-size: 26px; font-weight: 700; }
label.mono { font-family: monospace; }
notebook, notebook > stack, notebook > stack > box { background-color: #191919; }
notebook header { background-color: #202120; border-color: #2c2d2b; }
notebook tab { background-image: none; background-color: #202120; border-color: #2c2d2b; }
notebook tab:checked { background-color: #191919; }
notebook tab label { color: #8e968c; }
notebook tab:checked label { color: #e4e8e2; }
button { background-image: none; background-color: #2a2b29; border-color: #3a3c38; color: #e4e8e2;
         text-shadow: none; box-shadow: none; }
button:hover { background-color: #34362f; }
button label { color: #e4e8e2; }
entry, spinbutton, textview, textview text, treeview, treeview.view { background-color: #111211; color: #e4e8e2;
         border-color: #3a3c38; }
treeview header button { background-color: #202120; color: #8e968c; }
treeview:selected, treeview.view:selected { background-color: #2f4a22; }
combobox button { background-color: #2a2b29; }
checkbutton label { color: #e4e8e2; }
scrolledwindow { border-color: #2c2d2b; }
"""


def xmr(atomic):
    return f"{to_xmr(atomic)} XMR"


def label(text="", css=None, mono=False, select=False, wrap=False):
    lab = Gtk.Label(label=text, xalign=0, selectable=select, wrap=wrap)
    if wrap:
        lab.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)  # addresses have no spaces
    for c in ([css] if css else []) + (["mono"] if mono else []):
        lab.get_style_context().add_class(c)
    return lab


def copy_text(text):
    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)


def background(fn, done=None, error=None):
    """Run fn() in a thread; hand its result (or error) back on the GTK thread."""

    def work():
        try:
            result = fn()
        except Exception as e:  # noqa: BLE001 - shown to the user instead of lost in a thread
            if error:
                GLib.idle_add(error, str(e) or type(e).__name__)
            return
        if done:
            GLib.idle_add(done, result)

    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- dialogs


class Form(Gtk.Dialog):
    """A dialog with labelled rows and OK/Cancel."""

    def __init__(self, parent, title, ok_label="OK"):
        super().__init__(title=title, transient_for=parent, modal=True)
        self.add_buttons("Cancel", Gtk.ResponseType.CANCEL, ok_label, Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        self.grid = Gtk.Grid(row_spacing=8, column_spacing=10, margin=14)
        self.get_content_area().add(self.grid)
        self.rows = 0

    def row(self, text, widget):
        self.grid.attach(label(text), 0, self.rows, 1, 1)
        widget.set_hexpand(True)
        self.grid.attach(widget, 1, self.rows, 1, 1)
        self.rows += 1
        return widget

    def note(self, text, css="dim"):
        self.grid.attach(label(text, css, wrap=True), 0, self.rows, 2, 1)
        self.rows += 1

    def entry(self, text, secret=False, value=""):
        e = Gtk.Entry(visibility=not secret, activates_default=True, text=value)
        return self.row(text, e)

    def ask(self):
        self.show_all()
        ok = self.run() == Gtk.ResponseType.OK
        return ok


def message(parent, text, secondary=None, kind=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK):
    d = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=kind, buttons=buttons, text=text)
    if secondary:
        d.format_secondary_text(secondary)
    response = d.run()
    d.destroy()
    return response in (Gtk.ResponseType.OK, Gtk.ResponseType.YES)


def password_form(parent, title, confirm, ok_label):
    f = Form(parent, title, ok_label)
    pw = f.entry("Password", secret=True)
    again = f.entry("Again", secret=True) if confirm else None
    remember = Gtk.CheckButton(label="Remember the password, so the wallet opens by itself at every start")
    f.grid.attach(remember, 0, f.rows, 2, 1)
    f.rows += 1
    f.note("A remembered password is kept in a file only your user can read. A snode that "
           "restarts on its own needs it; leave it off on a shared machine.")
    return f, pw, again, remember


# ---------------------------------------------------------------- wallet tab


class WalletTab(Gtk.Box):
    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.app = app
        self.address = None

        top = Gtk.Box(spacing=8)
        self.service = label()
        top.pack_start(self.service, False, False, 0)
        self.btn_stop = Gtk.Button(label="Stop wallet")
        self.btn_start = Gtk.Button(label="Start wallet")
        self.btn_start.connect("clicked", lambda _b: self.app.act(self.app.ctl.start_wallet, "starting the wallet..."))
        self.btn_stop.connect("clicked", lambda _b: self.app.act(self.app.ctl.wallet.stop, "saving and stopping..."))
        for b in (self.btn_stop, self.btn_start):
            top.pack_end(b, False, False, 0)
        self.pack_start(top, False, False, 0)

        # shown when the service runs but no wallet is open
        self.setup = Gtk.Box(spacing=8)
        self.setup_text = label()
        self.setup.pack_start(self.setup_text, False, False, 0)
        self.btn_create = Gtk.Button(label="Create wallet")
        self.btn_restore = Gtk.Button(label="Restore from seed")
        self.btn_open = Gtk.Button(label="Open wallet")
        self.btn_create.connect("clicked", self.on_create)
        self.btn_restore.connect("clicked", self.on_restore)
        self.btn_open.connect("clicked", self.on_open)
        for b in (self.btn_open, self.btn_restore, self.btn_create):
            self.setup.pack_end(b, False, False, 0)
        self.pack_start(self.setup, False, False, 0)

        # shown when a wallet is open
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.balance = label("", "balance")
        self.unlocked = label("", "dim")
        self.sync = label("", "dim")
        addr_row = Gtk.Box(spacing=8)
        addr_row.pack_start(label("Payout address", "dim"), False, False, 0)
        copy = Gtk.Button(label="Copy")
        copy.connect("clicked", lambda _b: self.address and copy_text(self.address))
        addr_row.pack_end(copy, False, False, 0)
        self.addr = label("", mono=True, select=True, wrap=True)
        actions = Gtk.Box(spacing=8)
        for text, fn in (("Receive", self.on_receive), ("Send", self.on_send), ("Sync now", self.on_sync),
                         ("Show seed", self.on_seed), ("Close wallet", self.on_close)):
            b = Gtk.Button(label=text)
            b.connect("clicked", fn)
            actions.pack_start(b, False, False, 0)

        self.history = Gtk.ListStore(str, str, str, str, str)
        view = Gtk.TreeView(model=self.history)
        for i, title in enumerate(("", "Amount (XMR)", "Block", "Confirmations", "Transaction")):
            cell = Gtk.CellRendererText()
            if i == 4:
                cell.set_property("family", "monospace")
            if i == 1:
                cell.set_property("xalign", 1.0)
            view.append_column(Gtk.TreeViewColumn(title, cell, text=i))
        view.connect("row-activated", lambda v, path, _c: copy_text(self.history[path][4]))
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.add(view)

        for w in (self.balance, self.unlocked, self.sync, addr_row, self.addr, actions,
                  label("Transactions (double-click copies the id)", "dim")):
            self.body.pack_start(w, False, False, 0)
        self.body.pack_start(scroll, True, True, 0)
        self.pack_start(self.body, True, True, 0)

        self.problem = label("", "problem", wrap=True)
        self.pack_end(self.problem, False, False, 0)

    @property
    def w(self):
        return self.app.ctl.wallet

    # ---- refresh

    def show(self, st, daemon):
        w = st["wallet"]
        net = st["network"]
        state = "running" if w["running"] else "stopped"
        self.service.set_markup(f"<b>Wallet service</b>  {state}  ·  {net}  ·  "
                                f"{GLib.markup_escape_text(daemon['address'])}"
                                f" ({'trusted' if daemon['trusted'] else 'untrusted'})")
        self.btn_start.set_visible(not w["running"])
        self.btn_stop.set_visible(w["running"])
        self.setup.set_visible(w["running"] and not w["open"])
        self.btn_open.set_visible(w["exists"])
        self.btn_create.set_visible(not w["exists"])
        self.btn_restore.set_visible(not w["exists"])
        self.setup_text.set_text(f"Wallet {w['name']} is closed." if w["exists"]
                                 else f"No {net} wallet yet. Create a new one or restore one from its seed.")
        self.body.set_visible(w["open"])
        problems = [w["problem"]] if w["problem"] else []
        if not w["running"]:
            problems += daemon["problems"]
        self.problem.set_text("\n".join(problems))
        if not w["open"]:
            return
        b = w["balance"]
        self.balance.set_text(xmr(b["balance"]))
        locked = b["balance"] - b["unlocked"]
        self.unlocked.set_text(f"{to_xmr(b['unlocked'])} unlocked" +
                               (f"  ·  {to_xmr(locked)} unlocks in about {b['blocks_to_unlock']} blocks" if locked else ""))
        tip = (daemon["info"] or {}).get("height")
        behind = tip - w["height"] if tip else 0
        self.sync.set_text(f"synced to block {w['height']}" + (f" of {tip} (scanning)" if behind > 1 else ""))
        self.address = w["address"]
        self.addr.set_text(w["address"])

    def show_history(self, txs):
        self.history.clear()
        for tx in txs:
            out = tx["type"] in ("out", "pending", "failed")
            kind = {"pool": "incoming (pool)", "pending": "outgoing (pending)", "failed": "failed"}.get(tx["type"])
            conf = tx.get("confirmations")
            self.history.append([
                "out" if out else "in",
                ("-" if out else "+") + to_xmr(tx["amount"]),
                str(tx["height"]) if tx.get("height") else (kind or ""),
                "" if conf is None else str(conf),
                tx["txid"],
            ])

    # ---- actions

    def on_create(self, _b):
        f, pw, again, remember = password_form(self.app, "Create wallet", True, "Create")
        f.note("You'll see the 25-word seed next. Write it down: it's the only way back in "
               "if this machine is lost.", "problem")
        ok = f.ask()
        password, password2, keep = pw.get_text(), again.get_text(), remember.get_active()
        f.destroy()
        if not ok:
            return
        if password != password2:
            return message(self.app, "The passwords don't match.", kind=Gtk.MessageType.ERROR)
        self.app.act(lambda: (self.w.create(password, keep or None), self.w.seed())[1], "creating the wallet...",
                     done=self.reveal_seed)

    def on_restore(self, _b):
        f, pw, again, remember = password_form(self.app, "Restore from seed", True, "Restore")
        seed = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD)
        seed.set_size_request(420, 80)
        f.grid.insert_row(0)
        f.grid.attach(label("Seed (25 words)"), 0, 0, 1, 1)
        f.grid.attach(seed, 1, 0, 1, 1)
        height = Gtk.SpinButton.new_with_range(0, 10_000_000, 1)
        f.grid.insert_row(1)
        f.grid.attach(label("Restore height"), 0, 1, 1, 1)
        f.grid.attach(height, 1, 1, 1, 1)
        f.note("The restore height is the block to scan from: 0 scans the whole chain (slow). "
               "Use a height from just before the wallet's first transaction.")
        ok = f.ask()
        buf = seed.get_buffer()
        words = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        password, password2, keep, h = pw.get_text(), again.get_text(), remember.get_active(), height.get_value_as_int()
        f.destroy()
        if not ok:
            return
        if password != password2:
            return message(self.app, "The passwords don't match.", kind=Gtk.MessageType.ERROR)
        self.app.act(lambda: self.w.restore(words, password, h, keep or None), "restoring (this scans the chain)...")

    def on_open(self, _b):
        f, pw, _again, remember = password_form(self.app, f"Open wallet {self.w.name()}", False, "Open")
        remember.set_active(self.w.saved_password() is not None)
        ok = f.ask()
        password, keep = pw.get_text(), remember.get_active()
        f.destroy()
        if ok:
            self.app.act(lambda: self.w.open(password, keep), "opening the wallet...")

    def on_close(self, _b):
        self.app.act(self.w.close, "closing the wallet...")

    def on_sync(self, _b):
        self.app.act(self.w.sync, "scanning for new blocks...")

    def on_receive(self, _b):
        f = Form(self.app, "Receive", "New address")
        lab = f.entry("Label (optional)")
        f.note("Each payer can get its own subaddress. They all belong to this wallet, and "
               "nobody can link them together from the chain.")
        ok = f.ask()
        text = lab.get_text()
        f.destroy()
        if ok:
            self.app.act(lambda: self.w.new_address(text), "making a subaddress...", done=self.show_address)

    def show_address(self, res):
        f = Form(self.app, f"Subaddress {res['address_index']}", "Copy")
        f.row("Address", label(res["address"], mono=True, select=True, wrap=True))
        if f.ask():
            copy_text(res["address"])
        f.destroy()

    def on_send(self, _b):
        f = Form(self.app, "Send XMR", "Review")
        to = f.entry("To address")
        amount = f.entry("Amount (XMR)")
        f.note(f"Network: {self.app.ctl.settings['network']}. You'll see the fee before anything is sent.")
        ok = f.ask()
        address, value = to.get_text().strip(), amount.get_text().strip()
        f.destroy()
        if ok:
            self.app.act(lambda: self.w.prepare_send(address, value), "building the transaction...", done=self.confirm_send)

    def confirm_send(self, p):
        text = f"Send {xmr(p['amount'])}?"
        detail = f"To: {p['address']}\nFee: {xmr(p['fee'])}\nTotal: {xmr(p['amount'] + p['fee'])}"
        if message(self.app, text, detail, Gtk.MessageType.QUESTION, Gtk.ButtonsType.OK_CANCEL):
            self.app.act(lambda: self.w.relay(p), "broadcasting...",
                         done=lambda txid: message(self.app, "Sent.", f"Transaction {txid}"))

    def on_seed(self, _b):
        if message(self.app, "Show the seed?", "Anyone who sees these 25 words can spend this wallet. "
                   "Make sure nobody is watching your screen.", Gtk.MessageType.WARNING, Gtk.ButtonsType.OK_CANCEL):
            self.app.act(self.w.seed, "reading the seed...", done=self.reveal_seed)

    def reveal_seed(self, seed):
        f = Form(self.app, "Wallet seed", "Done")
        f.note("Write these words down, in order, and keep them offline.", "problem")
        f.row("Seed", label(seed, mono=True, select=True, wrap=True))
        f.show_all()
        f.get_widget_for_response(Gtk.ResponseType.CANCEL).hide()
        f.run()
        f.destroy()


# ---------------------------------------------------------------- router tab


class RouterTab(Gtk.Box):
    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.app = app
        r = app.ctl.router
        top = Gtk.Box(spacing=8)
        self.headline = label()
        top.pack_start(self.headline, False, False, 0)
        for text, fn, msg in (("Stop", r.stop, "stopping llarpd..."), ("Start", r.start, "starting llarpd..."),
                              ("Generate config", lambda: r.generate_config()[0], "generating the config...")):
            b = Gtk.Button(label=text)
            b.connect("clicked", lambda _b, fn=fn, msg=msg: self.app.act(fn, msg))
            top.pack_end(b, False, False, 0)
        self.pack_start(top, False, False, 0)
        row = Gtk.Box(spacing=8)
        row.pack_start(label("Snode address", "dim"), False, False, 0)
        self.snode = label("", mono=True, select=True, wrap=True)
        row.pack_start(self.snode, True, True, 0)
        self.pack_start(row, False, False, 0)
        self.pack_start(label("Relay mode needs a public IP, or UDP port 1090 forwarded to this machine. "
                              "Don't run LLARP Control's router at the same time.", "dim", wrap=True), False, False, 0)
        self.detail = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.add(self.detail)
        self.pack_start(scroll, True, True, 0)

    def show(self, r):
        state = "running" if r["running"] else "stopped"
        self.headline.set_markup(f"<b>Router</b>  {state}")
        self.snode.set_text(r.get("snode_address") or "no key yet: start the router once and llarpd creates it")
        self.detail.get_buffer().set_text(json.dumps(r, indent=2, default=str))


# ---------------------------------------------------------------- ledger tab


class LedgerTab(Gtk.Box):
    """The snode ledger at a glance. Registering and staking are done with xmr-snodectl
    for now; the desktop wallet gets full screens for them (SNODE_WALLET_PLAN.md E3)."""

    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.app = app
        g = app.ctl.ledger
        top = Gtk.Box(spacing=8)
        self.headline = label()
        top.pack_start(self.headline, False, False, 0)
        self.btn_stop = Gtk.Button(label="Stop ledger")
        self.btn_start = Gtk.Button(label="Start ledger")
        self.btn_start.connect("clicked", lambda _b: self.app.act(g.start, "starting the ledger..."))
        self.btn_stop.connect("clicked", lambda _b: self.app.act(g.stop, "stopping the ledger..."))
        for b in (self.btn_stop, self.btn_start):
            top.pack_end(b, False, False, 0)
        self.pack_start(top, False, False, 0)
        self.snode = label("", wrap=True)
        self.stakes = label("", wrap=True)
        self.payees = label("", "dim", wrap=True)
        self.problem = label("", "problem", wrap=True)
        for w in (self.snode, self.stakes, self.payees, self.problem):
            self.pack_start(w, False, False, 0)
        self.pack_start(label("Register this snode: xmr-snodectl ledger prepare --amount <XMR>, then "
                              "xmr-snodectl ledger register. Stake in another: xmr-snodectl ledger contribute.",
                              "dim", wrap=True), False, False, 0)
        self.detail = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.add(self.detail)
        self.pack_start(scroll, True, True, 0)

    def show(self, g, has_key):
        n = g["node"]
        where = "this machine" if g["local"] else g["rpc"]
        state = f"{n['chain_id']} · block {n['height']} · {where}" if n else ("stopped" if g["local"] else "not set up")
        self.headline.set_markup(f"<b>Ledger</b>  {GLib.markup_escape_text(state)}")
        self.btn_start.set_visible(g["local"] and not g["running"])
        self.btn_stop.set_visible(g["local"] and any(g["pids"].values()))
        sn = g["snode"]
        if sn:
            text = (f"This snode: {sn['status']} · {to_xmr(sn['total'])} of {to_xmr(sn['required'])} XMR staked · "
                    f"{len(sn['contributions'])} contributor(s) · fee {sn['fee_bps'] / 100:g}%")
            if sn["open_spots"]:
                text += f" · {sn['open_spots']} open spot(s), at least {to_xmr(sn['min_contribution'])} XMR"
        else:
            text = "This snode isn't registered." if n and has_key else ""
        self.snode.set_text(text)
        self.stakes.set_text("\n".join(
            f"Your stake: {to_xmr(m['amount'])} XMR in {m['snode'][:16]}… as {'operator' if m['operator'] else 'contributor'} ({m['status']})"
            for m in g["my_stakes"]))
        p = g["payees"]
        self.payees.set_text(f"Epoch {p['epoch']} payees: " + (", ".join(x["snode"][:12] + "…" for x in p["payees"]) or "none")
                             if p else "")
        self.problem.set_text(g["problem"] or "")
        self.detail.get_buffer().set_text(json.dumps(g, indent=2, default=str))


# ---------------------------------------------------------------- node tab


class NodeTab(Gtk.Box):
    """Where the existing Monero node is, and what it says about itself."""

    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.app = app
        s = app.ctl.settings
        grid = Gtk.Grid(row_spacing=8, column_spacing=10)
        self.fields = {}
        rows = 0

        def add(text, widget, key):
            nonlocal rows
            grid.attach(label(text), 0, rows, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, rows, 1, 1)
            self.fields[key] = widget
            rows += 1

        net = Gtk.ComboBoxText()
        for n in NETWORKS:
            net.append(n, n)
        add("Network", net, "network")
        add("Node host", Gtk.Entry(), "daemon_host")
        add("Node RPC port", Gtk.Entry(placeholder_text="network default"), "daemon_port")
        add("Node login", Gtk.Entry(visibility=False, placeholder_text="user:password, if the node needs one"), "daemon_login")
        trust = Gtk.ComboBoxText()
        for key, text in (("auto", "automatic: trusted only on this machine or the local network"),
                          ("yes", "trusted (my own node)"), ("no", "untrusted (someone else's node)")):
            trust.append(key, text)
        add("Trust", trust, "daemon_trusted")
        add("Use SSL", Gtk.CheckButton(), "daemon_ssl")
        add("SOCKS proxy", Gtk.Entry(placeholder_text="e.g. 127.0.0.1:9050 for Tor"), "daemon_proxy")
        add("monero-wallet-rpc", Gtk.Entry(), "wallet_rpc")
        self.pack_start(grid, False, False, 0)

        buttons = Gtk.Box(spacing=8)
        save = Gtk.Button(label="Save")
        save.connect("clicked", self.on_save)
        test = Gtk.Button(label="Check node")
        test.connect("clicked", lambda _b: self.app.refresh())
        buttons.pack_end(save, False, False, 0)
        buttons.pack_end(test, False, False, 0)
        self.pack_start(buttons, False, False, 0)
        self.pack_start(label("This program only connects to a Monero node you already have; it never "
                              "runs one. Stagenet coins have no value: use them to try things out.", "dim", wrap=True),
                        False, False, 0)
        self.result = label("", wrap=True)
        self.problems = label("", "problem", wrap=True)
        self.pack_start(self.result, False, False, 0)
        self.pack_start(self.problems, False, False, 0)
        self.load(s)

    def load(self, s):
        f = self.fields
        f["network"].set_active_id(s["network"])
        f["daemon_host"].set_text(s["daemon_host"])
        f["daemon_port"].set_text(str(s["daemon_port"] or ""))
        f["daemon_login"].set_text(s["daemon_login"])
        f["daemon_trusted"].set_active_id({None: "auto", True: "yes", False: "no"}[s["daemon_trusted"]])
        f["daemon_ssl"].set_active(bool(s["daemon_ssl"]))
        f["daemon_proxy"].set_text(s["daemon_proxy"])
        f["wallet_rpc"].set_text(s["wallet_rpc"])

    def on_save(self, _b):
        f, s = self.fields, self.app.ctl.settings
        try:
            s.set("network", f["network"].get_active_id())
            s.set("daemon_host", f["daemon_host"].get_text().strip())
            s.set("daemon_port", f["daemon_port"].get_text().strip() or None)
            s.set("daemon_login", f["daemon_login"].get_text().strip())
            s.set("daemon_trusted", {"auto": None, "yes": True, "no": False}[f["daemon_trusted"].get_active_id()])
            s.set("daemon_ssl", f["daemon_ssl"].get_active())
            s.set("daemon_proxy", f["daemon_proxy"].get_text().strip())
            s.set("wallet_rpc", f["wallet_rpc"].get_text().strip())
        except ERRORS as e:
            return message(self.app, "Not saved", str(e), Gtk.MessageType.ERROR)
        if self.app.ctl.wallet.pid():
            message(self.app, "Saved", "Stop and start the wallet to use the new settings.")
        self.app.refresh()

    def show(self, d):
        i = d["info"]
        if i:
            ver = i["version"] if i["version"] not in ("hidden", "unknown") else f"version {i['version']}"
            self.result.set_text(f"monerod {ver}  ·  {i['nettype']}  ·  block {i['height']} of {i['target_height']}"
                                 f"  ·  {'restricted (public) RPC' if i['restricted'] else 'full RPC'}"
                                 f"  ·  {'trusted' if d['trusted'] else 'untrusted'}")
        else:
            self.result.set_text("")
        self.problems.set_text("\n".join(d["problems"]))
        if d["ok"]:
            self.result.get_style_context().add_class("good")
        else:
            self.result.get_style_context().remove_class("good")


# ---------------------------------------------------------------- window


class App(Gtk.Window):
    def __init__(self):
        super().__init__(title=APP_NAME)
        self.set_default_size(860, 640)
        self.ctl = SnodeController()
        self.busy = False
        self._refreshing = False

        css = Gtk.CssProvider()
        css.load_from_data(THEME_CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=12)
        head = Gtk.Box(spacing=8)
        head.pack_start(label("XMR LLARP SNODE", "brand"), False, False, 0)
        self.spinner = Gtk.Spinner()
        self.activity = label("", "dim")
        head.pack_end(self.activity, False, False, 0)
        head.pack_end(self.spinner, False, False, 0)
        box.pack_start(head, False, False, 0)
        self.subtitle = label("", "dim")
        box.pack_start(self.subtitle, False, False, 0)

        self.wallet = WalletTab(self)
        self.router = RouterTab(self)
        self.node = NodeTab(self)
        self.ledger = LedgerTab(self)
        notebook = Gtk.Notebook()
        for name, tab in (("Wallet", self.wallet), ("Router", self.router), ("Ledger", self.ledger),
                          ("Monero node", self.node)):
            notebook.append_page(tab, Gtk.Label(label=name))
        box.pack_start(notebook, True, True, 0)
        self.add(box)

        self.connect("destroy", Gtk.main_quit)
        self.show_all()
        self.refresh()
        GLib.timeout_add_seconds(REFRESH_EVERY, self.refresh)

    def act(self, fn, doing, done=None):
        """Run a wallet or router action off the GTK thread, with a spinner."""
        if self.busy:
            return
        self.busy = True
        self.spinner.start()
        self.activity.set_text(doing)

        def finish():
            self.busy = False
            self.spinner.stop()
            self.activity.set_text("")
            self.refresh()

        def ok(result):
            finish()
            if done:
                done(result)

        def fail(err):
            finish()
            message(self, "That didn't work", err, Gtk.MessageType.ERROR)

        background(fn, ok, fail)

    def refresh(self):
        if self._refreshing:
            return True
        self._refreshing = True

        def work():
            self.ctl.settings.reload()
            st = self.ctl.status()
            txs = None
            if st["wallet"]["open"]:
                try:
                    txs = self.ctl.wallet.transfers()
                except WalletError:
                    pass
            return st, txs

        def done(res):
            self._refreshing = False
            self._show(*res)

        def fail(err):
            self._refreshing = False
            self.activity.set_text(err)

        background(work, done, fail)
        return True

    def _show(self, st, txs):
        self.subtitle.set_text(f"{__version__}  ·  network {st['network']}  ·  snode with built-in Monero wallet")
        self.wallet.show(st, st["daemon"])
        if txs is not None:
            self.wallet.show_history(txs)
        self.router.show(st["router"])
        self.ledger.show(st["ledger"], bool(st["router"].get("snode_address")))
        self.node.show(st["daemon"])
        return False


def main():
    App()
    Gtk.main()


if __name__ == "__main__":
    main()
