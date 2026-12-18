# tradekit Fedora packaging

This directory contains Fedora/RPM packaging artifacts for tradekit.

The RPM is named **`tradekit-cli`**, matching the Python distribution (`tradekit` on PyPI
is an unrelated project, #30). The command, config paths and units are still `tradekit`,
and the spec `Provides: tradekit`, so `dnf install tradekit` and upgrades from the old
package keep working.

## Files

| File | Purpose |
|------|---------|
| `tradekit-cli.spec` | RPM spec — `rpmbuild -ba` source. Targets Fedora 44+ (Python 3.14). |
| `tradekit.conf.example` | Default config skeleton, installed to `/etc/tradekit/`. |
| `tradekit-groups-daily.service` | systemd user service: runs `tradekit groups --diff auto`. |
| `tradekit-groups-daily.timer` | systemd user timer: 22:45 UTC daily (post US close). |
| `tradekit-putcall-daily.service` | systemd user service: runs `tradekit putcall record SPX SPY`. |
| `tradekit-putcall-daily.timer` | systemd user timer: 22:15 UTC on weekdays (after the 16:30 ET final volume). |
| `quadlet/Containerfile` | Image for running tradekit under Podman (build from the repo root). |
| `quadlet/tradekit-putcall.container` | Podman quadlet: the put/call recorder in a container, key from a Podman secret. |
| `quadlet/tradekit-putcall.timer` | Timer for the quadlet: the same weekday schedule. |

## Local build (Fedora or WSL Fedora)

```bash
# 1. Install build tooling
sudo dnf install -y rpm-build rpmdevtools rpm-build-python pyproject-rpm-macros

# 2. Set up rpmbuild tree (one-time)
rpmdev-setuptree

# 3. Create source tarball matching Source0 in the spec (for v0.7.0). The file is named
#    after the package, but its top directory after the repo, as GitHub's tarball is.
git archive --prefix=tradekit-0.7.0/ -o ~/rpmbuild/SOURCES/tradekit-cli-0.7.0.tar.gz HEAD

# 4. Build
rpmbuild -ba packaging/tradekit-cli.spec

# 5. Install the result
sudo dnf install ~/rpmbuild/RPMS/noarch/tradekit-cli-0.7.0-1.fc44.noarch.rpm
```

Verify:
```bash
which tradekit              # → /usr/bin/tradekit
tradekit --help             # full command list
tradekit groups --help      # confirms Finviz Elite integration installed
ls /etc/tradekit/           # tradekit.conf.example present
ls /etc/bash_completion.d/  # tradekit completion present
```

## COPR build + distribution

[COPR](https://copr.fedorainfracloud.org/) is the right channel for distributing
this RPM since `finvizfinance` and `ta` aren't yet in official Fedora repos
(they're vendored — see `src/tradekit/_vendor/`).

### One-time setup

1. Create the COPR project at https://copr.fedorainfracloud.org/coprs/davdunc/tradekit/
   - Chroots: `fedora-44-x86_64` (and `fedora-rawhide-x86_64` if you want bleeding-edge)
   - Build options: enable network access (needed for `pyproject_buildrequires` if any pip-resolved deps slip through)

2. Install + configure `copr-cli`:
   ```bash
   sudo dnf install copr-cli
   # Get your token from https://copr.fedorainfracloud.org/api/ — paste into ~/.config/copr
   ```

### Build a release

```bash
# After tagging v0.1.0 on GitHub:
copr-cli build davdunc/tradekit \
    https://github.com/davdunc/tradekit/archive/v0.1.0.tar.gz
```

### Auto-build on git push (optional, requires .copr.yml)

When ready to automate, add `.copr.yml` at the repo root pointing the Webhook
build to `packaging/tradekit-cli.spec`. COPR will rebuild on every push or tag.

### User install via COPR

```bash
sudo dnf copr enable davdunc/tradekit
sudo dnf install tradekit-cli     # `dnf install tradekit` also works (Provides: tradekit)
```

## Why no `/etc/profile.d/tradekit.sh`?

Per Fedora Packaging Guidelines, applications shipped to `/usr/bin/` are
already on the default `PATH` for all login shells — adding a profile.d script
to manipulate PATH would be redundant and noisy. Tradekit follows that
convention:

- Binary: `/usr/bin/tradekit` (auto-on-PATH)
- Bash completion: `/etc/bash_completion.d/tradekit` (auto-loaded)
- User config: `~/.config/tradekit/tradekit.conf` (override `/etc/tradekit/`)
- Secrets: read from `$HOME/.env` or shell environment, never `/etc/`

## Vendored dependencies

`finvizfinance` (1.3.0) and `ta` (0.11.0) are vendored at
`src/tradekit/_vendor/` because they are not yet in Fedora repos. The spec
declares them as `Provides: bundled(python3-finvizfinance) = 1.3.0` etc. per
[FPG bundling rules](https://docs.fedoraproject.org/en-US/packaging-guidelines/#bundling).

When either lands in Fedora, drop the vendor copy and convert the bundling
declaration to a `Requires:` line.

## Systemd timer

The `tradekit-groups-daily.timer` is installed as a **user** unit (not system)
because it writes to `$XDG_DATA_HOME/tradekit/`. To activate after install:

```bash
systemctl --user daemon-reload
systemctl --user enable --now tradekit-groups-daily.timer
systemctl --user list-timers | grep tradekit       # confirm scheduled
```

### Daily put/call recorder

`tradekit-putcall-daily.timer` records the SPX and SPY put/call ratios once each weekday after
the close. Holidays need no calendar: `tradekit putcall record` asks Massive for market status
and exits 0 on a closed day. The key comes from `MASSIVE_API_KEY` in `$HOME/.env`, as for every
Massive command.

```bash
systemctl --user enable --now tradekit-putcall-daily.timer
tradekit putcall show SPX                          # stored days with 5- and 10-day averages
```

Run it from a container instead with the quadlet in `quadlet/` (pick one, not both):

```bash
podman build -t localhost/tradekit:latest -f packaging/quadlet/Containerfile .
printf %s "$MASSIVE_API_KEY" | podman secret create massive_api_key -
mkdir -p ~/.config/containers/systemd ~/.config/systemd/user ~/.local/share/tradekit
cp packaging/quadlet/tradekit-putcall.container ~/.config/containers/systemd/
cp packaging/quadlet/tradekit-putcall.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tradekit-putcall.timer
```
