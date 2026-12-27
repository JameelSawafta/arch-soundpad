#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError as exc:
    print("Missing Tk GUI runtime.", file=sys.stderr)
    print("On Arch run: sudo pacman -Syu tk", file=sys.stderr)
    print(f"Import error: {exc}", file=sys.stderr)
    sys.exit(1)

APP_NAME = "Arch Soundpad"
CONFIG_DIR = Path.home() / ".config" / "arch-soundpad"
CONFIG_FILE = CONFIG_DIR / "clips.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
BACKUP_DIR = CONFIG_DIR / "backups"
PREVIEW_DIR = CONFIG_DIR / "preview"
CLIP_SINK = "soundpad_clips"
SINK_NAME = "soundpad_sink"
SOURCE_NAME = "soundpad_mic"

try:
    from Xlib import X, XK, display as xdisplay
    from Xlib import error as xerror

    XLIB_AVAILABLE = True
except Exception:
    XLIB_AVAILABLE = False


class GlobalHotkeyManager:
    def __init__(self, on_trigger):
        self.on_trigger = on_trigger
        self.display = None
        self.root = None
        self.running = False
        self.thread = None
        self.bindings = {}
        self.registered = []

    def _modifier_mask(self, mods):
        mask = 0
        if "control" in mods:
            mask |= X.ControlMask
        if "alt" in mods:
            mask |= X.Mod1Mask
        if "shift" in mods:
            mask |= X.ShiftMask
        if "super" in mods:
            mask |= X.Mod4Mask
        return mask

    def _keysym_to_keycode(self, key_name):
        special = {
            "\\": "backslash",
            "/": "slash",
            "-": "minus",
            "=": "equal",
            "`": "grave",
        }
        key_name = special.get(key_name, key_name)
        if key_name.startswith("f") and key_name[1:].isdigit():
            key_name = key_name.upper()
        keysym = XK.string_to_keysym(key_name)
        if not keysym:
            return None
        keycode = self.display.keysym_to_keycode(keysym)
        return keycode or None

    def _hotkey_to_parts(self, hotkey_text):
        raw = hotkey_text.strip()
        if not raw:
            return None
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if not parts:
            return None
        key_name = parts[-1].lower()
        mods = set()
        for mod in parts[:-1]:
            lower = mod.lower()
            if lower in ("ctrl", "control"):
                mods.add("control")
            elif lower == "alt":
                mods.add("alt")
            elif lower == "shift":
                mods.add("shift")
            elif lower in ("super", "win", "mod4"):
                mods.add("super")
            else:
                return None
        return mods, key_name

    def start(self):
        if not XLIB_AVAILABLE or self.running:
            return False
        try:
            self.display = xdisplay.Display()
            self.root = self.display.screen().root
            self.running = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            return True
        except Exception:
            self.display = None
            self.root = None
            self.running = False
            return False

    def stop(self):
        if not self.running:
            return
        self.running = False
        if self.thread:
            self.thread.join(timeout=0.5)
        self._unregister_all()
        try:
            if self.display:
                self.display.close()
        except Exception:
            pass
        self.display = None
        self.root = None

    def _unregister_all(self):
        if not self.display or not self.root:
            return
        for keycode, mask in self.registered:
            try:
                self.root.ungrab_key(keycode, mask)
            except Exception:
                pass
        self.registered.clear()
        try:
            self.display.flush()
        except Exception:
            pass

    def register(self, hotkey_actions):
        if not self.running or not self.display or not self.root:
            return []
        self._unregister_all()
        self.bindings = {}
        conflicts = []
        for action, hotkey in hotkey_actions:
            parsed = self._hotkey_to_parts(hotkey)
            if not parsed:
                continue
            mods, key_name = parsed
            keycode = self._keysym_to_keycode(key_name)
            if not keycode:
                conflicts.append(hotkey)
                continue
            base_mask = self._modifier_mask(mods)
            any_grab = False
            for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
                mask = base_mask | extra
                try:
                    self.root.grab_key(keycode, mask, True, X.GrabModeAsync, X.GrabModeAsync)
                    self.display.sync()
                    self.registered.append((keycode, mask))
                    any_grab = True
                except xerror.BadAccess:
                    continue
                except Exception:
                    continue
            if any_grab:
                self.bindings[(keycode, base_mask)] = action
            else:
                conflicts.append(hotkey)
        try:
            self.display.flush()
        except Exception:
            pass
        return conflicts

    def _loop(self):
        while self.running and self.display:
            try:
                while self.display.pending_events():
                    event = self.display.next_event()
                    if event.type not in (X.KeyPress, X.KeyRelease):
                        continue
                    state = event.state & (X.ShiftMask | X.ControlMask | X.Mod1Mask | X.Mod4Mask)
                    action = self.bindings.get((event.detail, state))
                    if action is not None:
                        self.on_trigger(action, event.type == X.KeyPress)
                time.sleep(0.02)
            except Exception:
                time.sleep(0.1)


