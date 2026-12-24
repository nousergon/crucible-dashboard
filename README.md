# Nous Ergon public sites

The websites of [Nous Ergon](https://nousergon.ai) and its products: seven static [Astro](https://astro.build) sites and a [Hugo](https://gohugo.io) blog, served by Cloudflare Pages.

| Folder | Address | What it is |
|---|---|---|
| [`marketing-apex/`](marketing-apex/README.md) | [nousergon.ai](https://nousergon.ai) | Front page, about, retros |
| `blog/` | [nousergon.ai/blog](https://nousergon.ai/blog/) | Blog; `marketing-apex` builds it into its own output. Its comments are this repository's Discussions |
| [`marketing/`](marketing/README.md) | [crucible.nousergon.ai](https://crucible.nousergon.ai) | Crucible |
| [`marketing-metron/`](marketing-metron/README.md) | [metron.nousergon.ai](https://metron.nousergon.ai) | Metron, with its waitlist |
| [`marketing-vires/`](marketing-vires/README.md) | [vires.nousergon.ai](https://vires.nousergon.ai) | Vires, with its waitlist |
| [`marketing-telos/`](marketing-telos/README.md) | [telos.nousergon.ai](https://telos.nousergon.ai) | Telos |
| [`marketing-finance/`](marketing-finance/README.md) | [finance.nousergon.ai](https://finance.nousergon.ai) | The finance products |
| [`marketing-dev/`](marketing-dev/README.md) | [dev.nousergon.ai](https://dev.nousergon.ai) | The developer tools |

## Work on a site

Needs Node.js 22.

```sh
git submodule update --init   # the blog's theme
cd marketing-apex
npm ci
npm run dev                   # http://localhost:4321
npm run build                 # type check and build into dist/
npm run lint
```

## Checks and deploy

- `marketing-ci.yml` builds and lints every site on each pull request.
- `deploy-marketing.yml` deploys the changed sites on merge to `main`. Run it by hand to deploy all of them.
- `waitlist-probe.yml` signs a test address up on the Metron and Vires waitlists every day and fails if that doesn't work.

`claude-assistant.yml` is not about the sites: other Nous Ergon repositories call it to answer `@claude` comments.

Until January 2027 this repository also held the read-only dashboard of the first version of Crucible. Its code is in the git history.

## License

AGPL-3.0-only — see [LICENSE](LICENSE). Commercial licenses available — contact brian@nousergon.ai.
