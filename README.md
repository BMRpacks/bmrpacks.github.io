# BMR Packs website

Free site at **https://bmrpacks.github.io**. It updates by itself about every 10 minutes:
anything posted as a `.mcpack` / `.mcaddon` / `.zip` in the 4 pack channels shows up in the matching tab.
If a screenshot is posted in the **same message** as the pack, it becomes the pack's preview picture.

## Step 1: Discord bot (5 min)
1. https://discord.com/developers/applications → **New Application** → name it `BMR Packs`.
2. **Bot** (left menu) → **Reset Token** → copy it and keep it secret (don't post it anywhere, not even to Claude).
   Scroll down and turn ON **Message Content Intent** → Save.
3. **OAuth2 → URL Generator** → tick `bot` → permissions `View Channels` + `Read Message History`
   → open the link at the bottom → add it to the BMR server.
4. Make sure the bot can see Mucuh's-Packs, Bass's-Packs, Rose's-Packs and Creators-tpacks.

## Step 2: Channel IDs
Discord → User Settings → Advanced → **Developer Mode** ON.
Right-click each pack channel → **Copy Channel ID**, and paste them into `site/config.json`
in place of `PUT_..._HERE` (keep the quotes).

## Step 3: GitHub (free hosting)
1. Make a free account at https://github.com. Then click your profile picture → **Your organizations**
   → **New organization** → Free → name it **bmrpacks**. (That name is what gives you `bmrpacks.github.io`.)
2. In the bmrpacks organization: **New repository** → name it exactly **`bmrpacks.github.io`** → Public → Create.
3. **Add file → Upload files** → drag in everything from this folder (`.github`, `scripts`, `site`, `README.md`) → Commit.
   If the `.github` folder doesn't upload (it's hidden on some PCs): **Add file → Create new file**,
   type `.github/workflows/sync.yml` as the name and paste the contents of that file.
4. Repo **Settings → Secrets and variables → Actions → New repository secret**:
   Name `DISCORD_TOKEN`, value = your bot token.
5. Repo **Settings → Pages** → Source: **GitHub Actions**.
6. **Actions** tab → enable workflows if asked → **Sync packs from Discord** → **Run workflow**.

After about a minute the site is live at **https://bmrpacks.github.io**.

## Later: your own domain bmrpacks.com (~$10-11/year)
1. Buy `bmrpacks.com` (Cloudflare Registrar is cheapest and doesn't raise the price later).
2. Repo **Settings → Pages → Custom domain** → type `bmrpacks.com` → Save, tick **Enforce HTTPS** once it's ready.
3. At your domain's DNS add: 4 `A` records for `@` → `185.199.108.153`, `185.199.109.153`,
   `185.199.110.153`, `185.199.111.153`, and a `CNAME` for `www` → `bmrpacks.github.io`.

## Changing things
- Names, colours, text, Discord invite button: `site/config.json`.
- Logo: replace `site/assets/logo.png` (transparent PNG works best).
- Remove packs from the site when their message is deleted: Settings → Secrets and variables → Actions →
  **Variables** → `REMOVE_DELETED` = `true`.
- Update right now instead of waiting: Actions → Sync packs from Discord → **Run workflow**.
- GitHub pauses the 10-minute check if the repo has no activity for 60 days; press **Run workflow** once to restart it.