class AudioRouter:
    def __init__(self):
        self.source_module_id = None
        self.mic_loop_module_id = None

    def _run(self, cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    def _module_id_by_name(self, module_name, *required, exclude=()):
        result = self._run(["pactl", "list", "short", "modules"])
        if result.returncode != 0:
            return None

        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            mod_id, mod_name, mod_args = parts[0], parts[1], parts[2]
            if mod_name != module_name:
                continue
            args = set(mod_args.split())
            if args.issuperset(required) and args.isdisjoint(exclude):
                return mod_id
        return None

    def ensure_virtual_mic(self):
        # Older versions left the full mix connected to speakers on exit.
        legacy = self._module_id_by_name(
            "module-loopback", f"source={SINK_NAME}.monitor", "sink=@DEFAULT_SINK@", "latency_msec=30"
        )
        if legacy:
            result = self._run(["pactl", "unload-module", legacy])
            if result.returncode != 0:
                return False, result.stderr.strip() or result.stdout.strip()

        for name, description in [(SINK_NAME, "SoundpadSink"), (CLIP_SINK, "SoundpadClips")]:
            if self._module_id_by_name("module-null-sink", f"sink_name={name}"):
                continue
            result = self._run([
                "pactl", "load-module", "module-null-sink",
                f"sink_name={name}", f"sink_properties=device.description={description}",
            ])
            if result.returncode != 0:
                return False, result.stderr.strip() or result.stdout.strip()

        # Split clips before the physical mic joins the virtual mic mix.
        ok, msg = self._ensure_clip_route(SINK_NAME)
        if not ok:
            return False, msg

        self.source_module_id = self._module_id_by_name("module-remap-source", f"source_name={SOURCE_NAME}")
        if not self.source_module_id:
            source_cmd = [
                "pactl",
                "load-module",
                "module-remap-source",
                f"master={SINK_NAME}.monitor",
                f"source_name={SOURCE_NAME}",
                "source_properties=device.description=SoundpadMic",
            ]
            source_result = self._run(source_cmd)
            if source_result.returncode != 0:
                return False, source_result.stderr.strip() or source_result.stdout.strip()
            self.source_module_id = source_result.stdout.strip()

        return True, f"Ready: sink={SINK_NAME}, mic={SOURCE_NAME}"

    def _clip_route_id(self, sink):
        return self._module_id_by_name("module-loopback", f"source={CLIP_SINK}.monitor", f"sink={sink}")

    def _ensure_clip_route(self, sink):
        if not self._clip_route_id(sink):
            result = self._run([
                "pactl", "load-module", "module-loopback",
                f"source={CLIP_SINK}.monitor", f"sink={sink}", "latency_msec=30",
            ])
            if result.returncode != 0:
                return False, result.stderr.strip() or result.stdout.strip()
        return True, "Clip route ready"

    def ensure_local_monitor(self):
        ok, msg = self._ensure_clip_route("@DEFAULT_SINK@")
        return ok, "Local monitor enabled" if ok else msg

    def unload_monitor(self):
        monitor = self._clip_route_id("@DEFAULT_SINK@")
        if not monitor:
            return True, "Speaker monitor already disabled"
        result = self._run(["pactl", "unload-module", monitor])
        if result.returncode != 0:
            return False, result.stderr.strip() or result.stdout.strip()
        return True, "Speaker monitor muted"

    def set_mic_mute(self, muted):
        mute_value = "1" if muted else "0"
        result = self._run(["pactl", "set-source-mute", SOURCE_NAME, mute_value])
        if result.returncode != 0:
            return False, result.stderr.strip() or result.stdout.strip()
        return True, "Mic muted" if muted else "Mic unmuted"

    def list_input_sources(self):
        result = self._run(["pactl", "list", "short", "sources"])
        if result.returncode != 0:
            return []
        names = []
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            source_name = parts[1].strip()
            if source_name == SOURCE_NAME or source_name.endswith(".monitor"):
                continue
            names.append(source_name)
        return names

    def get_default_source(self):
        result = self._run(["pactl", "info"])
        if result.returncode != 0:
            return ""
        for line in result.stdout.splitlines():
            if line.startswith("Default Source:"):
                return line.split(":", 1)[1].strip()
        return ""

    def _find_mic_loop_module(self):
        return self._module_id_by_name(
            "module-loopback", f"sink={SINK_NAME}",
            exclude=(f"source={CLIP_SINK}.monitor", f"source={SINK_NAME}.monitor"),
        )

    def connect_input_source_to_soundpad(self, source_name):
        current = self._find_mic_loop_module()
        if current:
            unload = self._run(["pactl", "unload-module", str(current)])
            if unload.returncode != 0:
                return False, unload.stderr.strip() or unload.stdout.strip()
            self.mic_loop_module_id = None

        cmd = [
            "pactl",
            "load-module",
            "module-loopback",
            f"source={source_name}",
            f"sink={SINK_NAME}",
            "latency_msec=20",
        ]
        result = self._run(cmd)
        if result.returncode != 0:
            return False, result.stderr.strip() or result.stdout.strip()
        self.mic_loop_module_id = result.stdout.strip()
        return True, f"Mic source connected: {source_name}"

    def disconnect_input_source_from_soundpad(self):
        module_id = self._find_mic_loop_module()
        if not module_id:
            return True, "Mic source already disconnected"
        result = self._run(["pactl", "unload-module", str(module_id)])
        if result.returncode != 0:
            return False, result.stderr.strip() or result.stdout.strip()
        self.mic_loop_module_id = None
        return True, "Mic source disconnected"


class SoundpadApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("880x520")
        self.minsize(520, 320)

        self.router = AudioRouter()
        self.player_process = None

        self.profiles = {}
        self.active_profile_name = "Default"
        self.clips = []
        self.selected_index = None
        self.bound_hotkeys = []
        self.current_profile_name = tk.StringVar(value="Default")
        self.selected_input_source = tk.StringVar(value="")
        self.global_hotkeys_enabled = tk.BooleanVar(value=True)
        self.push_to_talk_enabled = tk.BooleanVar(value=False)
        self.ptt_hotkey = tk.StringVar(value="Ctrl+Alt+M")
        self.playback_backend = tk.StringVar(value="ffmpeg")
        self.startup_profile = tk.StringVar(value="")
        self.backup_retention = tk.IntVar(value=50)
        self.mute_speakers_on_startup = tk.BooleanVar(value=True)
        self.global_hotkeys_active = False
        self.global_hotkeys = GlobalHotkeyManager(self._on_global_hotkey)
        self.last_hotkey_conflicts = []
        self.ptt_pressed = False
        self._wave_image = None
        self._drag_start_index = None

        self.status_text = tk.StringVar(value="Initializing...")
        self.volume = tk.IntVar(value=100)
        self.loop_enabled = tk.BooleanVar(value=False)
        self.mic_muted = False
        self.speakers_muted = True

        self._load_settings()
        self._load_profiles()
        preferred = self.startup_profile.get().strip()
        if preferred and preferred in self.profiles:
            self.active_profile_name = preferred
            self.current_profile_name.set(preferred)
            self.clips = self.profiles[preferred]
        self._build_ui()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self._setup_audio_router()

    def _build_ui(self):
        root = ttk.Frame(self, padding=12)
        root.pack(fill=tk.BOTH, expand=True)

        left_panel = ttk.Frame(root)
        left_panel.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        right_container = ttk.Frame(root)
        right_container.pack(side=tk.RIGHT, fill=tk.BOTH, padx=(12, 0))

        right_canvas = tk.Canvas(right_container, highlightthickness=0, width=280)
        right_scroll = ttk.Scrollbar(right_container, orient=tk.VERTICAL, command=right_canvas.yview)
        right_canvas.configure(yscrollcommand=right_scroll.set)
        right_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        right_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        right_panel = ttk.Frame(right_canvas)
        right_window = right_canvas.create_window((0, 0), window=right_panel, anchor="nw")

        def _sync_right_scroll(_event=None):
            right_canvas.configure(scrollregion=right_canvas.bbox("all"))

        def _sync_right_width(event):
            right_canvas.itemconfigure(right_window, width=event.width)

        right_panel.bind("<Configure>", _sync_right_scroll)
        right_canvas.bind("<Configure>", _sync_right_width)

        def _on_mousewheel(event):
            delta = -1 if event.delta > 0 else 1
            right_canvas.yview_scroll(delta, "units")

        def _on_button4(_event):
            right_canvas.yview_scroll(-1, "units")

        def _on_button5(_event):
            right_canvas.yview_scroll(1, "units")

        right_canvas.bind("<MouseWheel>", _on_mousewheel)
        right_canvas.bind("<Button-4>", _on_button4)
        right_canvas.bind("<Button-5>", _on_button5)
        right_panel.bind("<MouseWheel>", _on_mousewheel)
        right_panel.bind("<Button-4>", _on_button4)
        right_panel.bind("<Button-5>", _on_button5)

        profile_row = ttk.Frame(left_panel)
        profile_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(profile_row, text="Profile").pack(side=tk.LEFT)
        self.profile_combo = ttk.Combobox(
            profile_row,
            textvariable=self.current_profile_name,
            state="readonly",
            width=24,
        )
        self.profile_combo.pack(side=tk.LEFT, padx=(8, 0))
        self.profile_combo.bind("<<ComboboxSelected>>", self.on_profile_changed)
        ttk.Button(profile_row, text="New", command=self.create_profile).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(profile_row, text="Rename", command=self.rename_profile).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(profile_row, text="Delete", command=self.delete_profile).pack(side=tk.LEFT, padx=(6, 0))

        title = ttk.Label(left_panel, text="Sound Clips", font=("DejaVu Sans", 14, "bold"))
        title.pack(anchor="w", pady=(0, 6))

        list_frame = ttk.Frame(left_panel)
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.listbox = tk.Listbox(
            list_frame,
            activestyle="none",
            font=("DejaVu Sans Mono", 11),
            selectmode=tk.SINGLE,
        )
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        self.listbox.bind("<Double-1>", lambda _e: self.play_selected())
        self.listbox.bind("<ButtonPress-1>", self._on_listbox_drag_start)
        self.listbox.bind("<B1-Motion>", self._on_listbox_drag_move)
        self.listbox.bind("<ButtonRelease-1>", self._on_listbox_drag_end)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.configure(yscrollcommand=scrollbar.set)

        btn_frame = ttk.Frame(left_panel)
        btn_frame.pack(fill=tk.X, pady=(10, 0))

        ttk.Button(btn_frame, text="Add Clips", command=self.add_clips).pack(side=tk.LEFT)
        ttk.Button(btn_frame, text="Remove", command=self.remove_selected).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btn_frame, text="Play", command=self.play_selected).pack(side=tk.LEFT, padx=(20, 0))
        ttk.Button(btn_frame, text="Stop", command=self.stop_playback).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btn_frame, text="Edit Clip", command=self.edit_selected_clip).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(btn_frame, text="Set Hotkey", command=self.set_selected_hotkey).pack(side=tk.LEFT, padx=(20, 0))
        ttk.Button(btn_frame, text="Clear Hotkey", command=self.clear_selected_hotkey).pack(side=tk.LEFT, padx=(8, 0))

        right_title = ttk.Label(right_panel, text="Controls", font=("DejaVu Sans", 13, "bold"))
        right_title.pack(anchor="w")

        ttk.Label(right_panel, text="Volume", font=("DejaVu Sans", 11)).pack(anchor="w", pady=(14, 4))
        ttk.Scale(right_panel, from_=0, to=200, variable=self.volume, orient=tk.HORIZONTAL).pack(fill=tk.X)
        ttk.Label(right_panel, text="0% to 200%", foreground="#666").pack(anchor="w")

        ttk.Checkbutton(right_panel, text="Loop selected clip", variable=self.loop_enabled).pack(anchor="w", pady=(14, 2))
        ttk.Checkbutton(right_panel, text="Global Hotkeys (X11)", variable=self.global_hotkeys_enabled, command=self.toggle_global_hotkeys).pack(anchor="w", pady=(8, 0))
        ttk.Checkbutton(right_panel, text="Push-To-Talk Mic Route", variable=self.push_to_talk_enabled, command=self.toggle_push_to_talk).pack(anchor="w", pady=(8, 0))
        ttk.Button(right_panel, text="Set PTT Key", command=self.set_ptt_hotkey).pack(anchor="w", fill=tk.X, pady=(6, 0))
        self.ptt_hotkey_label = ttk.Label(right_panel, text=f"PTT key: {self.ptt_hotkey.get()}", foreground="#444")
        self.ptt_hotkey_label.pack(anchor="w", pady=(4, 0))
        self.mic_mute_button = ttk.Button(right_panel, text="Mute Mic", command=self.toggle_mic_mute)
        self.mic_mute_button.pack(anchor="w", fill=tk.X, pady=(12, 4))
        self.speakers_mute_button = ttk.Button(right_panel, text="Unmute Speakers", command=self.toggle_speakers_mute)
        self.speakers_mute_button.pack(anchor="w", fill=tk.X)

        ttk.Label(right_panel, text="Mic Input Source", font=("DejaVu Sans", 11)).pack(anchor="w", pady=(16, 4))
        self.mic_source_combo = ttk.Combobox(
            right_panel,
            textvariable=self.selected_input_source,
            state="readonly",
        )
        self.mic_source_combo.pack(anchor="w", fill=tk.X)
        ttk.Button(right_panel, text="Refresh Sources", command=self.refresh_input_sources).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Button(right_panel, text="Connect Mic To Soundpad", command=self.connect_selected_input_source).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Button(right_panel, text="Disconnect Mic From Soundpad", command=self.disconnect_input_source).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Label(right_panel, text="Profiles", font=("DejaVu Sans", 11)).pack(anchor="w", pady=(16, 4))
        ttk.Button(right_panel, text="Export Profiles", command=self.export_profiles).pack(anchor="w", fill=tk.X)
        ttk.Button(right_panel, text="Import Profiles", command=self.import_profiles).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Button(right_panel, text="Restore Manager", command=self.open_restore_manager).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Button(right_panel, text="Settings", command=self.open_settings_dialog).pack(anchor="w", fill=tk.X, pady=(6, 0))
        ttk.Button(right_panel, text="Diagnostics", command=self.show_diagnostics).pack(anchor="w", fill=tk.X, pady=(6, 0))

        info = (
            "Shortcuts:\n"
            "  Enter: Play\n"
            "  Delete: Remove\n"
            "  Alt+\\: Stop\n"
            "  Set per-clip key: Set Hotkey\n"
            "  If Alt+1 fails in dwm, use Ctrl+Alt+1"
        )
        ttk.Label(right_panel, text=info, justify=tk.LEFT, foreground="#444").pack(anchor="w", pady=(16, 0))

        source_hint = (
            f"Set input device in apps to:\n"
            f"{SOURCE_NAME}"
        )
        ttk.Label(right_panel, text=source_hint, justify=tk.LEFT, foreground="#125").pack(anchor="w", pady=(16, 0))

        status_bar = ttk.Label(self, textvariable=self.status_text, anchor="w", relief=tk.SUNKEN, padding=(8, 4))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)

        self.bind("<Return>", lambda _e: self.play_selected())
        self.bind("<Delete>", lambda _e: self.remove_selected())
        self.bind("<Alt-backslash>", lambda _e: self.stop_playback())
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._init_global_hotkeys)

    def _bind_hotkeys(self):
        for seq in self.bound_hotkeys:
            self.unbind_all(seq)
        self.bound_hotkeys = []

        for idx, clip in enumerate(self.clips):
            hotkey_label = clip.get("hotkey", "").strip()
            if not hotkey_label:
                continue
            sequence = self._hotkey_to_tk_sequence(hotkey_label)
            if not sequence:
                continue
            self.bind_all(sequence, lambda _e, clip_idx=idx: self.play_index(clip_idx))
            self.bound_hotkeys.append(sequence)
        self._register_global_hotkeys()

    def _init_global_hotkeys(self):
        if not self.global_hotkeys_enabled.get():
            return
        self.global_hotkeys_active = self.global_hotkeys.start()
        if not self.global_hotkeys_active:
            if not XLIB_AVAILABLE:
                self.status_text.set("Global hotkeys unavailable: install python-xlib")
            else:
                self.status_text.set("Global hotkeys unavailable on this session")
            return
        self._register_global_hotkeys()

    def _register_global_hotkeys(self):
        if not self.global_hotkeys_active:
            return
        entries = []
        for idx, clip in enumerate(self.clips):
            hotkey = clip.get("hotkey", "").strip()
            if hotkey:
                entries.append((idx, hotkey))
        entries.append(("__stop__", "Alt+\\"))
        if self.push_to_talk_enabled.get():
            ptt_key = self.ptt_hotkey.get().strip()
            if ptt_key:
                entries.append(("__ptt__", ptt_key))
        conflicts = self.global_hotkeys.register(entries)
        self.last_hotkey_conflicts = conflicts
        if conflicts:
            self.status_text.set(f"Global hotkey conflicts: {', '.join(conflicts)}")

    def toggle_global_hotkeys(self):
        enabled = self.global_hotkeys_enabled.get()
        if enabled:
            if not self.global_hotkeys_active:
                self.global_hotkeys_active = self.global_hotkeys.start()
            if not self.global_hotkeys_active:
                self.global_hotkeys_enabled.set(False)
                messagebox.showerror("Global hotkeys unavailable", "Install python-xlib and run under X11.")
                return
            self._register_global_hotkeys()
            self.status_text.set("Global hotkeys enabled")
        else:
            if self.global_hotkeys_active:
                self.global_hotkeys.stop()
                self.global_hotkeys_active = False
            self.status_text.set("Global hotkeys disabled")

    def _on_global_hotkey(self, action, pressed):
        if action == "__stop__" and pressed:
            self.after(0, self.stop_playback)
            return
        if action == "__ptt__":
            if pressed:
                self.after(0, self._ptt_press)
            else:
                self.after(0, self._ptt_release)
            return
        if pressed:
            self.after(0, lambda: self.play_index(action))

    def _ensure_selected_source_connected(self):
        source_name = self.selected_input_source.get().strip()
        if not source_name:
            return False, "No input source selected"
        ok, msg = self.router.connect_input_source_to_soundpad(source_name)
        if ok:
            self._save_settings()
        return ok, msg

    def _ptt_press(self):
        if not self.push_to_talk_enabled.get() or self.ptt_pressed:
            return
        self.ptt_pressed = True
        ok, msg = self._ensure_selected_source_connected()
        if ok:
            self.status_text.set("PTT active")
        else:
            self.status_text.set("PTT failed")
            messagebox.showerror("Push-to-talk failed", msg)

    def _ptt_release(self):
        if not self.ptt_pressed:
            return
        self.ptt_pressed = False
        ok, msg = self.router.disconnect_input_source_from_soundpad()
        if ok:
            self.status_text.set("PTT released")
        else:
            self.status_text.set("PTT release failed")
            messagebox.showerror("Push-to-talk failed", msg)

    def _setup_audio_router(self):
        if not shutil.which("pactl"):
            self.status_text.set("Error: pactl not found. Install pipewire-pulse or pulseaudio.")
            return

        ok, msg = self.router.ensure_virtual_mic()
        if ok:
            if self.mute_speakers_on_startup.get():
                ok_mute, mute_msg = self.router.unload_monitor()
                if not ok_mute:
                    self.status_text.set(msg)
                    messagebox.showwarning("Speaker mute default failed", mute_msg)
                else:
                    self.status_text.set(f"{msg} | Speakers muted by default")
            else:
                ok_monitor, monitor_msg = self.router.ensure_local_monitor()
                if ok_monitor:
                    self.speakers_muted = False
                    self.speakers_mute_button.configure(text="Mute Speakers")
                    self.status_text.set(f"{msg} | {monitor_msg}")
                else:
                    self.status_text.set(msg)
                    messagebox.showwarning("Speaker monitor warning", monitor_msg)
        else:
            self.status_text.set("Audio setup failed")
            messagebox.showerror("Audio setup failed", msg)
            return

        ok_mic, mic_msg = self.router.set_mic_mute(False)
        if not ok_mic:
            messagebox.showwarning("Mic control unavailable", mic_msg)
        self.refresh_input_sources()
        self.auto_connect_default_input_source()
        self.ptt_hotkey_label.configure(text=f"PTT key: {self.ptt_hotkey.get()}")

    def _load_settings(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if not SETTINGS_FILE.exists():
            return
        try:
            data = json.loads(SETTINGS_FILE.read_text())
        except Exception:
            return
        if isinstance(data, dict):
            source_name = str(data.get("input_source", "")).strip()
            if source_name:
                self.selected_input_source.set(source_name)
            ptt_enabled = data.get("push_to_talk_enabled")
            if isinstance(ptt_enabled, bool):
                self.push_to_talk_enabled.set(ptt_enabled)
            ptt_hotkey = str(data.get("ptt_hotkey", "")).strip()
            if ptt_hotkey:
                self.ptt_hotkey.set(ptt_hotkey)
            backend = str(data.get("playback_backend", "")).strip()
            if backend:
                self.playback_backend.set(backend)
            startup_profile = str(data.get("startup_profile", "")).strip()
            if startup_profile:
                self.startup_profile.set(startup_profile)
            retention = data.get("backup_retention")
            if isinstance(retention, int) and retention > 0:
                self.backup_retention.set(retention)
            mute_start = data.get("mute_speakers_on_startup")
            if isinstance(mute_start, bool):
                self.mute_speakers_on_startup.set(mute_start)

    def _save_settings(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "input_source": self.selected_input_source.get().strip(),
            "push_to_talk_enabled": bool(self.push_to_talk_enabled.get()),
            "ptt_hotkey": self.ptt_hotkey.get().strip(),
            "playback_backend": self.playback_backend.get().strip(),
            "startup_profile": self.startup_profile.get().strip(),
            "backup_retention": int(self.backup_retention.get()),
            "mute_speakers_on_startup": bool(self.mute_speakers_on_startup.get()),
        }
        SETTINGS_FILE.write_text(json.dumps(data, indent=2))

    @staticmethod
    def _normalize_clip(clip):
        if not isinstance(clip, dict) or "path" not in clip:
            return None
        path = str(clip.get("path", "")).strip()
        if not path:
            return None
        label = str(clip.get("label", "")).strip() or Path(path).stem
        hotkey = str(clip.get("hotkey", "")).strip()
        trim_start = float(clip.get("trim_start", 0.0) or 0.0)
        trim_end = float(clip.get("trim_end", 0.0) or 0.0)
        volume_pct = float(clip.get("volume_pct", 100.0) or 100.0)
        fade_in_ms = int(clip.get("fade_in_ms", 0) or 0)
        fade_out_ms = int(clip.get("fade_out_ms", 0) or 0)
        return {
            "label": label,
            "path": path,
            "hotkey": hotkey,
            "trim_start": max(0.0, trim_start),
            "trim_end": max(0.0, trim_end),
            "volume_pct": max(0.0, min(300.0, volume_pct)),
            "fade_in_ms": max(0, fade_in_ms),
            "fade_out_ms": max(0, fade_out_ms),
        }

    @staticmethod
    def _parse_profiles_payload(data):
        profiles = {}
        current_name = "Default"

        if isinstance(data, list):
            clips = []
            for clip in data:
                normalized = SoundpadApp._normalize_clip(clip)
                if normalized:
                    clips.append(normalized)
            profiles["Default"] = clips
        elif isinstance(data, dict) and isinstance(data.get("profiles"), dict):
            for name, clip_list in data["profiles"].items():
                if not isinstance(name, str) or not isinstance(clip_list, list):
                    continue
                clean_name = name.strip()
                if not clean_name:
                    continue
                clean_clips = []
                for clip in clip_list:
                    normalized = SoundpadApp._normalize_clip(clip)
                    if normalized:
                        clean_clips.append(normalized)
                profiles[clean_name] = clean_clips
            requested = str(data.get("current_profile", "Default")).strip()
            if requested:
                current_name = requested

        if not profiles:
            profiles = {"Default": []}
            current_name = "Default"

        if current_name not in profiles:
            current_name = sorted(profiles.keys())[0]
        return profiles, current_name

    def _load_profiles(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if not CONFIG_FILE.exists():
            self.profiles = {"Default": []}
            self.current_profile_name.set("Default")
            self.clips = self.profiles["Default"]
            return

        try:
            data = json.loads(CONFIG_FILE.read_text())
        except Exception:
            data = None

        profiles, current_name = self._parse_profiles_payload(data)
        self.profiles = profiles
        self.active_profile_name = current_name
        self.current_profile_name.set(current_name)
        self.clips = self.profiles[current_name]

    def _save_profiles(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "current_profile": self.active_profile_name,
            "profiles": self.profiles,
        }
        CONFIG_FILE.write_text(json.dumps(data, indent=2))
        self._backup_profiles_snapshot(data)

    def _backup_profiles_snapshot(self, data):
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        backup_path = BACKUP_DIR / f"profiles-{timestamp}.json"
        index = 2
        while backup_path.exists():
            backup_path = BACKUP_DIR / f"profiles-{timestamp}-{index}.json"
            index += 1
        backup_path.write_text(json.dumps(data, indent=2))

        backups = sorted(BACKUP_DIR.glob("profiles-*.json"))
        max_backups = max(1, int(self.backup_retention.get()))
        for old in backups[:-max_backups]:
            try:
                old.unlink()
            except Exception:
                pass

    def _save_clips(self):
        current = self.active_profile_name or "Default"
        self.profiles[current] = self.clips
        self._save_profiles()

    def _refresh_profile_selector(self):
        names = sorted(self.profiles.keys())
        self.profile_combo["values"] = names
        current = self.active_profile_name
        if current not in names and names:
            current = names[0]
            self.active_profile_name = current
            self.current_profile_name.set(current)
        else:
            self.current_profile_name.set(current)
        if current in self.profiles:
            self.clips = self.profiles[current]

    def on_profile_changed(self, _event=None):
        target = self.current_profile_name.get().strip()
        if target not in self.profiles:
            self.current_profile_name.set(self.active_profile_name)
            return
        self.switch_profile(target)

    def switch_profile(self, name):
        target = name.strip()
        if target not in self.profiles:
            return
        self.stop_playback()
        current = self.active_profile_name
        if current in self.profiles:
            self.profiles[current] = self.clips
        self.active_profile_name = target
        self.current_profile_name.set(target)
        self.clips = self.profiles[target]
        self.selected_index = None
        self._save_profiles()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Switched profile: {target}")

    def create_profile(self):
        name = simpledialog.askstring("New profile", "Profile name:", parent=self)
        if name is None:
            return
        profile = name.strip()
        if not profile:
            return
        if profile in self.profiles:
            messagebox.showerror("Profile exists", f"Profile '{profile}' already exists.")
            return
        self.profiles[profile] = []
        self.switch_profile(profile)

    def rename_profile(self):
        old = self.active_profile_name
        if old not in self.profiles:
            return
        new_name = simpledialog.askstring("Rename profile", "New profile name:", initialvalue=old, parent=self)
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or new_name == old:
            return
        if new_name in self.profiles:
            messagebox.showerror("Profile exists", f"Profile '{new_name}' already exists.")
            return
        self.profiles[new_name] = self.profiles.pop(old)
        self.active_profile_name = new_name
        self.current_profile_name.set(new_name)
        self.clips = self.profiles[new_name]
        self._save_profiles()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Renamed profile to: {new_name}")

    def delete_profile(self):
        name = self.active_profile_name
        if name not in self.profiles:
            return
        if len(self.profiles) <= 1:
            messagebox.showerror("Cannot delete", "At least one profile is required.")
            return
        if not messagebox.askyesno("Delete profile", f"Delete profile '{name}'?"):
            return
        del self.profiles[name]
        next_name = sorted(self.profiles.keys())[0]
        self.active_profile_name = next_name
        self.current_profile_name.set(next_name)
        self.clips = self.profiles[next_name]
        self.selected_index = None
        self._save_profiles()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Deleted profile: {name}")

    def export_profiles(self):
        default_name = f"arch-soundpad-profiles-{int(time.time())}.json"
        out_path = filedialog.asksaveasfilename(
            title="Export profiles",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not out_path:
            return
        payload = {
            "current_profile": self.active_profile_name,
            "profiles": self.profiles,
        }
        try:
            Path(out_path).write_text(json.dumps(payload, indent=2))
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))
            return
        self.status_text.set(f"Exported profiles: {Path(out_path).name}")

    def import_profiles(self):
        in_path = filedialog.askopenfilename(
            title="Import profiles",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not in_path:
            return
        try:
            data = json.loads(Path(in_path).read_text())
            imported_profiles, imported_current = self._parse_profiles_payload(data)
        except Exception as exc:
            messagebox.showerror("Import failed", f"Invalid file: {exc}")
            return

        replace = messagebox.askyesno(
            "Import profiles",
            "Replace existing profiles?\nYes = replace all\nNo = merge",
        )
        if replace:
            self.profiles = imported_profiles
            self.active_profile_name = imported_current
        else:
            for name, clips in imported_profiles.items():
                target = name
                suffix = 2
                while target in self.profiles:
                    target = f"{name}-{suffix}"
                    suffix += 1
                self.profiles[target] = clips
            if self.active_profile_name not in self.profiles:
                self.active_profile_name = sorted(self.profiles.keys())[0]

        self.current_profile_name.set(self.active_profile_name)
        self.clips = self.profiles[self.active_profile_name]
        self.selected_index = None
        self._save_profiles()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Imported profiles from: {Path(in_path).name}")

    def restore_backup(self):
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        in_path = filedialog.askopenfilename(
            title="Restore profile backup",
            initialdir=str(BACKUP_DIR),
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not in_path:
            return
        try:
            data = json.loads(Path(in_path).read_text())
            restored_profiles, restored_current = self._parse_profiles_payload(data)
        except Exception as exc:
            messagebox.showerror("Restore failed", f"Invalid backup file: {exc}")
            return

        self.stop_playback()
        self.profiles = restored_profiles
        self.active_profile_name = restored_current
        self.current_profile_name.set(self.active_profile_name)
        self.clips = self.profiles[self.active_profile_name]
        self.selected_index = None
        self._save_profiles()
        self._refresh_profile_selector()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Restored backup: {Path(in_path).name}")

    def open_restore_manager(self):
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        backups = sorted(BACKUP_DIR.glob("profiles-*.json"), reverse=True)
        if not backups:
            messagebox.showinfo("Restore Manager", "No backups found.")
            return

        dialog = tk.Toplevel(self)
        dialog.title("Restore Manager")
        dialog.transient(self)
        dialog.grab_set()
        dialog.geometry("780x420")

        root = ttk.Frame(dialog, padding=10)
        root.pack(fill=tk.BOTH, expand=True)

        listbox = tk.Listbox(root, font=("DejaVu Sans Mono", 10))
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(root, orient=tk.VERTICAL, command=listbox.yview)
        scroll.pack(side=tk.LEFT, fill=tk.Y)
        listbox.configure(yscrollcommand=scroll.set)

        details_var = tk.StringVar(value="Select a backup to see details.")
        details = ttk.Label(root, textvariable=details_var, justify=tk.LEFT, anchor="nw")
        details.pack(side=tk.RIGHT, fill=tk.BOTH, padx=(10, 0))

        summaries = []
        for path in backups:
            try:
                payload = json.loads(path.read_text())
                profiles, current = self._parse_profiles_payload(payload)
                clip_count = sum(len(v) for v in profiles.values())
                text = f"{path.name} | profiles={len(profiles)} clips={clip_count} current={current}"
                summaries.append((path, text, profiles, current, clip_count))
                listbox.insert(tk.END, text)
            except Exception:
                text = f"{path.name} | invalid"
                summaries.append((path, text, None, None, 0))
                listbox.insert(tk.END, text)

        def on_select(_event=None):
            sel = listbox.curselection()
            if not sel:
                return
            path, _, profiles, current, clip_count = summaries[sel[0]]
            if profiles is None:
                details_var.set(f"File: {path}\nStatus: invalid JSON")
                return
            names = ", ".join(sorted(profiles.keys()))
            details_var.set(
                f"File: {path}\nProfiles: {len(profiles)}\nTotal clips: {clip_count}\nCurrent: {current}\n\nNames:\n{names}"
            )

        def do_restore():
            sel = listbox.curselection()
            if not sel:
                return
            path, _, profiles, current, _ = summaries[sel[0]]
            if profiles is None:
                messagebox.showerror("Restore failed", "Selected backup is invalid.", parent=dialog)
                return
            self.stop_playback()
            self.profiles = profiles
            self.active_profile_name = current
            self.current_profile_name.set(self.active_profile_name)
            self.clips = self.profiles[self.active_profile_name]
            self.selected_index = None
            self._save_profiles()
            self._refresh_profile_selector()
            self._refresh_listbox()
            self._bind_hotkeys()
            self.status_text.set(f"Restored backup: {path.name}")
            dialog.destroy()

        listbox.bind("<<ListboxSelect>>", on_select)
        listbox.selection_set(0)
        on_select()

        row = ttk.Frame(dialog, padding=(10, 0, 10, 10))
        row.pack(fill=tk.X)
        ttk.Button(row, text="Restore Selected", command=do_restore).pack(side=tk.RIGHT)
        ttk.Button(row, text="Close", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))

    def _refresh_listbox(self):
        self.listbox.delete(0, tk.END)
        for idx, clip in enumerate(self.clips, start=1):
            label = clip.get("label") or Path(clip["path"]).stem
            hotkey = clip.get("hotkey", "").strip()
            hotkey_txt = f" [{hotkey}]" if hotkey else ""
            self.listbox.insert(tk.END, f"{idx:02d}. {label}{hotkey_txt}")

    def _on_select(self, _event):
        sel = self.listbox.curselection()
        self.selected_index = sel[0] if sel else None

    def _on_listbox_drag_start(self, event):
        idx = self.listbox.nearest(event.y)
        if 0 <= idx < len(self.clips):
            self._drag_start_index = idx

    def _on_listbox_drag_move(self, event):
        if self._drag_start_index is None:
            return
        target = self.listbox.nearest(event.y)
        if target == self._drag_start_index or target < 0 or target >= len(self.clips):
            return
        item = self.clips.pop(self._drag_start_index)
        self.clips.insert(target, item)
        self._drag_start_index = target
        self._refresh_listbox()
        self.listbox.selection_set(target)
        self.selected_index = target

    def _on_listbox_drag_end(self, _event):
        if self._drag_start_index is None:
            return
        self._drag_start_index = None
        self._save_clips()
        self._bind_hotkeys()
        self.status_text.set("Clip order updated")

    def add_clips(self):
        file_paths = filedialog.askopenfilenames(
            title="Select audio files",
            filetypes=[
                ("Audio files", "*.wav *.mp3 *.flac *.ogg *.m4a *.aac *.opus"),
                ("All files", "*.*"),
            ],
        )
        if not file_paths:
            return

        for path in file_paths:
            p = str(Path(path).expanduser())
            label = Path(p).stem
            self.clips.append(
                {
                    "label": label,
                    "path": p,
                    "hotkey": "",
                    "trim_start": 0.0,
                    "trim_end": 0.0,
                    "volume_pct": 100.0,
                    "fade_in_ms": 0,
                    "fade_out_ms": 0,
                }
            )

        self._save_clips()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set(f"Added {len(file_paths)} clip(s)")

    def _generate_waveform_preview(self, clip_path):
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        out = PREVIEW_DIR / "waveform.png"
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            clip_path,
            "-filter_complex",
            "aformat=channel_layouts=mono,showwavespic=s=640x120:colors=0x33AAFF",
            "-frames:v",
            "1",
            str(out),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            return None
        return out

    def edit_selected_clip(self):
        if self.selected_index is None:
            sel = self.listbox.curselection()
            if not sel:
                return
            self.selected_index = sel[0]
        if self.selected_index < 0 or self.selected_index >= len(self.clips):
            return
        clip = self.clips[self.selected_index]

        dialog = tk.Toplevel(self)
        dialog.title("Edit Clip")
        dialog.transient(self)
        dialog.grab_set()

        body = ttk.Frame(dialog, padding=12)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=f"Clip: {clip.get('label', Path(clip['path']).stem)}").pack(anchor="w")
        ttk.Label(body, text=clip["path"], foreground="#666").pack(anchor="w", pady=(0, 8))

        preview_path = self._generate_waveform_preview(clip["path"])
        if preview_path and preview_path.exists():
            try:
                self._wave_image = tk.PhotoImage(file=str(preview_path))
                ttk.Label(body, image=self._wave_image).pack(anchor="w", pady=(0, 8))
            except Exception:
                ttk.Label(body, text="Waveform preview unavailable").pack(anchor="w", pady=(0, 8))
        else:
            ttk.Label(body, text="Waveform preview unavailable").pack(anchor="w", pady=(0, 8))

        trim_start = tk.DoubleVar(value=float(clip.get("trim_start", 0.0) or 0.0))
        trim_end = tk.DoubleVar(value=float(clip.get("trim_end", 0.0) or 0.0))
        volume_pct = tk.DoubleVar(value=float(clip.get("volume_pct", 100.0) or 100.0))
        fade_in_ms = tk.IntVar(value=int(clip.get("fade_in_ms", 0) or 0))
        fade_out_ms = tk.IntVar(value=int(clip.get("fade_out_ms", 0) or 0))

        grid = ttk.Frame(body)
        grid.pack(fill=tk.X)
        labels = [
            ("Trim start (sec)", trim_start),
            ("Trim end (sec, 0=no end trim)", trim_end),
            ("Volume % (0-300)", volume_pct),
            ("Fade-in ms", fade_in_ms),
            ("Fade-out ms", fade_out_ms),
        ]
        for row, (text, var) in enumerate(labels):
            ttk.Label(grid, text=text).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(grid, textvariable=var, width=16).grid(row=row, column=1, sticky="w", padx=(8, 0), pady=2)

        def save():
            try:
                ts = max(0.0, float(trim_start.get()))
                te = max(0.0, float(trim_end.get()))
                vp = max(0.0, min(300.0, float(volume_pct.get())))
                fi = max(0, int(fade_in_ms.get()))
                fo = max(0, int(fade_out_ms.get()))
            except Exception:
                messagebox.showerror("Invalid values", "Please enter valid numbers.", parent=dialog)
                return
            if te > 0 and te <= ts:
                messagebox.showerror("Invalid trim", "Trim end must be greater than trim start.", parent=dialog)
                return
            clip["trim_start"] = ts
            clip["trim_end"] = te
            clip["volume_pct"] = vp
            clip["fade_in_ms"] = fi
            clip["fade_out_ms"] = fo
            self._save_clips()
            self._refresh_listbox()
            self.status_text.set("Clip settings updated")
            dialog.destroy()

        row = ttk.Frame(body)
        row.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(row, text="Save", command=save).pack(side=tk.RIGHT)
        ttk.Button(row, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))

    def remove_selected(self):
        if self.selected_index is None:
            return

        del self.clips[self.selected_index]
        self.selected_index = None
        self._save_clips()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set("Removed clip")

    def play_index(self, index):
        if index < 0 or index >= len(self.clips):
            return
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(index)
        self.listbox.activate(index)
        self.selected_index = index
        self.play_selected()

    def _clip_duration(self, clip_path):
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            clip_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            return None
        try:
            return float(result.stdout.strip())
        except Exception:
            return None

    def _build_audio_filters(self, clip, looping):
        filters = []
        trim_start = float(clip.get("trim_start", 0.0) or 0.0)
        trim_end = float(clip.get("trim_end", 0.0) or 0.0)
        if trim_start > 0 or trim_end > 0:
            if trim_end > trim_start > 0:
                filters.append(f"atrim=start={trim_start}:end={trim_end}")
            elif trim_start > 0:
                filters.append(f"atrim=start={trim_start}")
            elif trim_end > 0:
                filters.append(f"atrim=end={trim_end}")
            filters.append("asetpts=PTS-STARTPTS")

        per_clip_volume = max(0.0, min(3.0, float(clip.get("volume_pct", 100.0) or 100.0) / 100.0))
        global_volume = max(0.0, min(2.0, float(self.volume.get()) / 100.0))
        filters.append(f"volume={per_clip_volume * global_volume:.3f}")

        fade_in_ms = int(clip.get("fade_in_ms", 0) or 0)
        if fade_in_ms > 0:
            filters.append(f"afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}")

        fade_out_ms = int(clip.get("fade_out_ms", 0) or 0)
        if fade_out_ms > 0 and not looping:
            duration = self._clip_duration(clip["path"])
            if duration:
                if trim_start > 0:
                    duration = max(0.0, duration - trim_start)
                if trim_end > trim_start > 0:
                    duration = max(0.0, trim_end - trim_start)
                elif trim_end > 0:
                    duration = max(0.0, trim_end)
                fade_d = fade_out_ms / 1000.0
                fade_st = max(0.0, duration - fade_d)
                filters.append(f"afade=t=out:st={fade_st:.3f}:d={fade_d:.3f}")

        return ",".join(filters)

    def play_selected(self):
        if self.selected_index is None:
            sel = self.listbox.curselection()
            if not sel:
                return
            self.selected_index = sel[0]

        clip = self.clips[self.selected_index]
        clip_path = clip["path"]

        if not Path(clip_path).exists():
            self.status_text.set("Clip file missing")
            messagebox.showerror("File not found", clip_path)
            return

        self.stop_playback()
        looping = bool(self.loop_enabled.get())
        afilter = self._build_audio_filters(clip, looping)
        trim_start = float(clip.get("trim_start", 0.0) or 0.0)
        trim_end = float(clip.get("trim_end", 0.0) or 0.0)
        backend = self.playback_backend.get().strip().lower() or "ffmpeg"

        if backend == "mpv":
            if not shutil.which("mpv"):
                self.status_text.set("Error: mpv not found")
                messagebox.showerror("Missing dependency", "Install mpv or switch backend to ffmpeg.")
                return
            cmd = [
                "mpv",
                "--no-video",
                "--really-quiet",
                "--ao=pulse",
                f"--audio-device=pulse/{CLIP_SINK}",
            ]
            if looping:
                cmd.append("--loop-file=inf")
            if trim_start > 0:
                cmd.append(f"--start={trim_start}")
            if trim_end > 0:
                cmd.append(f"--end={trim_end}")
            if afilter:
                cmd.append(f"--af=lavfi=[{afilter}]")
            cmd.append(clip_path)
        elif backend == "pw-play":
            if not shutil.which("pw-play"):
                self.status_text.set("Error: pw-play not found")
                messagebox.showerror("Missing dependency", "Install pipewire-audio tools or switch backend to ffmpeg.")
                return
            if looping or trim_start > 0 or trim_end > 0:
                messagebox.showwarning("pw-play limitation", "Loop/trim not supported in pw-play backend. Falling back to ffmpeg.")
                backend = "ffmpeg"

        if backend == "ffmpeg":
            if not shutil.which("ffmpeg"):
                self.status_text.set("Error: ffmpeg not found")
                messagebox.showerror("Missing dependency", "Install ffmpeg")
                return
            cmd = [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
            ]
            if looping:
                cmd.extend(["-stream_loop", "-1"])
            else:
                # FFmpeg can close Pulse with audio still queued. Leave only
                # silence in the 50 ms output buffer when playback ends.
                afilter += ",apad=pad_dur=0.15"
            cmd.extend(["-i", clip_path])
            if afilter:
                cmd.extend(["-filter:a", afilter])
            cmd.extend(["-f", "pulse", "-buffer_duration", "50", "-device", CLIP_SINK, "out"])
        elif backend == "pw-play":
            cmd = ["pw-play", "--target", CLIP_SINK, clip_path]

        try:
            self.player_process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
        except Exception as exc:
            self.status_text.set("Failed to play clip")
            messagebox.showerror("Playback error", str(exc))
            return

        label = clip.get("label") or Path(clip_path).name
        self.status_text.set(f"Playing: {label}")
        self.after(300, self._poll_player)

    def _poll_player(self):
        if not self.player_process:
            return
        if self.player_process.poll() is None:
            self.after(300, self._poll_player)
            return
        if self.player_process.returncode not in (0, None):
            err = ""
            if self.player_process.stderr:
                try:
                    err = self.player_process.stderr.read().strip()
                except Exception:
                    err = ""
            self.status_text.set("Playback failed")
            if err:
                messagebox.showerror("Playback failed", err)
            else:
                messagebox.showerror("Playback failed", "ffmpeg exited with an error.")
            self.player_process = None
            return
        self.player_process = None
        self.status_text.set("Idle")

    def stop_playback(self):
        if self.player_process and self.player_process.poll() is None:
            self.player_process.terminate()
            try:
                self.player_process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.player_process.kill()
        self.player_process = None
        self.status_text.set("Stopped")

    def toggle_mic_mute(self):
        target = not self.mic_muted
        ok, msg = self.router.set_mic_mute(target)
        if not ok:
            messagebox.showerror("Mic mute failed", msg)
            return
        self.mic_muted = target
        self.mic_mute_button.configure(text="Unmute Mic" if self.mic_muted else "Mute Mic")
        self.status_text.set(msg)

    def toggle_speakers_mute(self):
        target = not self.speakers_muted
        if target:
            ok, msg = self.router.unload_monitor()
        else:
            ok, msg = self.router.ensure_local_monitor()
        if not ok:
            messagebox.showerror("Speaker mute failed", msg)
            return
        self.speakers_muted = target
        self.speakers_mute_button.configure(text="Unmute Speakers" if self.speakers_muted else "Mute Speakers")
        self.status_text.set(msg)

    def _suggest_default_hotkey(self):
        used = {clip.get("hotkey", "").strip().lower() for clip in self.clips if clip.get("hotkey")}
        for i in range(1, 10):
            candidate = f"Alt+{i}"
            if candidate.lower() not in used:
                return candidate
        return ""

    def _hotkey_to_tk_sequence(self, hotkey_text):
        raw = hotkey_text.strip()
        if not raw:
            return None
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if not parts:
            return None
        key_part = parts[-1]
        mods = []
        for mod in parts[:-1]:
            lower = mod.lower()
            if lower in ("ctrl", "control"):
                mods.append("Control")
            elif lower == "alt":
                mods.append("Alt")
            elif lower == "shift":
                mods.append("Shift")
            elif lower in ("super", "win", "mod4"):
                mods.append("Mod4")
            else:
                return None
        if len(key_part) == 1:
            key_name = key_part.lower()
        else:
            key_name = key_part
        chunks = mods + [f"Key-{key_name}"]
        return "<" + "-".join(chunks) + ">"

    def _hotkey_conflict_text(self, hotkey_text, selected_index):
        typed = hotkey_text.strip()
        if not typed:
            return ""
        if not self._hotkey_to_tk_sequence(typed):
            return "Invalid format"
        if typed.lower() == "alt+\\":
            return "Reserved by stop hotkey"
        if typed.lower() == self.ptt_hotkey.get().strip().lower():
            return "Conflicts with push-to-talk key"
        for idx, other in enumerate(self.clips):
            if idx == selected_index:
                continue
            if other.get("hotkey", "").strip().lower() == typed.lower():
                return f"Already used by clip #{idx + 1}"
        return "OK"

    def _prompt_hotkey(self, initial_value, selected_index):
        dialog = tk.Toplevel(self)
        dialog.title("Set clip hotkey")
        dialog.transient(self)
        dialog.grab_set()
        dialog.resizable(False, False)

        ttk.Label(dialog, text="Enter key bind (Alt+1, Ctrl+F, Super+1)").pack(anchor="w", padx=12, pady=(12, 6))
        value_var = tk.StringVar(value=initial_value)
        status_var = tk.StringVar(value="")
        entry = ttk.Entry(dialog, textvariable=value_var, width=32)
        entry.pack(fill=tk.X, padx=12)
        result = {"value": None}

        def refresh_status(*_args):
            status = self._hotkey_conflict_text(value_var.get(), selected_index)
            status_var.set(status if status else "Cleared")

        def save_and_close():
            typed = value_var.get().strip()
            status = self._hotkey_conflict_text(typed, selected_index)
            if typed and status != "OK":
                messagebox.showerror("Invalid hotkey", status, parent=dialog)
                return
            result["value"] = typed
            dialog.destroy()

        ttk.Label(dialog, textvariable=status_var, foreground="#444").pack(anchor="w", padx=12, pady=(6, 8))
        row = ttk.Frame(dialog)
        row.pack(fill=tk.X, padx=12, pady=(0, 12))
        ttk.Button(row, text="Save", command=save_and_close).pack(side=tk.RIGHT)
        ttk.Button(row, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))

        value_var.trace_add("write", refresh_status)
        refresh_status()
        entry.focus_set()
        dialog.wait_window()
        return result["value"]

    def set_selected_hotkey(self):
        if self.selected_index is None:
            sel = self.listbox.curselection()
            if not sel:
                messagebox.showinfo("No clip selected", "Select a clip first.")
                return
            self.selected_index = sel[0]

        clip = self.clips[self.selected_index]
        current = clip.get("hotkey", "")
        typed = self._prompt_hotkey(current, self.selected_index)
        if typed is None:
            return
        typed = typed.strip()
        if typed:
            for idx, other in enumerate(self.clips):
                if idx != self.selected_index and other.get("hotkey", "").strip().lower() == typed.lower():
                    other["hotkey"] = ""
                    break
        clip["hotkey"] = typed
        self._save_clips()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set("Hotkey updated")

    def clear_selected_hotkey(self):
        if self.selected_index is None:
            sel = self.listbox.curselection()
            if not sel:
                return
            self.selected_index = sel[0]
        self.clips[self.selected_index]["hotkey"] = ""
        self._save_clips()
        self._refresh_listbox()
        self._bind_hotkeys()
        self.status_text.set("Hotkey cleared")

    def refresh_input_sources(self):
        sources = self.router.list_input_sources()
        self.mic_source_combo["values"] = sources
        if self.selected_input_source.get() in sources:
            return
        if sources:
            self.selected_input_source.set(sources[0])
        else:
            self.selected_input_source.set("")

    def connect_selected_input_source(self):
        if self.push_to_talk_enabled.get():
            self.status_text.set("Push-to-talk is enabled; hold PTT key to route mic")
            self._save_settings()
            self._register_global_hotkeys()
            return
        source_name = self.selected_input_source.get().strip()
        if not source_name:
            messagebox.showerror("No source selected", "Select a mic source first.")
            return
        ok, msg = self.router.connect_input_source_to_soundpad(source_name)
        if not ok:
            messagebox.showerror("Mic route failed", msg)
            return
        self._save_settings()
        self.status_text.set(msg)

    def disconnect_input_source(self):
        self.ptt_pressed = False
        ok, msg = self.router.disconnect_input_source_from_soundpad()
        if not ok:
            messagebox.showerror("Mic route failed", msg)
            return
        self.status_text.set(msg)

    def auto_connect_default_input_source(self):
        chosen = self.selected_input_source.get().strip()
        if not chosen:
            chosen = self.router.get_default_source().strip()
        if not chosen:
            return
        available = set(self.router.list_input_sources())
        if chosen not in available:
            return
        self.selected_input_source.set(chosen)
        if self.push_to_talk_enabled.get():
            self._save_settings()
            self._register_global_hotkeys()
            self.status_text.set("Push-to-talk ready")
            return
        ok, msg = self.router.connect_input_source_to_soundpad(chosen)
        if ok:
            self._save_settings()
            self.status_text.set(msg)
        else:
            messagebox.showwarning("Mic route warning", msg)

    def toggle_push_to_talk(self):
        enabled = self.push_to_talk_enabled.get()
        self.ptt_pressed = False
        if enabled:
            self.router.disconnect_input_source_from_soundpad()
            if not self.global_hotkeys_enabled.get():
                self.status_text.set("Push-to-talk enabled, but global hotkeys are off")
            else:
                self.status_text.set("Push-to-talk enabled")
        else:
            self.auto_connect_default_input_source()
            self.status_text.set("Push-to-talk disabled")
        self._save_settings()
        self._register_global_hotkeys()

    def set_ptt_hotkey(self):
        typed = simpledialog.askstring(
            "Set PTT hotkey",
            "Enter push-to-talk key (examples: Ctrl+Alt+M, Super+V)",
            initialvalue=self.ptt_hotkey.get(),
            parent=self,
        )
        if typed is None:
            return
        typed = typed.strip()
        if not typed:
            return
        if not self._hotkey_to_tk_sequence(typed):
            messagebox.showerror("Invalid hotkey", "Use formats like Ctrl+Alt+M or Super+V.")
            return
        self.ptt_hotkey.set(typed)
        self.ptt_hotkey_label.configure(text=f"PTT key: {typed}")
        self._save_settings()
        self._register_global_hotkeys()
        self.status_text.set("PTT hotkey updated")

    def open_settings_dialog(self):
        dialog = tk.Toplevel(self)
        dialog.title("Settings")
        dialog.transient(self)
        dialog.grab_set()
        dialog.resizable(False, False)

        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        backend_var = tk.StringVar(value=self.playback_backend.get())
        profile_var = tk.StringVar(value=self.startup_profile.get() or self.active_profile_name)
        retention_var = tk.IntVar(value=int(self.backup_retention.get()))
        mute_var = tk.BooleanVar(value=bool(self.mute_speakers_on_startup.get()))

        ttk.Label(frame, text="Playback backend").grid(row=0, column=0, sticky="w", pady=4)
        backend_combo = ttk.Combobox(frame, textvariable=backend_var, state="readonly", values=["ffmpeg", "mpv", "pw-play"])
        backend_combo.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

        ttk.Label(frame, text="Startup profile").grid(row=1, column=0, sticky="w", pady=4)
        profile_combo = ttk.Combobox(frame, textvariable=profile_var, state="readonly", values=sorted(self.profiles.keys()))
        profile_combo.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))

        ttk.Label(frame, text="Backup retention count").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=retention_var, width=10).grid(row=2, column=1, sticky="w", pady=4, padx=(8, 0))
        ttk.Checkbutton(frame, text="Mute speakers on startup", variable=mute_var).grid(row=3, column=0, columnspan=2, sticky="w", pady=4)
        frame.columnconfigure(1, weight=1)

        def save():
            try:
                retention = max(1, int(retention_var.get()))
            except Exception:
                messagebox.showerror("Invalid value", "Backup retention must be a number >= 1.", parent=dialog)
                return
            self.playback_backend.set(backend_var.get().strip() or "ffmpeg")
            self.startup_profile.set(profile_var.get().strip())
            self.backup_retention.set(retention)
            self.mute_speakers_on_startup.set(bool(mute_var.get()))
            self._save_settings()
            self.status_text.set("Settings saved")
            dialog.destroy()

        row = ttk.Frame(frame)
        row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Button(row, text="Save", command=save).pack(side=tk.RIGHT)
        ttk.Button(row, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))

    def show_diagnostics(self):
        pactl_ok = shutil.which("pactl") is not None
        sinks = self.router._run(["pactl", "list", "short", "sinks"]).stdout if pactl_ok else ""
        sources = self.router._run(["pactl", "list", "short", "sources"]).stdout if pactl_ok else ""
        info = self.router._run(["pactl", "info"]).stdout if pactl_ok else ""
        sink_ok = SINK_NAME in sinks
        source_ok = SOURCE_NAME in sources
        mic_loop = self.router._find_mic_loop_module() if pactl_ok else None
        clip_loop = self.router._clip_route_id(SINK_NAME) if pactl_ok else None
        monitor_loop = self.router._clip_route_id("@DEFAULT_SINK@") if pactl_ok else None

        default_sink = ""
        default_source = ""
        for line in info.splitlines():
            if line.startswith("Default Sink:"):
                default_sink = line.split(":", 1)[1].strip()
            if line.startswith("Default Source:"):
                default_source = line.split(":", 1)[1].strip()

        text = (
            f"Active profile: {self.active_profile_name}\n"
            f"Profiles count: {len(self.profiles)}\n"
            f"Clips in profile: {len(self.clips)}\n"
            f"Global hotkeys enabled: {self.global_hotkeys_enabled.get()}\n"
            f"Global hotkeys active: {self.global_hotkeys_active}\n"
            f"Last hotkey conflicts: {', '.join(self.last_hotkey_conflicts) if self.last_hotkey_conflicts else 'none'}\n"
            f"Push-to-talk enabled: {self.push_to_talk_enabled.get()}\n"
            f"PTT key: {self.ptt_hotkey.get()}\n"
            f"PTT pressed: {self.ptt_pressed}\n"
            f"Playback backend: {self.playback_backend.get()}\n"
            f"Startup profile: {self.startup_profile.get() or '(active)'}\n"
            f"Backup retention: {self.backup_retention.get()}\n"
            f"Selected input source: {self.selected_input_source.get() or 'none'}\n"
            f"pactl available: {pactl_ok}\n"
            f"Virtual sink present ({SINK_NAME}): {sink_ok}\n"
            f"Virtual source present ({SOURCE_NAME}): {source_ok}\n"
            f"Mic loop module active: {bool(mic_loop)}\n"
            f"Clips routed to virtual mic: {bool(clip_loop)}\n"
            f"Speaker monitor module active: {bool(monitor_loop)}\n"
            f"Default sink: {default_sink or 'unknown'}\n"
            f"Default source: {default_source or 'unknown'}\n"
            f"Backups dir: {BACKUP_DIR}"
        )
        messagebox.showinfo("Diagnostics", text)

    def _on_close(self):
        self._save_clips()
        self.stop_playback()
        self.router.disconnect_input_source_from_soundpad()
        self.router.unload_monitor()
        if self.global_hotkeys_active:
            self.global_hotkeys.stop()
            self.global_hotkeys_active = False
        self.destroy()

def main():
    if "--headless-check" in sys.argv:
        return run_headless_check()
    app = SoundpadApp()
    app.mainloop()
    return 0


def run_headless_check():
    try:
        sample = {
            "current_profile": "Gaming",
            "profiles": {
                "Gaming": [{"label": "airhorn", "path": "/tmp/a.wav", "hotkey": "Alt+1"}],
                "Work": [{"path": "/tmp/b.wav"}],
            },
        }
        parsed_profiles, parsed_current = SoundpadApp._parse_profiles_payload(sample)
        assert parsed_current == "Gaming"
        assert "Gaming" in parsed_profiles and "Work" in parsed_profiles
        assert parsed_profiles["Work"][0]["label"] == "b"

        legacy = [{"label": "legacy", "path": "/tmp/c.wav"}]
        legacy_profiles, legacy_current = SoundpadApp._parse_profiles_payload(legacy)
        assert legacy_current == "Default"
        assert "Default" in legacy_profiles
        assert legacy_profiles["Default"][0]["label"] == "legacy"

        print("Headless check passed")
        return 0
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
