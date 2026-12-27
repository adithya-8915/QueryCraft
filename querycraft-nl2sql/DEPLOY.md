# Deploying QueryCraft as a Live Website

Every file required for cloud deployment is already included in this folder:

- `app.py` (automatically respects the cloud `PORT` environment variable)
- `requirements.txt`
- `render.yaml` (Render.com Blueprint)
- `Procfile` (Railway / Heroku / Render)
- `runtime.txt` (Python version pin)
- `Dockerfile` (Docker / Hugging Face Spaces / Cloud Run / Fly.io)
- `/robots.txt` and `/sitemap.xml` routes + SEO meta tags in `static/index.html`

## Option 1: Free Deploy on Render.com (Recommended)

1. Create a free GitHub account and create a new repository (e.g., `querycraft-nl2sql`).
2. Upload the entire contents of the `querycraft-nl2sql` folder to that GitHub repository.
3. Go to [render.com](https://render.com) and sign in with GitHub.
4. Click **New +** -> **Blueprint** (or **Web Service**).
5. Select your `querycraft-nl2sql` repository. Render detects `render.yaml` automatically.
6. Click **Apply** / **Create Web Service**.
7. In 1–2 minutes, your site will be live at `https://querycraft-nl2sql.onrender.com` (or your custom domain).

## Option 2: Deploy on Railway

1. Push this folder to GitHub.
2. Go to [railway.app](https://railway.app) -> **New Project** -> **Deploy from GitHub repo**.
3. Railway detects `Procfile` and `requirements.txt` automatically and deploys your live URL.

## Option 3: Deploy with Docker (Cloud Run / Fly.io / Hugging Face Spaces)

```bash
docker build -t querycraft-nl2sql .
docker run -p 8000:8000 querycraft-nl2sql
```

## Getting Your Site to Appear in Google Search

No deployment config can guarantee #1 Google ranking automatically, but the right technical foundation is already built in (`/robots.txt`, `/sitemap.xml`, meta description, Open Graph tags, and favicon). After deploying:

1. Open [Google Search Console](https://search.google.com/search-console) and verify your live domain.
2. Submit your sitemap URL: `https://<your-domain>/sitemap.xml`.
3. Use a clean custom domain or unique brand name in your page title/heading, and link to your live site from your GitHub README, LinkedIn, and portfolio so Google indexes it faster.
