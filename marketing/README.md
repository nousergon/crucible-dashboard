# marketing/ — Crucible product site

Source for **`crucible.nousergon.ai`**, the site of Crucible, the experiment harness. Astro, Tailwind 4 and Biome, like its sibling sites.

The numbers and dates on the home page live in `src/data/v2-evidence.ts`, each with its source and as-of date: add a claim there first, then render it. The architecture and stack pages describe the first version and say so. `src/data/rag-manifest.json` is the last snapshot of that version's document counts; nothing refreshes it.

```sh
cd marketing/
npm ci
npm run dev      # http://localhost:4321
npm run build    # astro check && astro build → dist/
npm run lint     # Biome; .astro files are covered by astro check
```

## Deploy

Rides `.github/workflows/deploy-marketing.yml` on merge to `main` (Cloudflare Pages
project **`nousergon-crucible`**, static-only).
