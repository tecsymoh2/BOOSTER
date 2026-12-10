# Orbit Growth API proxy (Flask on Vercel)

## Local
1. cp .env.example .env  (then fill in both values)
2. pip install -r requirements.txt
3. flask --app api/index run

## Deploy
1. Push to GitHub (.env is git-ignored) and import the repo in Vercel,
   or run `vercel` from this folder.
2. In Vercel > Project > Settings > Environment Variables add
   ORBIT_GROWTH_API_KEY and APP_ACCESS_TOKEN, then redeploy.

## Dashboard
Open the site root (/) and sign in with APP_ACCESS_TOKEN.

## Endpoints (send header X-Access-Token: <APP_ACCESS_TOKEN>)
GET  /api/services
GET  /api/balance
POST /api/order    {"service":"123","link":"https://...","quantity":1000}
GET  /api/status?orders=1,2     (or POST {"orders":[1,2]})
POST /api/cancel   {"order":"1"}
