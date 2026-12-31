# Customer languages per store

The default is one public language per store. The operator dashboard stays in English. A store can offer several languages through its own navigation or Shopify language menu.

## Configure a new store

Open [setup.html](../setup.html), pick a default, then expand **Offer more languages**. In the registry, `lang` is the default and optional `languages` lists the allowed languages, including the default. Example entry for a seven-language shop with the editorial style and no product offers follows.

```json
{
  "code": "atelier",
  "shop": "example-atelier.myshopify.com",
  "brand": "Example Atelier",
  "lang": "en",
  "languages": ["en", "fr", "it", "de", "es", "fi", "nl"],
  "defaults": {
    "typography": "editorial",
    "show_upsell": false,
    "products": [],
    "header_links": []
  }
}
```

Merge the entry into the complete private store list. Never copy a different store's links, logo, support addresses or product rules. Reusing the theme name reuses just its styling. Validate the registry before a reload.

```sh
python3 -c 'from ownmile.shopify_integration.shop_registry import load; print(len(load()[0]), "stores")'
```

Run this with the intended `TRACKER_STORES_FILE` set. Empty lists, repeated codes, unsupported languages and a missing default are errors. Web processes load the language policy at startup. Reload the public and staff processes after a registry change. Changed service environment variables require new processes with the new environment.

## Link the storefront

Use the installed [Shopify app proxy mount](https://shopify.dev/docs/apps/build/online-store/app-proxies). For a storefront with localized subfolders, link to the current storefront root followed by `apps/tracking`, for example `/fr/apps/tracking`. That lets the store's language menu control the whole page. To request a specific language explicitly, add `?lang=fr`. Only use a subfolder your storefront already serves.

```liquid
{% assign root = routes.root_url %}
{% assign end = root | slice: -1 %}
<a href="{{ root | escape }}{% unless end == '/' %}/{% endunless %}apps/tracking">
  {{ link.title | escape }}
</a>
```

Use this inside the theme's menu loop for the tracking item. Adjust the mount for your installation. Shopify forwards the request to the customer service at `/proxy`, `/proxy/account` or `/proxy/estimate`. Keep the [Shopify signature verification](https://shopify.dev/docs/apps/build/online-store/app-proxies/authenticate-app-proxies) intact. Never link shoppers to the upstream service directly.

| Request for the example store | Result |
| --- | --- |
| `/apps/tracking` | Storefront language when available, otherwise English |
| `/apps/tracking?lang=fr-CA` | French |
| `/fr/apps/tracking?lang=de` | German, when forwarded with this query |
| `/apps/tracking?lang=nl&nums=DEMO01` | Dutch, if tracking-number lookup is enabled |
| `/apps/tracking/estimate?lang=it` | Italian estimate or translated unavailable message |
| `/apps/tracking/account?lang=fi` | Finnish account view or sign-in message |
| `?lang=pt`, blank, malformed or repeated selection | Store default for lookup and estimate |

An explicit two-letter language with an optional two-letter region takes priority. Without `lang`, the tracker follows the language of the storefront page: Shopify signs the base mount without its locale, but sets `Accept-Language` to the page language, whatever the browser asked for. A locale prefix in the signed `path_prefix` is used first if present. Lookup and feedback forms stay on the visitor's current address and repeat `lang` only if the link had it, so the store's own language menu keeps working. Account links keep the language and limit the switcher to the store's configured choices. Account requests still reject duplicate query fields. Unknown stores and invalid signatures return a generic rejection before language selection.

Standalone customer hosts accept `?lang=` under the same policy. Without a `languages` list, public views ignore language overrides. The setting is independent of the optional language filter inside `defaults.upsell`.

In **Settings → Tracking page**, choose a language to edit that store's headings, FAQ and messages. The built-in interface, dates, status labels and scan descriptions come from [the language files](../ownmile/tracking/locales). Product titles and other merchant-provided content come from the store. A language selection does not translate catalog data, the surrounding theme or emails.

## Verify and roll back

1. Run `make check`. The signed language test exercises translated POST lookups, fallback, language preservation and a second shop. Use a disposable database for additional checks.
2. On the development store, open every menu language on mobile and desktop. Try a fictional order, an incorrect email and two parcels. Submit the forms. Check the URL, timeline dates, error copy, and that only this shop’s items appear. Check feedback, accounts and estimates if enabled.
3. Confirm another store without a language list still shows its original page. Check for errors after the reload. Local signed requests cannot verify Shopify Markets redirects, theme rendering or permissions.
4. To revert language selection, remove only this store's `languages` entry, retain a supported `lang`, restore the old menu links and reload both web processes. No schema change or order rewrite is needed.
