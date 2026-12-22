# Intent: tell Comms when a Soar AI answer is ready (Hermes part)

2026-12-21 · Hermes piece of "Soar AI answer push notifications" (option B, agreed with the Comms owner on 21 Dec 2026)

## Problem

When Soar AI finishes an answer and the person is not looking at the app, nothing tells them. Comms already sends content-free pushes and can do the same for Soar AI, but only Hermes knows when an answer has finished, and Hermes has no way to tell Comms today.

## Outcome wanted

For every Soar AI answer, and every `/bg` background task, that finishes in a chat that is not private, Comms gets exactly one call naming the person, the chat and the answer by id, so it can mark it unread and push "Soar AI replied". Nothing is sent for stopped answers, `/btw` side questions or private (Incognito) chats, nor when Hermes can't confirm a chat is not private.

## Constraints

- **No change to Hermes's own code or to the Hermes VM** (owner's standing rule). A plugin in this repo on an existing hook; someone else installs it later.
- **Ids only.** The question, the answer and the chat's name never leave Hermes.
- **Never slow or fail the answer.** Delivery happens off the answer path.
- **Hermes signs in like app posts do:** a soar-id machine token (`client_credentials`), no shared key, secret only in Secret Manager.
- **Fail closed on privacy:** if the Hub can't confirm a chat is not private, send nothing.
- **Its own switch, off by default.**

## Not in scope

- The Comms server side (`POST /v1/soar-ai/answers`, the read record, pushes): the Comms backend team, COMS ticket.
- The soar-id registration for `svc:hermes-notify`: a separate soar-id pull request.
- Storing the soar-id user id at sign-in, and the Hub route the privacy check needs: open items for the Hermes owner and the Hub owner (see the spec).
- The Soar Comms app changes.

## Done when

One finished answer on staging makes exactly one call to Comms with no text in it, and a private chat makes none. Here (before staging exists): the unit tests prove it against a fake Comms, soar-id and Hub.

Design: https://claude.ai/artifact/RoiTVVQZVCAw3WT3GL4viA (rev 48).
