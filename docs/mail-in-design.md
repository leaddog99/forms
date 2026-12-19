# Mail-in recipes: design

> **Status:** DESIGN, 2026-12-19. Not built. Curator direction: receive through
> Cloudflare; one public address; the sender's From is their identity.

## What it does

Someone reading a recipe anywhere (a phone browser, a newsletter, a friend's
message) shares it by email to one address, `recipes@bestcooksclub.com`. It needs
no app, no setup and no account first. The links in the message end up as
recipes in that person's Best Cooks Club account.

- **A registered member** sending from their registered address: the recipes are
  added, and we reply with what was added.
- **Anyone else:** we reply with one link, "Add these 3 recipes to a Best Cooks
  Club account". Clicking it creates the account (or signs them in) and adds the
  recipes. Mail-in is therefore also a way to sign up.

## The path a message takes

1. **Cloudflare receives it.** Email Routing is on for bestcooksclub.com (the MX
   records point at Cloudflare). A route sends `recipes@` to an Email Worker.
   Cloudflare checks SPF, DKIM and DMARC before the Worker runs and adds an
   `Authentication-Results` header with the outcome. Mail that fails the sender's
   DMARC policy is rejected at the door. Messages over 25 MiB are refused.
2. **The Worker hands it to BCC.** It POSTs the raw message and its envelope
   sender to `/mail-in` on the BCC host through the existing tunnel, signed with
   a shared secret (an HMAC of the body and a timestamp, so a replayed or forged
   POST is refused). The Worker stays small (receive, sign, forward); every
   decision is made in BCC, where it can be tested and logged. If BCC does not
   answer, the Worker rejects the message with a temporary error, so the sender's
   mail system retries later rather than the message being lost.
3. **mailkit reads it.** A new `mailkit.receive(raw)` parses the MIME and returns
   the From address, subject, the plain-text and HTML bodies, the authentication
   verdict for the From domain, and whether it is an automatic message
   (`Auto-Submitted`, bounces, list mail, which are never answered). This is the
   inbound half of the kit; f2n can use it too.
4. **BCC pulls out the links.** Only `http(s)` URLs are taken, from the text body
   and the HTML links. Tracking wrappers (newsletter click-trackers, Google's
   `/url?q=`) are unwrapped and our own domains are dropped. Duplicates are
   removed, with a cap per message (say 10). Nothing else in the message is
   acted on. Attachments are ignored in v1; a photographed recipe card is a
   possible v2.
5. **Identity decides what happens** (next section).
6. **The links are imported** through the same server-side URL path as the form's
   URL door (fetch policy, extraction, save), run as a job in the user's name. It
   is not a second pipeline. Each link's outcome (saved, not a recipe, could not
   fetch) is recorded.
7. **The reply** lists what was added, with links to each recipe, and anything
   that could not be imported, with the reason in plain words.

## Who sent it: spoofing

The From line alone proves nothing, so BCC acts only on mail whose sender's own
mail system vouched for it: **`dmarc=pass` for the From domain** in Cloudflare's
`Authentication-Results`. (An SPF or DKIM pass alone is not enough: it can be for
a different domain than the From.) Gmail, iCloud, Outlook and Yahoo publish
DMARC and sign their mail, so ordinary senders pass.

| Sender | DMARC for the From domain | What happens |
| --- | --- | --- |
| Registered member, registered address | pass | added at once; reply "added N recipes" |
| Unknown address | pass | links held; reply with a one-click link to create an account and add them |
| Any address | fail, or the domain has no DMARC | **dropped, no reply** |
| An automatic message (bounce, auto-reply, list) | any | dropped, no reply |

The **no reply on failure** rule matters. If we answered unverified mail, anyone
could forge thousands of From addresses and use us to send our confirmation
emails to strangers (backscatter). That would ruin our sending reputation, and
with it our sign-in emails. We only ever write to an address whose own provider
confirmed it sent the message.

The cost is that people on a small domain with no DMARC record cannot mail in.
The drop is logged with the reason, so if it turns out to matter, a later version
can answer such senders with a confirmation link that carries no recipes in it.

**The one-click link** is the same signed, expiring purpose token the
email-verification flow already uses (`auth.mint_purpose_token`), bound to the
From address and to the held links. Clicking it proves the person controls that
mailbox. For a new person it creates the account with the address marked
verified; for a member it confirms. Held links expire after 7 days.

**Several addresses per member.** `users` has one `email`. Mailing in from a
second address (work mail) needs a `user_emails` table of verified extra
addresses, each added with the same click-to-verify link. That is a v1 extra or
a v2, the curator's call; v1 can match the primary address only.

