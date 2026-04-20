# MIT Sloan Professional Headshot Downloader

Hosted web app for downloading authorized ED Collier Photography headshot albums as a single ZIP.

## What It Does

- asks users for the album URL
- asks users for the album password
- downloads the authorized photos from ED Collier Photography / ShootProof
- packages the album into one ZIP
- returns that ZIP through the browser

## Local Development

Backend requirements:

```bash
export POLYCLAW_SHOOTPROOF_DEFAULT_EMAIL='your@email.com'
```

Frontend:

```bash
cd frontend
npm install
npm run build
```

Backend:

```bash
PYTHONPATH=src gunicorn --bind 127.0.0.1:8000 wsgi:app
```

Then open `http://127.0.0.1:8000/`.

## Render Deployment

This repo includes:

- `Dockerfile`
- `render.yaml`
- `wsgi.py`

Deploy on Render by connecting the repository and setting:

- `POLYCLAW_SHOOTPROOF_DEFAULT_EMAIL`

Render will return a public `onrender.com` URL after deployment.
