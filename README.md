# Arch Soundpad (dwm-friendly)

Soundpad-like app for Arch Linux with GUI, virtual mic routing, profiles, and hotkeys.

## Features

- Play sound clips into virtual mic: `soundpad_mic`
- Real mic + effects mixed to same virtual input
- Use **Unmute Speakers** to hear clips locally without hearing your own microphone.
- Per-clip hotkeys (global X11 support)
- Clip editor: trim, per-clip volume, fade-in/out, waveform preview
- Drag-and-drop clip reordering
- Profiles: create/rename/delete/switch
- Profile export/import JSON
- Restore manager for backups
- Push-to-talk routing with configurable key
- Diagnostics panel
- Settings: backend, startup profile, startup speaker mute, backup retention
- Playback backends: `ffmpeg` (default), `mpv`, `pw-play`

## Dependencies (Arch)

```bash
sudo pacman -Syu python tk ffmpeg pipewire pipewire-pulse python-xlib
```

Optional:

```bash
sudo pacman -S mpv
```

## Run

```bash
cd /home/jameel-sawafta/temp/arch-soundpad
./run.sh
```

## Desktop Install

```bash
cd /home/jameel-sawafta/temp/arch-soundpad
./install.sh
```

## Usage

1. Add clips.
2. Set app input in Discord/OBS/games to `soundpad_mic`.
3. Choose mic source and connect (or use PTT mode).
4. Play clips, assign hotkeys, manage profiles.

## Hotkeys

- `Enter`: Play selected clip
- `Delete`: Remove selected clip
- `Alt+\`: Stop playback
- Clip hotkeys: user-defined
- Global hotkeys require X11 + `python-xlib`

## Profiles / Backups

- Profiles stored in `~/.config/arch-soundpad/clips.json`
- Settings stored in `~/.config/arch-soundpad/settings.json`
- Backups in `~/.config/arch-soundpad/backups/`

## AUR

Install:

```bash
yay -S arch-soundpad
```

Manual:

```bash
git clone https://aur.archlinux.org/arch-soundpad.git
cd arch-soundpad
makepkg -si
```

## Local Checks

```bash
cd /home/jameel-sawafta/temp/arch-soundpad
./smoke_test.sh
```

Headless:

```bash
python3 /home/jameel-sawafta/temp/arch-soundpad/soundpad_app.py --headless-check
```

## License

MIT
