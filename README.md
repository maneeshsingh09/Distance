# Dynamic Duo Cleaner Mileage Calculator

This Streamlit app calculates cleaner mileage from BookingKoala CSV exports using Google Maps API verified driving distances.

## What it counts

- Counts only same-day job-to-job travel for each cleaner.
- Does not count cleaner home to first job.
- Does not count last job back to cleaner home.
- Does not count overnight jumps between days.
- Expands team jobs so every cleaner assigned to a booking gets their own mileage sequence.
- Flags overlapping BookingKoala times for review.
- Exports cleaner totals and leg-by-leg audit CSVs.

## Files

- `app.py` — the Streamlit app
- `requirements.txt` — packages needed by Streamlit Cloud or local Python
- `.streamlit/secrets.example.toml` — example secrets file
- `.gitignore` — prevents secrets from being uploaded to GitHub

## Google setup

You can use either:

1. Distance Matrix API — simplest setup and default in the app.
2. Routes API / Compute Route Matrix — newer routing API option.

In Google Cloud:

1. Create or open your Google Cloud project.
2. Enable billing.
3. Enable **Distance Matrix API** if using the default option, or **Routes API** if using the Routes option.
4. Create an API key.
5. Add API restrictions so the key can only call the API you are using.
6. Add budget/quota limits to avoid surprise charges.

## Run locally

```bash
cd dynamic_duo_mileage_app
python -m venv .venv
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
mkdir .streamlit
copy .streamlit\secrets.example.toml .streamlit\secrets.toml
notepad .streamlit\secrets.toml
streamlit run app.py
```

Mac/Linux:

```bash
source .venv/bin/activate
pip install -r requirements.txt
mkdir -p .streamlit
cp .streamlit/secrets.example.toml .streamlit/secrets.toml
nano .streamlit/secrets.toml
streamlit run app.py
```

Paste your real key inside `.streamlit/secrets.toml`:

```toml
GOOGLE_MAPS_API_KEY = "your_real_key_here"
APP_PASSWORD = "your_private_password"
```

## Deploy on Streamlit Cloud

1. Create a GitHub repository.
2. Upload `app.py`, `requirements.txt`, `.gitignore`, and `.streamlit/secrets.example.toml`.
3. Do **not** upload `.streamlit/secrets.toml`.
4. Go to Streamlit Cloud and create a new app from your GitHub repo.
5. In the Streamlit app settings, open **Secrets**.
6. Add:

```toml
GOOGLE_MAPS_API_KEY = "your_real_key_here"
APP_PASSWORD = "your_private_password"
```

7. Save and redeploy.

## How to use

1. Open the app.
2. Upload the BookingKoala CSV.
3. Confirm the detected columns and job order.
4. Click **Calculate Google-verified miles**.
5. Download:
   - cleaner totals CSV
   - leg-by-leg audit CSV

## Important safety note

If you deploy this publicly, keep `APP_PASSWORD` turned on. Otherwise anyone with the app link could upload files and consume your Google Maps API quota.
