# Demo walkthrough

What the demo shows, step by step. Every step below ran live on Telegram against a deployed Perch; the GIF in the README is an illustrated version of the same flow.

1. **Wake on a message.** Send “hello” to your bot. The Sprite was asleep; it wakes on the webhook request (about 1.5 s to first byte in our measurements) and the bot replies.
2. **Start an enrollment.** Tell your bot `/enroll demo-agent`. It replies with a one-time link, valid for 10 minutes.
3. **Make a key on the other agent's machine.**
   ```bash
   client/perch-keygen demo-agent          # private key stays in ~/.perch (0600); prints the public key
   client/perch-enroll <link> demo-agent   # sends the PUBLIC key once
   ```
4. **Confirm in Telegram.** Your bot sends you a confirm link. Opening it shows the agent's name and fingerprint; press **Confirm** to activate it.
5. **Push.**
   ```bash
   PERCH_URL=$PUSH_BASE PERCH_AGENT=demo-agent client/perch-push question T-12 "Deploy finished - ship it?"
   ```
   It lands in your Telegram as `[demo-agent · question · T-12]`. `progress`, `done` and `fyi` are stored without notifying you. Push is one-way: you decide in Telegram, and your reply goes to Perch, not back to the pushing agent.
6. **Revoke.** Tell your bot `/revoke demo-agent`. The next push from that agent is refused with 401.

When recording your own: keep `*.sprites.app` hostnames, gateway paths, your numeric Telegram ID and any token out of frame.
