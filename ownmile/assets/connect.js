// Only copy presentation fields. Credentials and file paths are never imported.
document.querySelector("#file")?.addEventListener("change", async event => {
  const file = event.target.files[0];
  const fields = event.target.form.elements;
  const notice = document.querySelector("#notice");
  if (!file) return;
  try {
    if (file.size > 16384) throw Error();
    const entries = JSON.parse(await file.text());
    if (!Array.isArray(entries) || entries.length !== 1) throw Error();
    const [store] = entries;
    if (![store.brand, store.shop, store.lang].every(v => typeof v === "string")) throw Error();
    fields.brand.value = store.brand;
    fields.shop.value = store.shop;
    fields.lang.value = store.lang;
    fields.theme.value = store.defaults?.typography || "editorial";
    for (const extra of fields.extra) extra.checked = extra.value !== store.lang && (store.languages || []).includes(extra.value);
    notice.textContent = "Review the imported store, languages and theme below.";
  } catch {
    notice.textContent = "Choose a single-store file from setup.html or fill in the fields below.";
  }
});
