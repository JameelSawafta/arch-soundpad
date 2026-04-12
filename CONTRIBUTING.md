# Contributing

Thanks for contributing to `arch-soundpad`.

## Requirements

- Arch Linux (recommended for packaging flow)
- `python`, `tk`, `ffmpeg`, `pipewire-pulse`, `python-xlib`
- Optional: `mpv` (for alternate playback backend)

Install dependencies:

```bash
sudo pacman -Syu python tk ffmpeg pipewire pipewire-pulse python-xlib mpv
```

## Development Setup

```bash
git clone https://github.com/JameelSawafta/arch-soundpad.git
cd arch-soundpad
./run.sh
```

## Before You Open a PR

Run local checks:

```bash
./smoke_test.sh
```

Headless check only:

```bash
python3 soundpad_app.py --headless-check
```

## Coding Guidelines

- Keep changes focused and small.
- Preserve existing behavior unless change is intentional and documented.
- Prefer explicit error handling with user-facing messages for audio/routing failures.
- For UI changes, ensure usability on small screens.
- Avoid introducing new runtime dependencies unless necessary.

## Commit Guidelines

- Use clear commit messages with intent.
- Example:
  - `Fix profile switching state overwrite`
  - `Add restore manager with backup metadata`

## Pull Request Checklist

- [ ] Code builds/runs locally
- [ ] `./smoke_test.sh` passes
- [ ] README updated for any user-facing behavior changes
- [ ] Packaging files updated if needed (`PKGBUILD`, `.SRCINFO`)

## Release Process (Maintainer)

1. Bump version in `PKGBUILD` (`pkgver`/`pkgrel` as needed).
2. Regenerate `.SRCINFO`:

```bash
makepkg --printsrcinfo > .SRCINFO
```

3. Commit and push to GitHub.
4. Tag release:

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

5. Update AUR package repo to new source checksum/version.

## AUR Maintainer Notes

- Current AUR package source should point to GitHub release tarball.
- After editing `PKGBUILD`, always regenerate `.SRCINFO` before pushing.

