#!/bin/bash
# One-time setup on the Oracle Cloud Ubuntu server (ARM). Run as the default 'ubuntu' user:
#   bash ~/purffle-shorts/deploy/setup_server.sh
set -euo pipefail
cd ~/purffle-shorts
echo "== system packages"
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip python3-dev git sqlite3 fonts-dejavu-core libass9 tzdata build-essential
sudo timedatectl set-timezone Asia/Kolkata
echo "== python environment"
python3 -m venv purffle_shorts/venv
purffle_shorts/venv/bin/pip install --upgrade pip wheel
purffle_shorts/venv/bin/pip install -e .
mkdir -p data/logs music output_videos
echo "== service"
sudo cp deploy/purffle-shorts.service deploy/purffle-topics.service deploy/purffle-topics.timer /etc/systemd/system/
sudo systemctl daemon-reload
echo
echo "Setup done. Next: copy .env, token.json, credentials.json, data/ and music/ from the Mac (see deploy/CLOUD.md),"
echo "then:  purffle_shorts/venv/bin/python -m purffle_shorts doctor"
