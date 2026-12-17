# Controlling the office blinds from your iPhone

The office blinds appear in Apple's **Home** app. This page is for everyone who
uses them: how to get access, find your blind, and move it. Nothing needs
installing; the Home app comes with every iPhone.

The first two sections are for the person who manages the office Home (its
owner or an admin). Everyone else can start at [Get access](#get-access).

---

## For the Home's manager: connect the blinds once

The blinds come into the Home app through one bridge called **Blinds**, which
runs on the Pi. It is added to the office Home **once**, by its owner or an
admin; everyone invited to the Home then sees the blinds, with nothing to set
up on their own phone. How to add the bridge: [Pair it with the Home app](homekit-bridge.md#pair-it-with-the-home-app).

## For the Home's manager: invite people

1. Open **Home** → tap **⋯** (top right) → **Home Settings** → **People** →
   **Invite People**.
2. Enter the person's Apple Account email (the one on their iPhone) → **Send Invite**.
3. Tap the person in **People** to set what they may do:
   - **Allow Editing**: leave it **off** for most people. With it on, they can
     add, rename and remove accessories, and change automations, for the whole office.
   - **Allow Remote Access**: on if they should control blinds when away from
     the office WiFi (needs a home hub; see [Away from the office](#away-from-the-office)).

Tidy up once for everyone: make a **Blinds** room (**⋯** → **Home Settings** →
**Rooms** → **Add Room**), then put each blind in it (long-press the blind →
**⚙︎** → **Room** → **Blinds**). Rooms and names are shared by everyone in the Home.

---

## Get access

1. Ask the office Home's manager to invite you (give them the email of your
   Apple Account).
2. On your iPhone, open the invitation: a notification, or a banner at the top
   of the **Home** app → **Accept**.
3. If you already have a Home of your own, switch to the office one: tap the
   **house icon** or **⋯** at the top of the Home app and choose the office Home.

You need to be on the **office WiFi** to control the blinds, unless the office
has a home hub (see [Away from the office](#away-from-the-office)).

## Find your blind

Tap the **Blinds** room (or scroll the Home screen). Each blind is named after
the person or room it belongs to, or by its number.

To keep yours handy: long-press your blind → **⚙︎** → turn on
**Add to Favorites** (on some iOS versions, **Show in Home View**). Favorites
are your own; other people's Home screens do not change.

## Move it

- **Tap** the tile: fully open, tap again: fully closed.
- **Long-press** the tile for a slider, and drag to a position.

Each blind stops at **five positions**: closed, 25 %, 50 %, 75 % and open. The
slider snaps to the nearest one; that is how the blinds themselves work.

The tile shows **Opening…** or **Closing…** for about 20 seconds, then the new
position.

**Siri** works too: "Hey Siri, open Conference East" or "Hey Siri, close the Blinds"
(that last one moves every blind in the Blinds room, so use it with care in a
shared office).

## Away from the office

Control from outside the office WiFi, and automations that run by themselves,
both need a **home hub**: an Apple TV or HomePod that stays in the office. To
check: **⋯** → **Home Settings** → **Home Hubs & Bridges**. Without one, the
blinds work only from phones on the office WiFi.

## Automations (for the Home's manager)

For example, every blind down at 6 pm:

1. **Automation** tab → **+** → **A Time of Day Occurs** → pick the time and days.
2. Choose the blinds → set them to **Closed** → **Done**.

Automations move blinds in other people's offices too: agree on them first.
They need a home hub.

## When something is wrong

| What you see | What to do |
|---|---|
| No blinds in the Home app | You are in your own Home, not the office one: switch Homes (house icon or **⋯** at the top). Or the invitation was not accepted yet |
| Blinds show **No Response** | Your phone is not on the office WiFi, or the system is down: tell the Home's manager |
| The app says the blind moved, the blind did not | Tell the Home's manager which blind; it may be a motor fault |
| The position in the app is wrong | Someone used the wall switch: the app only knows moves made from the app. Move it once from the app and it is right again |
| A blind's name is wrong | Only people with **Allow Editing** can rename: long-press → **⚙︎** → tap the name |
| A blind went up on its own | Tell the Home's manager the time and which blind |
