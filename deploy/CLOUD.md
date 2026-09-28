# Moving NK_Zynvero autopilot to Oracle Cloud (Always Free)

Everything runs on the server; the Mac is no longer needed at 12:30 PM.
Script writing = Groq (cloud). Voice, footage, rendering, upload = server.

## 1. Oracle account + server (browser)
1. Sign up at https://signup.oraclecloud.com  (card is for verification only; Always Free is not charged)
   - Home region: India West (Mumbai) or India South (Hyderabad). It cannot be changed later.
2. Menu > Compute > Instances > Create instance
   - Name: nk-zynvero
   - Image: Canonical Ubuntu 24.04 (aarch64)
   - Shape: Ampere > VM.Standard.A1.Flex, 2 OCPU, 12 GB   (shows "Always Free-eligible")
   - Networking: create new VCN, assign a public IPv4 address
   - SSH keys: "Paste public key" -> output of:  cat ~/.ssh/id_ed25519.pub   (Mac; create with ssh-keygen -t ed25519 if missing)
   - Boot volume: 100 GB
   - "Out of capacity"? retry later or try another availability domain.
3. Note the Public IP address.

## 2. Connect (Mac Terminal)
    ssh ubuntu@<PUBLIC_IP>

## 3. Get the code (on the server)
    git clone https://github.com/livestreamnaveen/nk-zynvero-shorts.git ~/purffle-shorts
    # username: livestreamnaveen   password: your GitHub personal access token
    bash ~/purffle-shorts/deploy/setup_server.sh

## 4. Copy the private files (Mac Terminal, NOT the server)
    cd ~/purffle-shorts
    ./autopilot/autopilot.sh stop                     # stop the Mac autopilot FIRST (never run both)
    scp .env token.json credentials.json ubuntu@<PUBLIC_IP>:~/purffle-shorts/
    scp -r data music ubuntu@<PUBLIC_IP>:~/purffle-shorts/

## 5. Server-specific settings (on the server)
    cd ~/purffle-shorts
    sed -i 's/^VIDEO_ENCODER=.*/VIDEO_ENCODER=libx264/; s/^PRESET=.*/PRESET=veryfast/' .env
    sed -i 's/^LLM_FALLBACKS=.*/LLM_FALLBACKS=groq:openai\/gpt-oss-20b/' .env    # no Ollama on the server
    purffle_shorts/venv/bin/python -m purffle_shorts doctor
    PYTHONWARNINGS=ignore purffle_shorts/venv/bin/python -m purffle_shorts make --source niche --no-upload

## 6. Switch on
    purffle_shorts/venv/bin/python deploy/refresh_topics.py      # test the daily gaming-topics refresh once
    sudo systemctl enable --now purffle-topics.timer             # runs it daily at 12:20 IST
    sudo systemctl enable --now purffle-shorts
    ./status.sh
    # Then disable the Mac-only Claude "Refresh NK_Zynvero gaming topics" scheduled task.

## Everyday
    ssh ubuntu@<PUBLIC_IP>
    cd ~/purffle-shorts && ./status.sh
    sudo systemctl restart purffle-shorts      # after any .env change
    tail -f data/logs/autopilot.log            # watch it work

## Roll back to the Mac
    ssh ubuntu@<PUBLIC_IP> 'sudo systemctl disable --now purffle-shorts'
    scp -r ubuntu@<PUBLIC_IP>:~/purffle-shorts/data ~/purffle-shorts/     # bring history back
    cd ~/purffle-shorts && ./autopilot/autopilot.sh start
