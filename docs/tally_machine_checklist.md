# Tally machine: setup checklist for the hosting vendor

This is the list of settings we need on the cloud machine that runs TallyPrime and our small reader program ("the agent").
The agent only reads from Tally. It calls out to our web app over HTTPS every 15 minutes; nothing outside the machine
ever connects in. Please confirm each line, or tell us what is not possible.

## 1. Who logs in
- [ ] Our team has **5 logins**. Please tell us: does each login open its own desktop on the same machine, or do all five share one?
- [ ] One login is reserved for the agent. Nobody works in it by hand, because logging off would stop Tally.
      Does the agent's login use up one of the five, or can it be a sixth?
- [ ] Is the company open in several logins at once (a multi-user licence), or does each login have its own copy?

## 2. Keep the session alive
- [ ] **Disconnected sessions are never ended** for the agent's login (no "end disconnected session" time limit).
- [ ] **No idle logoff** for that login. People disconnect their remote screen, they never use "Log off" or "Sign out".
- [ ] After a restart, the agent's login **signs in by itself**, so Tally comes back without anyone connecting.
- [ ] The machine never goes to sleep or hibernate.

## 3. Start by themselves
- [ ] TallyPrime starts when that login starts, and **loads our companies automatically**
      (TallyPrime has a start-up setting for this; please set it and tell us the steps).
- [ ] The agent starts with the login too, as a scheduled task that runs every 15 minutes and restarts after a failure.
- [ ] Tally's XML server is **on** (Connectivity: TallyPrime acts as Server, port 9000), and listens on **this machine only**.

## 4. Network
- [ ] **Outbound HTTPS (port 443)** from the machine to our web app address (we will send it) is allowed.
- [ ] **No inbound access** to Tally's port 9000 from any other machine or from the internet.
- [ ] Remote access for people goes through a secure route (VPN, secure gateway or the vendor's own portal), with a second
      login step where possible. The remote desktop port is not open to the whole internet.
- [ ] The machine can reach Tally's licence servers, so the subscription keeps validating.

## 5. Updates and restarts
- [ ] **Automatic Tally updates are off.** We apply updates on a date we agree.
- [ ] Windows updates restart the machine only in an agreed window (for example late on a Sunday), with notice to us.
- [ ] Please tell us how we are warned before any planned restart, and how fast an unplanned one is fixed.
- [ ] Which pop-ups can appear on this setup (updates, licence, shutdown messages), and how do you clear them?

## 6. Data safety
- [ ] **Daily snapshot of the disk that holds Tally's data**, kept for at least 30 days, and a restore we can ask for.
- [ ] Tally's own backup (or data copy) to a second location.
- [ ] If the machine fails its health check, it is **recovered automatically**.
- [ ] Antivirus does not remove or block the agent program; please whitelist its folder.

## 7. Handover
- [ ] The final setup is written down and given to us, so we are not dependent on one person at your end.
- [ ] Who is our contact for outages, and what are the response times?

## What we will do on our side
- The agent reports to our web app after every run. If it goes quiet for about 35 minutes our Tally screen turns amber,
  and red after 2 hours, so we will usually notice before you do.
- We keep our own key for the agent separate from your systems, and rotate it when asked.
