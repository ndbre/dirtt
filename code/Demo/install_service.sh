#!/bin/bash
# Start dirtt.py at boot, inside tmux, on this Pi.
#
#   source ~/soil/venv/bin/activate        # first, so the service uses the venv's python
#   ./install_service.sh rover             # on the rover Pi   (base on the base Pi)
#
# Then:  tmux attach -t dirtt          watch it / use the keyboard (leave: Ctrl+B, then D)
#        sudo systemctl stop dirtt-demo     stop it (e.g. to run rover.py by hand)
#        sudo systemctl disable dirtt-demo  don't start it at boot any more
set -e
ROLE="$1"
if [ "$ROLE" != base ] && [ "$ROLE" != rover ]; then
    echo "usage: $0 base|rover"
    exit 1
fi
DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python3)"
ME="$(id -un)"
echo "dirtt.py $ROLE from $DIR, python $PY, user $ME"

command -v tmux >/dev/null || sudo apt-get install -y tmux

# Two programs can't share the LoRa Bonnet: turn off the older services if they're on.
for old in dirtt-rover dirtt-base; do
    if systemctl is-enabled --quiet "$old" 2>/dev/null; then
        sudo systemctl disable --now "$old"
        echo "turned off $old (it would fight over the radio). Undo: sudo systemctl enable --now $old"
    fi
done

AFTER="network.target"
WANTS=""
if [ "$ROLE" = rover ]; then
    sudo systemctl enable --now pigpiod || echo "WARNING: pigpiod didn't start: no motor control"
    AFTER="network.target pigpiod.service"
    WANTS="Wants=pigpiod.service"
fi

sudo tee /etc/systemd/system/dirtt-demo.service >/dev/null <<EOF
[Unit]
Description=D.I.R.T.T. demo menu ($ROLE)
After=$AFTER
$WANTS

[Service]
Type=forking
User=$ME
WorkingDirectory=$DIR
ExecStart=/usr/bin/tmux new-session -d -s dirtt "cd '$DIR' && while true; do '$PY' dirtt.py $ROLE; echo 'dirtt.py stopped. Restarting in 3 s (Ctrl+C now to leave it stopped).'; sleep 3; done"
ExecStop=/usr/bin/tmux kill-session -t dirtt
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable dirtt-demo
sudo systemctl restart dirtt-demo
sleep 2
systemctl --no-pager --lines=0 status dirtt-demo || true
echo
echo "Running. Watch it with:  tmux attach -t dirtt   (leave: Ctrl+B, then D)"
