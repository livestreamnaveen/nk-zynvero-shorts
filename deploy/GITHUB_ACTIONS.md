# NK_Zynvero on GitHub Actions (free, no Mac, no server)

GitHub runs `.github/workflows/autopilot.yml` every day right after YouTube's quota reset
(12:40 IST in summer, 13:40 IST in winter). Each run: refresh gaming topics (Groq) -> make today's Shorts ->
upload as Private with a scheduled publish time -> save `data/history.db` + `topics.txt` back to the repo.
Free: GitHub Free includes 2,000 min/month for private repos; this uses ~900. No card = never billed.

## One-time setup (Mac Terminal, in ~/purffle-shorts)

1. Add 3 secrets (repo on github.com -> Settings -> Secrets and variables -> Actions -> New repository secret).
   Copy each file to the clipboard, paste it as the secret value, then clear the clipboard:
       pbcopy < .env               # Name: ENV_FILE
       pbcopy < token.json         # Name: YT_TOKEN_JSON
       pbcopy < credentials.json   # Name: YT_CLIENT_SECRETS
       pbcopy < /dev/null          # clear clipboard
2. Stop the Mac autopilot (only one machine may run it):
       ./autopilot/autopilot.sh stop
3. Push the workflow, music and history:
       rm -f .git/index.lock
       git rm -q --cached .github/workflows/ci.yml 2>/dev/null; rm -f .github/workflows/ci.yml
       git add -A
       git status --short          # must NOT list .env, token.json or credentials.json
       git commit -m "Run autopilot on GitHub Actions"
       git push
4. Test: github.com -> repo -> Actions -> "NK_Zynvero autopilot" -> Run workflow -> tick "TEST ONLY" -> Run.
   When it's green (~5 min), open the run -> Artifacts -> test-video-N -> download and watch.

## Daily use
- Status: Actions tab (each run's log), or on the Mac: `git pull && ./status.sh`
- Extra video now: Actions -> Run workflow (optionally a topic / count). Only uses leftover daily quota.
- Add topics: edit topics.txt on github.com (MY TOPICS section) or edit on the Mac and push.
- Add music: put .mp3 in music/ and push (or Upload files on github.com).
- Minutes used: github.com -> Settings -> Billing and plans -> Usage.
- Never run the Mac autopilot while this workflow is enabled. Always `git pull` on the Mac before editing.

## Switch back to the Mac
Actions -> NK_Zynvero autopilot -> "..." -> Disable workflow; then on the Mac:
`git pull && ./autopilot/autopilot.sh start`