## Limits and cost

- **Per sender:** 20 links a day and 5 messages an hour, per From address. Over
  the limit, links are held with a note in the reply, not silently dropped.
- **Per day, everyone:** a global cap on imports (system_config `mail_in_daily_cap`),
  because each link can cost a paid fetch and an extraction call. Over the cap,
  links wait for the next day's run.
- **Confirmation emails:** at most one per From address per hour, however many
  messages arrive.
- **Cloudflare:** Email Routing and Email Workers are free at this volume. The
  Workers free plan can fail on large messages ("allocation error"); if that
  shows up, the Worker moves to Workers Paid ($5/month).

## Data

- `mail_in_messages`: one row per message received. When, envelope and From
  address, subject, Cloudflare's SPF/DKIM/DMARC verdicts, the decision (added /
  held / dropped), the reason, and the user it was matched to. No message bodies
  are kept beyond 30 days.
- `mail_in_links`: one row per link. Message, URL, status (held / queued /
  saved / not_a_recipe / failed), the recipe it became, and the error if any.
  Held links carry the token they are waiting on.
- The account page lists a member's mailed-in links and their outcomes, so
  "where did my recipe go?" has an answer.

## Checks (the daily health report)

- **Something arrived:** Cloudflare saw mail for `recipes@` and BCC recorded it.
  A test message is mailed in each morning from a verified address of ours, and
  the check expects it to be recorded with `dmarc=pass` and its test link handled.
- **Nothing piling up:** no `held` link older than 7 days, and no `queued` link
  older than 24 hours.
- **The Worker's own failures:** BCC unreachable, signature refused. These come
  from the Worker's log via the Cloudflare API, or from a failure counter the
  Worker writes into the next message it forwards.
- **Drops by reason:** counted, so a sudden rise in `dmarc=fail` (an attack, or a
  big provider changing its signing) shows up.

## Outgoing mail through Cloudflare?

Cloudflare now sends mail too: **Cloudflare Email Service**. As of December 2026
it is **still a public beta** (started 2026-04-16).

| | Cloudflare Email Service | Today (SMTP2GO) |
| --- | --- | --- |
| Status | public beta, no GA date found | established |
| Price | Workers Paid ($5/month), 3,000 emails/month included, then $0.35 per 1,000 | current plan |
| Free plan | sends only to addresses verified in the account (no use for sign-in mail) | — |
| How | Workers binding, REST API, and authenticated SMTP since June 2026 | SMTP |

Because it offers SMTP, **switching is a settings change, not code**: mailkit
talks SMTP, and BCC's mailer only reads host, port and credentials from `.env`.
The daily mail check (`mailkit.probe` for each stream) would confirm the switch
the next morning.

**Recommendation:** keep sign-in and verification mail on SMTP2GO until Cloudflare
Email Service leaves beta. Those emails are what lets people into their accounts,
and a beta has no deliverability track record or support commitment. Two low-risk
steps in the meantime:

1. **Send the mail-in replies through Cloudflare once mail-in is built.** They
   are new mail with no history to protect, and they would be the trial.
2. Optionally, **move the bulk stream** (digests, when they exist) first.

Whichever provider sends, the From domain's SPF, DKIM and DMARC records must list
it. Cloudflare's DNS page manages all three, which is one more reason Cloudflare
fits as the whole mail stack later.

## Build order

1. Cloudflare: turn on Email Routing for bestcooksclub.com, and route `recipes@`
   to a Worker that, at first, only forwards to the curator's inbox (proves the
   MX change without touching BCC).
2. mailkit: `receive(raw)` with tests (MIME parts, the `Authentication-Results`
   verdict and DMARC alignment, automatic-mail detection).
3. BCC: the `/mail-in` endpoint (signature check), the two tables, link
   extraction, the identity table above, and recording. No imports yet; it
   records decisions only, for a week of real mail.
4. Imports as jobs through the URL door's path, and the replies.
5. The one-click link for unknown senders (account creation).
6. The daily checks, then the account-page list.

## Open questions for the curator

- **The address:** `recipes@bestcooksclub.com`, or something friendlier
  (`save@`, `add@`)?
- **Mailbox for other mail:** does bestcooksclub.com receive any mail today
  (an inbox at another provider)? Turning on Email Routing moves the MX records
  to Cloudflare. Existing addresses then need a forwarding route each, or must
  stay on a subdomain (`recipes@in.bestcooksclub.com`) so nothing current changes.
- **Extra addresses per member** in v1, or v2?
- **Do imported recipes land private** (the member's own) by default? Presumably
  yes, as with every other door.
