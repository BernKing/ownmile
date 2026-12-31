# Your first tracking page

**You can try the design on your computer without installing anything.** To show live orders, someone needs to host the tracker, connect it to Shopify and keep it running. That could be your developer, agency or technical teammate. Hosting and shipment updates from a carrier service may cost money.

Already have a working tracking page? Keep its link and existing emails in place until you approve the replacement.

## 1. See what shoppers will see

Choose the starting point that matches your download.

- **Release ZIP** (`ownmile.zip`). Unzip it and double-click **demo/index.html**. Under **Shipment**, try **Ready for pickup**. Change the language and theme. Select **Use this style** to open the settings form with both choices.
- **GitHub source ZIP** (**Code → Download ZIP**). Unzip the folder and double-click [setup.html](../setup.html) to open the settings form directly. If you received just that file, open it in your browser.

For a practice run, use **Example Store** and `example-training-shop.myshopify.com`. Try another style in the form and watch the fictional order change. Stop after downloading the settings. You can do all of this without connecting a store or entering a customer’s details.

The sample is a sketch. Your actual Shopify header, fonts and spacing may differ. You can also [see a mobile shipment](../.github/readme/mobile.png) and the [private dashboard](../.github/readme/operator.png).

## 2. Save your choices

1. Enter the name you want shoppers to see.
2. In your Shopify admin, open **Settings → Domains**. Enter the original Shopify address, such as `example-training-shop.myshopify.com`. If you changed it or only see your public website name, [check Shopify’s guide](https://help.shopify.com/en/manual/intro-to-shopify/initial-setup/setup-business-settings) or ask the person who set up the store.
3. Choose the default language and a style. If you sell in several languages, open **Offer more languages** and tick the others. Ask your installer to [connect each menu link](languages.md#link-the-storefront). Click **Download settings**. Look for **stores.json** in Downloads. You can leave the file unopened.

The file contains your store name, Shopify address, language choices, style, a short internal label and two display settings. Shoppers need their checkout email and see results above the form. It holds no orders or passwords. Downloading the file leaves your shop and email settings unchanged. It’s for **one new installation**. If your team already uses this tracker, ask them to add your choices to their existing settings.

## 3. Ask for a private test

If you have your own hosting account and permission to install an app, follow the [guided setup](install.md). Otherwise, ask someone you trust to help.

Give the file and this note to the person who will host the tracker. Use a private channel. Never send a password, access key, customer list or real order screenshot with it.

> Please use the attached settings to show me a private preview with a fictional order. Please tell me the monthly hosting and carrier costs, who will handle backups, and how to switch back. I want to approve a test order before customers see the page. Leave customer emails, product offers and changes to Shopify orders off. Here are the [installation notes](deployment.md#preview-a-store-owners-file).

## 4. Check the page before switching

Ask for two separate links. The **customer page** is usually `/apps/tracking` on your own storefront. This is the link for your shop menu once testing is complete. The **dashboard** is for staff only. Keep the dashboard link out of your store menus and emails.

- [ ] Open the customer page on your phone. Is the store name right? Can you read the instructions and reach support?
- [ ] Use a test order you control. The right order number and checkout email should show its shipment. A different email should show no results.
- [ ] Ask your installer to update the test shipment. Check that the page changes and that the time between updates works for your team.
- [ ] Confirm the old tracking link still works and no duplicate emails arrived.
- [ ] Agree on who changes the link, watches the first orders and puts the old link back if necessary.

## After launch

In **Shipments**, type `#1001` for exactly that order. Without the `#`, the filter searches for part of an order or tracking number. The CSV uses the same filters.

In **Shipments**, check **Exceptions** for delivery issues and **Awaiting pickup** for parcels waiting for a customer. **Overview → System health** shows when orders were last imported and whether backups are working. **No scans** means the tracker hasn't received a dated update yet. If several parcels stop updating together, ask your installer to check the last successful import before contacting customers.

<p align="center">
  <img src="../.github/readme/shipments-mobile.png" alt="Shipments on a phone with Exceptions and Awaiting pickup above the search box" width="300">
</p>

To change the look, open **Settings → Tracking page → Preview or download themes**. Preview uses a fictional order. Saving changes on a connected store can change what shoppers see.

For email updates or product offers, decide which events should send a message and which products to recommend. Ask your installer to follow the [integration guide](integrations.md) and test with your own inbox first.

## If you get stuck

| What you see | What to do |
| --- | --- |
| A page full of code | Open the downloaded HTML file in a browser. GitHub displays the source. |
| No change when you pick a style | Open the saved file in a full browser with JavaScript enabled. A mail preview may block it. |
| The download doesn't appear | Check the domain field and your browser’s downloads. Allow a download for this file, then try again. |
| The Shopify page looks the same after downloading | This is expected. Your installer still needs to connect the store and switch the link with your approval. |
| A test order is missing | Check the checkout email, then ask your installer to confirm the order was imported and has a shipment. |
