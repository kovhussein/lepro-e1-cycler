# Lepro E1 Automatic Theme Cycler (GitHub Actions)

Automatically rotates your **Lepro E1** light themes on a schedule using **GitHub Actions** — no Raspberry Pi, Home Assistant, or always-on computer needed.

Pairs great with **Alexa**: let Alexa turn your Lepro E1 **on at sunset and off at bedtime**, while GitHub Actions automatically switches themes every 15 minutes *only while the lights are on* (`LEPRO_ONLY_WHEN_ON=true`).

---

## Step 1: Create a Second Lepro Account (Important!)

Lepro only allows **one active login session per account**. If GitHub Actions logs into your primary account, it will log you out of the Lepro app on your phone.

1. In the **Lepro app**, register a second free account using a different email address (in the same region as your main account) and sign in once.
2. Sign back into your **primary account** → **Me → Share → +** → enter the second email → select your **Lepro E1** → **Share**.
3. Sign into the **second account** → **Me → Inbox (top right)** → **Accept** the invite and confirm the E1 appears.
4. Sign back into your primary account on your phone. Use the **second account** for GitHub Actions.

---

## Step 2: Save Favorite Themes in the Lepro App

Open your Lepro E1 in the Lepro app and save the dynamic / AI / holiday themes you want to rotate into your **Favorites** (saved scenes).

> **Note for shared accounts:** Some Lepro shared accounts return error `-904` when listing saved scenes from the cloud, even though they can still *play* any scene payload. If that happens when you run `--list`, run this once locally using your primary account:
> ```bash
> LEPRO_EMAIL="primary@example.com" LEPRO_PASSWORD="..." python3 lepro_cycler.py --export-themes themes.json
> ```
> Commit the generated `themes.json` to your repo (it contains only lighting pattern strings, no credentials), and your second account will cycle all of them without needing scene-list permissions!

You can also hand-edit `themes.json` with solid hex colors or tunable whites if desired:
```json
[
  {"name": "Warm White", "kelvin": 2700, "brightness": 800},
  {"name": "Crimson", "hex": "#DC143C", "brightness": 1000},
  {"name": "Ocean Blue", "hex": "#0066FF", "brightness": 1000}
]
```

---

## Step 3: Test Locally on Your Mac (Optional but Recommended)

```bash
cd ~/Desktop/lepro-e1-cycler
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# List your devices and saved themes
LEPRO_EMAIL="your-second@example.com" LEPRO_PASSWORD="your-password" python3 lepro_cycler.py --list

# Test cycling to the next theme right now (--force runs even if currently off)
LEPRO_EMAIL="your-second@example.com" LEPRO_PASSWORD="your-password" python3 lepro_cycler.py --force
```

---

## Step 4: Push to GitHub & Add Secrets

1. Create a new **private** GitHub repository (e.g., `lepro-e1-cycler`).
2. Push this folder to GitHub:
   ```bash
   cd ~/Desktop/lepro-e1-cycler
   git init
   git add .
   git commit -m "Initial Lepro E1 theme cycler"
   git branch -M main
   git remote add origin https://github.com/<YOUR-USERNAME>/lepro-e1-cycler.git
   git push -u origin main
   ```
3. In your GitHub repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `LEPRO_EMAIL` — your second Lepro account email
   - `LEPRO_PASSWORD` — your second Lepro account password
4. Go to the **Actions** tab → **Cycle Lepro E1 Themes** → **Run workflow**:
   - First choose `action: list` to verify GitHub Actions sees your E1 and themes.
   - Then choose `action: cycle` (with `force: true` if the lights are currently off) to test switching themes!

---

## Customizing Schedule & Behavior

Edit `.github/workflows/cycle-themes.yml`:

| Setting | Default | What it does |
| --- | --- | --- |
| `cron` | `*/15 * * * *` | How often to switch themes (every 15 min). Use `*/30 * * * *` for every 30 min, or `0 * * * *` for hourly. |
| `LEPRO_ONLY_WHEN_ON` | `"true"` | Skips switching when the E1 is OFF (so Alexa/Lepro schedules handle on/off). Set `"false"` to always turn on. |
| `LEPRO_MODE` | `"sequential"` | `"sequential"` advances to the next theme in order; `"random"` picks a random different theme each time. |
| `LEPRO_THEMES` | `""` | Comma-separated subset of theme names to cycle (e.g. `"Christmas,Aurora,Sunset"`). Blank = all themes. |
| `LEPRO_ACTIVE_HOURS` | `""` | Optional local window (e.g. `"17:00-23:30"` or `"18:00-01:00"`). Outside this window the job exits immediately. |
| `LEPRO_TIMEZONE` | `"America/New_York"` | Timezone used with `LEPRO_ACTIVE_HOURS` (IANA format like `America/Los_Angeles`, `Europe/London`). |
| `LEPRO_BRIGHTNESS` | `""` | Optional brightness override (`10`–`100`). Blank = keep each theme's saved brightness. |

> **GitHub Actions Free Tier Note:** Private repos get **2,000 free minutes/month**. Each run takes ~20 seconds, so running every 15 minutes 24/7 uses ~960 min/month (well within the free tier), and setting `LEPRO_ACTIVE_HOURS` brings it down even further. Also note GitHub disables scheduled workflows after 60 days of no repo commits unless re-enabled in the Actions tab.
