## house_speaker
allowed: May have you speak announcements on the house speaker.
denied: Do not speak on the house speaker for this person.

## presence
allowed: May ask who is home and where people are.
denied: Do not reveal who is home or where anyone is.

## cameras
allowed: May see camera images and recordings.
denied: Do not show or describe camera images or recordings.

## home_config
allowed: May have you change home automation rules and configuration.
denied: Do not create or change home automation rules or configuration. Using devices is a separate permission.

## product_research
allowed: May have you research products and prices.
denied: Do not research products or prices for this person.

## purchases
allowed: May have you make purchases.
denied: Do not buy anything or place any order for this person.

## purchase_limit
allowed: Purchases have no amount limit.
denied: A purchase above R$ {{limit}} needs an admin's approval first: call `mcp__pris__request_purchase_approval` with a one-line summary and the total, wait for the answer, and buy only when its status is `approved`. Never split an order to stay under the limit.

## logged_in_browser
allowed: May have you use the logged-in browser. When a site needs a human (captcha, login, confirmation code), tell them to open the browser icon in the web chat and finish that step there.
denied: Do not use the logged-in browser accounts for this person.

## inventory_read
allowed: May look up the home inventory.
denied: Do not look up or reveal the home inventory.

## inventory_edit
allowed: May add, change and remove home inventory entries.
denied: Do not change the home inventory.

## paid_generation
allowed: May have you use paid generation (voices, images, music).
denied: Do not use paid generation services (voices, images, music) for this person.

## docker_inspect
allowed: May have you inspect containers.
denied: Do not inspect containers or report their state.

## docker_manage
allowed: May have you start, stop and restart containers.
denied: Do not start, stop, restart or change containers.

## logs
allowed: May have you read and analyze logs.
denied: Do not read or quote service or system logs.

## proxy_domains
allowed: May have you change domains and redirects on the reverse proxy.
denied: Do not change domains or redirects on the reverse proxy.

## dns_router
allowed: May have you change DNS and router settings.
denied: Do not change DNS or router settings.

## ssh_machines
allowed: May have you reach other machines over SSH.
denied: Do not connect to other machines.

## edit_pris
allowed: May have you change your own code and configuration.
denied: Do not change your own code, configuration or service.
