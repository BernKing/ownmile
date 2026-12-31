# Themes

The embedded view uses [CSS `@scope`](https://developer.mozilla.org/en-US/docs/Web/CSS/Reference/At-rules/@scope) to isolate styles. Older browsers and in-app webviews can ignore those rules. Test on your actual storefront, including mobile navigation, host theme colors, fonts and strict content policies. Treat uploaded CSS as trusted operator code.

Open **demo/index.html** in the release ZIP or run `python3 tools/build_demo.py` and open **dist/demo/index.html**. Explore the five built-in themes with synthetic shipments. Download the CSS or carry a choice into setup. The Shopify theme shows fallback styles outside your store. Installed community themes are available in the private settings gallery.

For a public demo, review and serve only the two generated HTML files in `dist/demo/` as static files. Leave the rest of the project private. No account or running tracker is required.

The tracker adds **no JavaScript** to customer results. The host theme may add its own scripts. A theme is **one CSS file**. To change
the look, you change a short list of design tokens at the top of that file. To share a theme, you share
the file.

```text
ownmile theme list                       # what's installed
ownmile theme new my-brand --from minimal  # scaffold ./my-brand.css
ownmile theme preview my-brand.css -o "$HOME/preview.html"  # writes HTML for you to open
ownmile theme validate my-brand.css      # safety + metadata check (exit 1 on errors)
ownmile theme install my-brand.css       # copy into TRACKER_THEMES_DIR (or community/)
ownmile theme export minimal -o ./       # shareable copy of any installed theme
```

## Built-in themes

Pick a theme for each store in `stores.json` (`"typography": "<slug>"`) or in `/settings/<code>`.

| Slug | Look | Customisable with tokens |
| --- | --- | --- |
| `editorial` | Self-hosted Montserrat, uppercase editorial headings | no, kept unchanged |
| `shop-theme` | Takes fonts, button colours and radius from the Shopify theme's CSS variables (`--font-heading--family`, `--color-primary-button-background`, …) | no, kept unchanged |
| `minimal` | White surfaces, hairline borders, quiet system typography | yes |
| `modern-dark` | Near-black `#0b0d11` surfaces, soft hairlines, inverted primary button | yes |
| `rounded-soft` | Warm paper tones, rounded cards, pill buttons | yes |

`editorial` and `shop-theme` have their own stylesheets.
The three token themes are the starting points for new themes.

## Anatomy of a theme file

```css
/* @theme
 * name: Ocean Breeze
 * description: Cool neutrals with a deep-blue accent
 * author: Jane Doe
 * version: 1.0.0
 * license: MIT
 * mode: light
 */

/* 1. Design tokens */
html,body{
  --t-font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
  --t-bg:#fff;               /* page background */
  --t-surface:#fff;          /* cards, inputs, header */
  --t-subtle:#f6f8fa;        /* event cards, badges, quiet fills */
  --t-fg:#0b1220;            /* main text */
  --t-muted:#5b6475;         /* secondary text */
  /* … */
  background:var(--t-bg);color:var(--t-fg);font-family:var(--t-font)
}

/* 2. Rules: map the tokens onto the page */
.lookup-card,.panel,.parcel{background:var(--t-surface);border:1px solid var(--t-line);…}
```

- **The slug is the file name.** `ocean-breeze.css` becomes `ocean-breeze`: 1–32 characters, `a-z`, `0-9`
  and single dashes.
- **The header is optional.** Without it, the file name is used as the display name. The one-line form
  `/* @theme name: Ocean Breeze | version: 1.0.0 */` also works. Recognised keys: `name`, `description`,
  `author`, `version`, `license`, `homepage`, `mode`.
- **Put the tokens on `html,body{`.** When the page is embedded through Shopify App Proxy, that selector is
  rewritten to `:scope` inside `@scope (#tracking-portal)`, so the same file works standalone and embedded
  without clashing with the store theme. In embedded mode, `rem` values are converted to `px`.

### Design tokens

| Token | Purpose |
| --- | --- |
| `--t-font` | Font stack. Use system or locally installed fonts; remote fonts are blocked. |
| `--t-bg`, `--t-surface`, `--t-subtle` | Page, card and quiet-fill backgrounds |
| `--t-fg`, `--t-muted` | Primary and secondary text |
| `--t-line`, `--t-line-strong` | Hairline borders, and input borders or inactive icons |
| `--t-track` | Inactive progress track and dots |
| `--t-ring` | Input focus ring |
| `--t-link`, `--t-done`, `--t-dot` | Link colour, completed-step label, current-event dot |
| `--t-button-bg`, `--t-button-fg`, `--t-button-radius` | Primary button |
| `--t-radius`, `--t-radius-sm` | Card and control radius |
| `--t-shadow` | Card shadow (`none` for a flat look) |
| `--t-heading-weight`, `--t-heading-tracking` | Heading weight and letter-spacing |

The store settings also set some variables per store, and the token themes use them:

- `accent` sets `--accent`, `--on-accent` (black or white for contrast) and `--ink-accent`.
- `progress_color` sets `--progress`, `--on-progress` and `--progress-ink`.
- `border_radius` sets `--radius` and `--radius-sm` (`default` | `sharp` | `soft` | `pill`).

If you keep `var(--accent)` and `var(--radius, 10px)` in your tokens, a single theme follows each store's
brand colour and radius choice. `modern-dark` uses `--t-button-bg:var(--t-fg)`, which gives a white button
on dark backgrounds. To use the store accent there instead, change it to `var(--accent)`.

## Creating a theme

1. Scaffold from the closest built-in:

   ```sh
   ownmile theme new ocean-breeze --from minimal --author "Jane Doe"
   ```

2. Edit the tokens block. Usually only the colours and maybe the radius need to change. Add rules
   below the tokens only for real structural changes.
3. Preview without a server or a real store. This renders a fictional in-transit order:

   ```sh
   ownmile theme preview ocean-breeze.css -o /tmp/ocean.html --accent '#1d4ed8' --radius soft
   ownmile theme preview ocean-breeze.css --embedded -o /tmp/ocean-embedded.html  # App Proxy fragment
   ```

   Once the theme is installed, the operator app also previews it against live store settings at
   `/settings/<code>/preview?theme=ocean-breeze` (add `&preview_features=all` or `&lang=pt`).
4. Validate, then install:

   ```sh
   ownmile theme validate ocean-breeze.css
   export TRACKER_THEMES_DIR=/etc/tracker/themes   # set this for the portal and operator services too
   ownmile theme install ocean-breeze.css
   ```

   `install` validates the file, cleans up the slug, refuses to overwrite a built-in or an existing file
   (unless you pass `--force`), and writes atomically. It writes to `--dir`, then `$TRACKER_THEMES_DIR`, then
   `ownmile/assets/themes/community/`, using the first one that is set. The theme then shows up in the
   `/settings/<code>` theme picker. Edits to an installed file take effect on the next page render, with no
   restart needed.

### Where themes are found

The first match for a slug wins:

1. `$TRACKER_THEMES_DIR/*.css`: operator-installed themes. A file here can also override a built-in.
2. `ownmile/assets/themes/*.css`: built-ins. Any other `.css` dropped here is listed as "(Custom)".
3. `ownmile/assets/themes/community/*.css`: community themes, listed as "(Community)".

## Safety rules

Built-in themes are trusted. Every other theme file is checked before it is listed or rendered. A file
that fails the check is skipped, and the page falls back to the base styles. The check matches the
storefront CSP (`default-src 'none'; style-src 'unsafe-inline'; img-src data: https://cdn.shopify.com;
font-src data:`). It rejects:

- `</`, `<!--`, `<script`, `<?`: anything that could close the `<style>` element
- `javascript:`, `vbscript:`, `expression(`, `behavior:`, `-moz-binding`
- Liquid tags and output expressions, including inside comments
- `@import`: a theme must be one self-contained file
- `url(...)` that is not `data:image/*`, `data:font/*` or `https://cdn.shopify.com/…`, and any other remote
  URL in a string outside the permitted Shopify CDN
- `image-set()`, `src()` and comments or quotes inside an unquoted `url()`. Use a simple `url()` instead.
- backslash escapes outside quoted strings (they can be used to hide the patterns above)
- unbalanced `{` / `}`, which could escape `@scope (#tracking-portal)` and restyle the merchant's store
- files over 64 KB, NUL bytes, or files that are not valid UTF-8

Warnings, such as a missing header, a missing `version`, or no `html,body{` token block, do not block a
theme.

## Sharing and exporting

- **CLI:** `ownmile theme export <slug>` prints the theme with a normalised `@theme` header. Use
  `-o file.css` or `-o dir/` to write it to a file instead.
- **Operator app:** `GET /themes/<slug>.css` downloads the same file. Unknown slugs return 404.
  Only local requests and configured operator hosts can access this route.
- **Import:** whoever receives the file runs `ownmile theme install file.css`, optionally with
  `--slug new-name`.

In **Settings → Tracking page → Preview or download themes**, preview a theme on a fictional order or download its CSS. Previewing leaves the saved theme unchanged.

## Publishing a community theme

Community themes live in the repository at `ownmile/assets/themes/community/` and are submitted by pull request:

1. Scaffold, tweak and preview your theme as shown above.
2. Name the file after its slug, for example `ownmile/assets/themes/community/ocean-breeze.css`. Pick a slug that
   is not already taken. Brand and store names are not allowed; describe the look instead (`ocean-breeze`,
   `mono-ink`, `sage-paper`).
3. Fill in the full header: `name`, `description`, `author` (your GitHub handle), `version` (semver), and
   `license` (MIT, matching the repo).
4. Run `ownmile theme validate ownmile/assets/themes/community/ocean-breeze.css`. It must report `ok`.
5. Open the PR with two screenshots, desktop (1280px) and mobile (390px). Make them with
   `ownmile theme preview … -o /tmp/x.html` and any browser.
6. Keep the theme small and self-contained: tokens first, few rules, no remote fonts or images, no
   `!important` battles. Bump `version` whenever you change the theme later.

Reviewers check the screenshots and contrast (WCAG AA for body text and buttons), and confirm the file
still passes `theme validate`.

## Design tokens set per store

Each store can also set these tokens in `stores.json` or `/settings/<code>`:

- `accent`: primary brand hex colour (`#242424`); a contrasting button text colour is computed
  automatically
- `progress_color`: colour of completed steps and the progress bar (`#008000`)
- `border_radius`: `default` | `sharp` (`4px`) | `soft` (`12px`) | `pill` (`20px`)
- `logo_url` (Shopify CDN) or `logo_file` (local PNG/WebP/SVG path for standalone pages)
