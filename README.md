# Macy's Polo Ralph Lauren Markdown Tracker (iPhone PWA + Push Alerts)

Get instant iPhone lock-screen notifications whenever Men's or Women's **Polo Ralph Lauren** items on Macy's hit **Last Act**, **Clearance**, or a big sale—filtered strictly to sizes **S, M, L, and XL**—with zero Mac and zero Apple Developer fee.

## 5-Minute Setup (All from your iPhone or Browser)

1. **Install the free `ntfy` app on your iPhone** from the App Store.
   - Open `ntfy`, tap **+**, and subscribe to a unique private topic name (for example: `macys-polo-yourname-7391`).
2. **Create a free GitHub repository** (e.g., `macys-polo-drops`) and upload all files from this folder (including `.github/workflows/check_macys.yml`).
3. **Add your ntfy topic**:
   - Either edit `config.json` and replace `"CHANGE-ME-macys-polo-drops"` with your topic name, **or** add it as a GitHub Repository Secret named `NTFY_TOPIC` (Settings -> Secrets and variables -> Actions).
4. **Enable GitHub Pages** (Settings -> Pages -> Deploy from branch `main` / `/ (root)`).
   - Open your new GitHub Pages URL in Safari on your iPhone -> tap **Share** -> **Add to Home Screen**.
5. **Test it immediately**: Go to your repo's **Actions** tab -> click **Check Macy's Polo Ralph Lauren Markdowns** -> **Run workflow**.

From then on, GitHub runs `monitor.py` automatically every 30 minutes, pushes instant alerts to your iPhone with the item name, price, % off, Last Act/Clearance tag, available S–XL sizes, and clickable Macy's link, and keeps your iPhone Home Screen app updated with `deals.json`.
