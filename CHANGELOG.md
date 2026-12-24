# Changelog

All notable changes to **Matrix** (built on Netrex, formerly Quota Manager), newest first — written in plain
language: what changed and how it affects you.

_(For developers: versions live in `quota/version.py`; a release tag must
match it. Release notes are composed from a version's section below.)_

## [Unreleased]

### Added
- **A new Saving page: everything that makes the bundle last, in one place.** One switch turns all of its own features off together, and Matrix then runs exactly as it did before them. Your speeds, quotas and ad blocker are never touched by that switch. The page also sets the internet speed and the video quality of each device, and links to quotas, the bundle and the ad blocker.
- **Video saver (on the Saving page): slows only video, so it uses far less of the bundle.** YouTube, TikTok, Facebook, Instagram, Netflix and other players lower their quality by themselves when video arrives slower, while browsing, downloads and games on the same phone keep their full speed. It is on by default at 1.5 Mbps (about 480p). Change the quality for everyone, choose another quality, a speed of your own or "no saving" for one device, and add video servers that are not in the built-in list. The card shows whether it is really working and how much video has passed. It needs Matrix's built-in DNS; a device with its own private DNS or VPN app is not recognised. On Facebook and Instagram photos may load slower too, because photos and video share the same servers.
- **Ping protection (on the Saving page): keeps ping low when several devices download together.** If the speed limits of your devices add up to more than the line (five phones at 10 Mbps on a 30 Mbps line), together they could still flood it. With this on, the total stays within the line speed you entered, and a device that is alone still reaches its own limit. It is on by default, needs the line speed in Network, and has its own switch.

### Changed
- **The program is now called Matrix.** New name and logo in the dashboard and the manuals. Your settings, the `netrex` service and its commands on the box stay the same. Updates now come from the Matrix project, not from Netrex.

## [0.6.7] — 2026-12-14

> **For everyone:** this update is safe to install from **System → Updates**. Before it installs, Netrex saves a copy of the working version and rolls back by itself if the internet does not come back. Main changes: clearer Internet-page errors (they now say what to do on your machine, real computer or virtual machine), a PPPoE test that can no longer break your saved login, a new-device alert, External DNS mode for AdGuard Home / Pi-hole, and a more reliable backup line and guest network. If internet is ever lost after an update, run `sudo netrex-rescue lan` on the box.

### Changed
- The cards under "Needs attention" on the Overview are now clickable and have a small button: an unknown device opens People & Devices and highlights that device so you can assign it, and the other cards open the page where you can fix them (Internet, Account, Security).
- **Every Internet-page error now says what to do on YOUR machine.** Netrex detects whether it runs on a real computer or inside VMware, VirtualBox, Hyper-V or another virtual machine, and whether its network card is Wi-Fi. When PPPoE gets no answer, when a LAN/WAN switch fails, or when the network card is missing, the message gives the steps for that setup: for VMware, which setting to change (Virtual Network Editor, bridge to the named card and never "Automatic", adapter Connected), and that PPPoE never works through a Wi-Fi bridge; for a real computer, the cable, the port light and the router's bridge mode. A failed switch shows one plain reason; the technical line is still there under "Details".
- **Inside a virtual machine, the Internet page always says it must be bridged to a wired card.** Bridged over Wi-Fi, the VM itself has internet but the devices get none (in LAN and WAN mode); the page now says so up front.
- **In LAN mode, "no internet" now tells two problems apart:** the router has no internet, or the gateway cannot reach the router at all (unplugged cable, wrong card, or a virtual machine bridged to the wrong adapter).

### Fixed
- **The "Test connection" button on the Internet page could break the line it was testing.** Pressing it while the box was already dialed (or dialing) deleted the saved PPPoE user/password files. Everything kept working until the next drop or restart, and then the box could not log in again ("authentication failed") until WAN mode was applied again. The saved login is now left alone.
- **A wrong PPPoE password is now reported as a wrong password.** After two failed logins in a row the page blamed "another device dialing the same account" (flapping) instead. The refused-login message now wins whenever it is the latest thing in the log.
- **The PPPoE test names the real cause when the ISP says the account is already in use** ("Reject by concurrency control") instead of telling you the password is wrong.
- The VPN page no longer says "No nodes yet" (or an empty routing list) when the list simply has not loaded yet, for example right after an update or restart. It shows a loading placeholder, or a clear error with a Retry button, and keeps trying by itself. Your saved VPN profiles were never deleted.
- Collapsible sections (such as “Automatic renewal” and “Details and help”) no longer close by themselves a few seconds after you open them. The dashboard also keeps the scroll position of inner lists and the focused control when it refreshes.
- **Switching between LAN and WAN mode sometimes failed for no reason** with "interface ... does not carry 192.168.2.1". The check itself was unreliable; the card was fine.
- **The PPPoE test showed nothing** (no success, no failure) when the form had unsaved changes, which is always the case right after turning WAN mode on. The result now always shows.
- **Loading spinners and the side menu flickered** as if the page reloaded every few seconds.
- **PPPoE reconnects more reliably** after a restart of the box: the dial is stopped cleanly before it is started again.
- **`netrex-rescue lan` works even after `netrex-rescue full` went back to an older version.** Before, the command could disappear or fail in that case.
- **Backup line health check is stricter.** A reply only counts when it is a real DNS answer to the question Netrex asked (matching id, no error). A login page or router answering with an error, or a stray packet, no longer makes a dead line look healthy. The check id is random now.
- **The backup line card now says plainly that it is IPv4 only and that UPnP/port forwards do not follow the backup line.**
- **Backup internet line: a new "Policy routing" option, EXPERIMENTAL and off by default.** With a PPPoE main line, the normal switch can fail: Netrex says it moved to the backup line while traffic still tries the dead main line. The new option (Network → backup line) switches with a separate routing table that works with any main line. It has not been tested on a real two-card box yet, so leave it off unless you can test it. When it is off, nothing changes. Netrex only ever removes routes and rules it created itself: a route of your own with the same number on another card (including the LAN card) is never touched.
- **If the backup line itself fails while it is carrying your traffic and the main line is already back, traffic returns to the main line at once** instead of waiting out the full "wait before returning" delay with no internet.
- **Turning the backup line off, or changing which network card it uses, no longer leaves old routing behind (Netrex's own only)** that could keep traffic pinned to the wrong line.
- **If the gateway restarts while the main line is already down, the backup line can still take over** instead of waiting for the main line to come back once first.
- **The LAN network card can no longer be picked as the main or backup internet line**, and a card name that does not exist on the gateway is refused with a clear message instead of failing silently later.
- **Guest network: guests are now always sent to the gateway's DNS.** Before, a guest could use any DNS server (8.8.8.8, DoT/DoH aside) and skip domain blocking, per-device DNS rules and browsing history. Queries to other DNS servers are now redirected to the gateway, like for the normal LAN.
- **Guest network with HTTPS: the "waiting for approval" page can be reached.** The plain-HTTP side door that pending guests are sent to was blocked by the guest firewall.
- **Guest network blocks more places a guest has no business reaching:** the shared address range used by Tailscale and ISP networks (100.64.0.0/10), multicast and reserved addresses, and other special ranges, besides the private LAN ranges.
- **Guest network repairs itself:** if the guest interface loses its address, goes down or sits on the wrong LAN card, Netrex fixes it on the next check instead of reporting it healthy. If the DHCP/DNS service refuses the guest settings, Netrex no longer restarts it every 15 seconds; it waits five minutes (or until you change the settings).

### Added
- **Get a message when an unknown device joins your network.** Under **Network → New-device alert** you can enter a webhook address (ntfy, a Telegram bot, Home Assistant and similar services all accept one). Netrex then sends one message the first time it ever sees a device — including a static-IP device that never asks for an address — with its MAC, IP, name and maker when known. It alerts once per device only: known devices, guest-voucher devices and guest-network guests never trigger it, and restarts do not repeat it. A **Send test** button checks your address before you rely on it, failures are noted in the Activity log, and your webhook address is never written to any log.
- **External DNS mode for AdGuard Home / Pi-hole users.** A new card on the Network page lets a separate DNS server handle name lookups while Netrex keeps doing DHCP, routing, quotas, speed limits and the firewall. Devices are handed the external server automatically (the second server is optional, so filtering cannot be bypassed), IPv6 DNS can be set or switched off separately from IPv6 addresses, and guest-network devices follow the same server. While external mode is on, browsing history, domain blocklists and per-device DNS rules are off because they need the built-in DNS — the card says so before you save. Switching back restores everything, and the setting survives restarts and updates.

## [0.6.6] — 2026-12-13

> **⚠️ تحذير / WARNING — 0.6.5**
>
> **العربية:** التحديث من داخل لوحة التحكم في الإصدار **0.6.5** به عطل. لا تحمّل 0.6.5، ومن يستخدمه يجب أن يثبّت **0.6.6** يدويًا مرة واحدة فقط:
>
> **English:** The in-dashboard updater in **0.6.5** is broken. Do not install 0.6.5. If you already run it, install **0.6.6** by hand, once:
>
> ```bash
> cd /tmp && wget https://github.com/UserJoo9/Netrex/releases/download/v0.6.6/netrex_0.6.6_all.deb
> sudo apt-get install ./netrex_0.6.6_all.deb
> ```
>
> اتركه حتى ينتهي تمامًا، وبعدها يعمل التحديث من لوحة التحكم عادي. / Let it finish; afterwards dashboard updates work normally.
>
> لو انقطع الإنترنت بعد أي تحديث نفّذ / If internet is lost after any update, run: `sudo netrex-rescue full`

Added:
- **VPN state tags on every person and device.** While VPN sharing is on, **People & devices** shows a tag next to each person and device: *Through VPN*, *VPN-exempt* (skips the VPN), *VPN down, direct* (sharing is on but the tunnel is not up, so traffic goes out directly) or *Not through VPN* (outside the shared network, such as the guest VLAN). A person whose devices differ shows *Partly through VPN*. With VPN sharing switched off, no VPN tags are shown at all.
- **Updates can no longer leave the gateway offline: automatic rollback.** Before every update (from the dashboard or from `apt`/`dnf`/`pacman`) Netrex saves a copy of the working version, your settings, the database and the network setup (LAN card, PPPoE, DHCP/DNS). After the update it checks the service, the dashboard, the LAN and, if the internet worked before, the internet for up to 5 minutes. If anything is not working it puts the saved version and settings back by itself, starts it again and shows you the reason on the dashboard and in the Activity log. The check runs outside the application, so it still works if the new version cannot start, and it also finishes after a power cut in the middle of an update. A version that was rolled back is not installed automatically again. This protects every update **after** the one that brings it; the update that installs it only saves the working version.
- **A clear message before and after an update.** **System → Updates** now explains what will happen (a copy is saved, a short pause, the check and the automatic rollback) before you confirm, and shows the verified or rolled-back result afterwards. A rollback also shows a banner on every page until you dismiss it.
- **One emergency command if the internet is ever lost: `netrex-rescue`.** Run `sudo netrex-rescue full` on the box (keyboard and screen, or SSH) and it puts back the version saved before the last update and switches the box back to LAN mode behind your router, even when the dashboard is not reachable. `netrex-rescue lan` only goes back to the router, `netrex-rescue restore` only puts back the saved version, and `netrex-rescue` alone shows the state without changing anything. **System → Updates** and the README (English and Arabic) now say what to do if the internet is lost after an update, how to install the previous `.deb` by hand, and where the saved copy lives (`/var/lib/quota-gateway/rollback/`).

Changed:
- **The Internet page now tells one clear story.** The three separate cards for the line (status, "Renew now", "Automatic renewal") and the long "Line mode" card are merged into ONE "Internet line" card. At the top a single message says whether the internet is up, the one reason if it is not, and one "what to do" line, instead of several stacked warning boxes. The WAN mode switch is the only mode control; "Apply" stays greyed out with a short note when nothing changed; PPPoE fields, "Renew now" and automatic renewal close, with a note saying why, whenever WAN mode is off or the line is not connected. The PPPoE test no longer runs by itself in the background; the diagnosis already shows the reason. Technical details and the router guide are tucked into one "Details and help" section. Arabic and English match.
- **Updates keep the gateway running while they download and install.** The old version used to be stopped as soon as the update started, so every device had no DHCP/DNS during the whole download and package install, and for good if that step failed. It now stops only for the short moment the new version is configured. If the Python packages cannot be downloaded during an update, the installed ones are kept instead of leaving Netrex stopped.
- **An update no longer re-applies network settings that did not change.** The LAN card's NetworkManager profile (IPv4 and IPv6) is only re-activated, and dnsmasq only restarted, when its settings really changed, so a normal update causes no link blip.

Fixed:
- **A failed update is no longer hidden.** If installing an update failed, the dashboard still said "Installing — the box will restart" and then nothing happened. It now shows the real error from the package manager.
- **Updating from the dashboard no longer fails halfway.** The downloaded package was deleted while the installer was still reading it (the update stops Netrex itself, which made the dashboard give up early), so the update broke with "failed to read archive" and the version stayed the same. The package now stays until the install is done, and an interrupted install says so instead of showing an empty error.
- **Netrex no longer re-applies the network card every minute.** Since 0.6.5 the regular network check re-applied the LAN card's settings in NetworkManager every minute even when nothing had changed, and at start-up it could re-activate the card. In WAN mode with one network card, that card also carries the PPPoE line. It now leaves the card alone unless something really needs changing (and logs once why when it does). In WAN mode the card that carries the PPPoE line no longer looks for IPv6 from the network by itself (the provider's IPv6 comes over the PPPoE line).
- **Updates no longer cut the internet in WAN (PPPoE) mode.** Every update hung up the PPPoE line and dialed again at once; the provider often answered that instant second call with a dead connection, so the box could stay offline after an update. An update now leaves a working connection alone, and only re-dials (after a short pause) when the login or line settings really changed. An update also never replaces a saved PPPoE password with an empty one.
- **A failed switch back to LAN no longer leaves WAN mode without a connection.** If the line was down at that moment (for example right after a power cut) and the switch failed, the PPPoE connection stayed turned off while the settings went back to WAN, so there was no internet even after a restart. It is now turned back on.
- **Re-applying WAN mode waits before dialing again,** instead of hanging up and dialing in the same second.
- **Switching back to LAN works on virtual machines and single-card boxes again** (issue #124). Netrex refused cards that report their link state as "unknown" (common on VMware, VirtualBox and virtio) and said "no active wired LAN interface", and a box with one card whose name was also typed as the WAN card found no LAN card at all. A cable with a live link now counts, the single card is used for both, and when two cards tie the one Netrex used last wins.
- **A switch no longer fails with "DHCP is not bound" when the guest network is on.** With two networks the DHCP server listens differently, and Netrex mistook that for a failure.
- **A failed switch always brings WAN mode back when the box was in WAN mode,** even if the PPPoE connection was turned off or restarting at that moment (for example right after an update).
- **The "WAN mode" switch is now the only control.** The separate "Revert to LAN" button is gone (it left the switch showing ON). To go back, turn WAN mode off and press Apply; the switch then stays off.
- **Websites that stalled behind PPPoE after a repair now load.** When Netrex had to rebuild its internet-sharing rules, the PPPoE packet-size fix was missing, which can make many secure sites hang.
- **Quieter, shorter update messages.** Updating an already configured box now ends with a short "Updated, settings kept" note instead of the long first-install instructions, and a stray "Unit quota-gateway.service could not be found" line is gone.
- **PPPoE mode now recovers by itself after a power cut.** If the router comes back in routed mode and dials the same PPPoE account, the ISP (one session per username) never lets the box in. The WAN card now says so plainly ("your router has internet by itself ... put it back in bridge mode"). If the line stays down for 5 minutes and the router is proven to carry internet, the box switches to LAN mode by itself so the house is back online, and writes it to the Activity log. A normal bridged router is never affected, and it can be turned off with the `wan_auto_fallback` setting set to `0`.
- **The PPPoE dial is more patient at boot.** Its service now never gives up restarting and brings the network card up before dialing, so a modem or card that is slow after a power cut no longer stops the dial. The PPPoE problem message also only reads this boot's log, so an old session from before the power cut can no longer be blamed.
- **PPPoE problems leave a readable trail, and a normal stop is no longer a "failure".** The dial now logs its login and address negotiation to the system log (password hidden), so "the ISP hangs up 30 seconds after connecting" can be traced to its cause. One dropped session is no longer called "reconnecting over and over"; that message now needs two or more drops and shows how many. Stopping the dial service no longer ends as `status=5/NOTINSTALLED` / failed (that was pppd's normal exit code for a clean stop).
- **Changing the guest VLAN number no longer leaves the old guest network open.** If you changed the guest VLAN id (or turned the guest network off after changing it), the old guest network could stay switched on without its isolation, so anyone still using the old number could reach your LAN. The old network is now removed whenever the setting changes or the feature is turned off, and the isolation is always put in place before the guest network comes up (issue #126).
- **Upgrading an older install no longer risks Netrex not starting after a reboot.** On boxes installed before the rename, re-running the setup could leave the background service registered under the old name in a way some systems refuse to enable, so the gateway might not come back by itself after a restart. Setup now always registers it cleanly as `netrex`, with `quota-gateway` still working as a shortcut.
- **Renewing the public IP no longer gives up if stopping the dial reports an error.** It now clears the error and still re-dials, instead of possibly leaving the box with no connection at all.
- **A network profile whose name contains a colon no longer breaks the IPv6 DNS fix** on NetworkManager boxes — the profile is now found by its real name.

## [0.6.5] — 2026-12-12

Added:
- **Guest VLAN: a separate guest network that reaches the internet but not your LAN.** In **Network** → *Guest VLAN* you set a VLAN id, a subnet and a DHCP range. Guests on that VLAN get their own addresses and DNS, can browse the internet, and cannot reach any device on your LAN, the router's admin page or anything else on a private address; only DNS, DHCP, ping and the dashboard page that serves the waiting page are answered by the gateway. Vouchers and guest mode work as before, and People & devices shows a **VLAN** tag on devices that sit on it. It needs a VLAN-aware switch and access points that tag the guest WiFi with the VLAN id. Guests are counted against their quota, but per-person speed limits do not apply on the guest VLAN yet, and it is IPv4 only. With the switch off, nothing changes (issue #113).
- **Backup internet line with automatic failover (first stage).** In **Network** → *Backup internet line* you pick the network card that the second line is plugged into (it must already have an address from its own router, or give its gateway). Netrex asks a public DNS server through each line every few seconds; when the main line fails the chosen number of checks in a row and the backup answers, traffic moves to the backup by itself, and it moves back once the main line has answered steadily for the delay you set. The page shows both lines, which one is active and the last switch, and each switch is written to the Activity log. Connections that are open when the line changes reset once. This stage covers a backup line on a second network card behind a router; PPPoE as a second line, and load balancing, are not included. With the switch off nothing changes (issue #112).

Fixed:
- **The PPPoE test no longer refuses while the box is connecting.** It now waits for the running connection (up to 25 seconds) and tests that one, instead of showing "the box is already dialing". The result is one clean message in your language with the next step; the technical log is tucked under "Technical details".
- **Switching to PPPoE or back to LAN now shows live progress.** A step list (saving and stopping the old session, restarting, dialing, getting an address, checking the internet) with a spinner, the buttons stay locked while it works, and it ends with a clear success or failure message.
- **A failed switch between LAN and PPPoE, or a failed renew, no longer leaves the box without internet.** If applying the change fails, the box now puts the network card, the default route and the PPPoE dial back as they were. A renew that fails to re-dial tries once more, and the PPPoE test, a renew and a switch can no longer run at the same time and fight over the ISP's single session.
- **The System → Account tab is tidy again.** The Display name and Passkeys cards now line up with the password and 2FA cards in two even rows, instead of one being squeezed into a narrow strip.
- **Renewing the PPPoE IP no longer re-dials while the old session is still closing.** The box now waits until the old dial has really exited before dialing again, so the ISP does not see a second, dead session.
- **The WAN "Apply now" button is only active when there is something to apply.** In LAN mode with no changes it used to stay clickable, and the "pending change" notice stuck after you flipped the switch back.
- **LAN addresses are saved again on NetworkManager boxes with IPv6 on.** Saving them failed every minute with "Invalid IPv6 address" (and the same error was logged twice), which left the LAN card on "needs repair" and could block switching back to LAN. An unchanged error is now logged once.
- **Clear PPPoE problem messages.** The WAN card now says which stage is failing (link, login, session, IP address, internet) and what to do. "Needs repair" for the LAN card now lists the exact cause, and a failed switch between LAN and WAN says why it failed instead of a bare exit code.

Changed:
- **More of the old Quota Manager name is now Netrex.** The background service is now called `netrex` (`sudo systemctl status netrex`, `journalctl -u netrex`); the old name `quota-gateway` keeps working as a shortcut, and the update switches your box over by itself, with nothing to do. The commands shown in the dashboard (factory reset, turn off) and the README now use `netrex`, and the apt key is published as `netrex.gpg` (the old `quota-manager.gpg` stays for existing installs). Where the OpenWrt installer places the app and its service is renamed too; an existing OpenWrt install is moved to the new service name when you re-run the installer.
- Your settings, data, folders (`/etc/quota-gateway`, `/var/lib/quota-gateway`) and signed-update checks are unchanged.

## [0.6.3] — 2026-12-11

**The first release with signed update checksums**: from now on the updater can verify what it downloads. Installs older than this version cannot verify it; update to 0.6.3 once and later updates are verified.

Added:
- **Tags for unlimited and VPN-exempt people and devices.** On the Persons & Devices page, a person or device with unlimited usage now shows an **Unlimited** tag, and one exempted from VPN sharing shows a **Skips VPN share** tag. A person who has such a device inside gets **Has an unlimited device** / **Has a device that skips VPN share**, and when you expand the person you can see which devices carry the tag.
- **Change the admin name shown in the sidebar.** The user chip at the bottom of the sidebar no longer says "Admin" for good: open System, Account, Display name and type any name (up to 32 characters). The round picture shows its first letter, and an empty name goes back to "Admin". This is only the name shown in the dashboard; you still sign in with the same password.

- **You can now turn off the port 80 redirect to the dashboard.** Netrex sends any plain web request to the gateway address on port 80 (for example `http://192.168.2.1`) to the dashboard on port 8080. That also hid any other web server you run on the same address, such as nginx, which then showed Netrex's "Not Found" page. Set `panel_port80_redirect: false` under `engine:` in `/etc/quota-gateway/config.yaml` and restart the service to leave port 80 to your own server; the default is `true`, so nothing changes unless you set it. The choice is kept across updates, and the sign-in page shown to new guests is not affected (issue #107).

Changed:
- **The usage forecast no longer goes blank when no renewal date is set.** If you leave the renewal day empty (manual mode), the dashboard now counts a 30-day cycle from the day of your last manual reset and uses it for "Projected at renewal", the days left, and the pace advice (comfortable, running out, or needs an extra bundle). It is clearly marked as an estimate, in English and Arabic. The daily "split what is left over the days" mode works in this case too, pacing towards the same estimated renewal.

Fixed:
- **The VPN connects again when your internet provider's DNS refuses queries coming from the VPN server.** When the box used its provider's DNS, name lookups were sent through the tunnel, the provider refused them, and the connection check waited and then failed with "DNS-through-tunnel". Name lookups are now answered locally by the VPN engine instead of being forwarded through the tunnel.
- **The VPN no longer refuses to connect with "DNS-through-tunnel check failed" when the tunnel is actually fine.** The final check fetched a second website through the tunnel and failed the whole connection if that one fetch failed ("Cannot assign requested address" or no response), even though the first connection test had passed and names resolved normally. That check now looks at what it is really about: whether a fresh name lookup after the tunnel comes up returns a real public address. A lookup that fails or returns a fake address still fails the connection.
- **Settings you changed no longer go back to the defaults when Netrex is updated.** Every update re-ran the setup step, which wrote a fresh settings file and only kept a few values (the bundle, time zone, WAN mode). Your own network layout (the client address range and DHCP pool, lease time, router and uplink addresses), the dashboard port, the HTTPS certificate settings, the browsing-history retention, the IPv6 options, the speed-limit tuning and any other option you had set in the settings file were silently reset on each update. They are now all carried over, so an update leaves them as you set them.
- The settings file (`config.yaml`) is now saved safely when you turn HTTPS on or off or switch between LAN and WAN mode: it is written in one step, so a power cut at the wrong moment can no longer leave a half-written file behind.
- Two-step verification, passkeys, saved VPN servers, the active VPN connection and your other dashboard settings were checked across restarts and now have automated tests proving they stay saved.
- **The Netrex name now sits right next to the logo in the Arabic dashboard.** In Arabic the name was pushed to the far side of the sidebar, leaving a wide gap between it and the logo. It now stays beside the logo in both languages, with the collapse button at the other end.

## [0.6.2] — 2026-12-08

**Important: if you are on 0.6.1, your VPN is broken until you install this version.** In 0.6.1 the VPN refuses to connect ("TUN interface quota-vpn is not up") even with a perfectly good config. Update to 0.6.2 as soon as you can; nothing else needs to be done (issue #94).

Added:
- **Move the network to a new server without a second DHCP server.** Install Netrex on the new machine on the same network: before it hands out any address it looks for another Netrex, another DHCP server and anyone already using the gateway address. If it finds one, it stays on standby (no DHCP, no gateway address) and says so. Open **Server migration** on the new machine, pick the old server, type the 8-digit code the old server shows, press **Approve and hand over** on the old server and then **Take over now** on the new one. All people, devices, fixed IPs, usage and settings are copied over an encrypted link and checked before anything is replaced, the old server steps aside and the new one takes the network in a few seconds. Devices keep their IP addresses. If the new server is not healthy, the old one takes the network back by itself. To move back later, do the same thing the other way round.
- **Delete browsing records for a person or a device.** Open a person's or a device's card (or pick a device on the Insights page) and press **Delete records…**. Choose the last 24 hours, the last 7 days, the last 30 days, a custom from/to range, or everything. The dialog first tells you how many records match and only deletes after you press **Delete** to confirm. For a person, the records of all their devices are deleted. This only erases the sites and apps that were recorded; the data they used (GB) still counts, so their quota and the bundle totals do not change. Each deletion is noted in the Activity log.
- **More than one fixed IP for the same device.** Under Network → Fixed IP addresses you can now reserve several addresses for one device. Adding a new address no longer replaces the one it already had. The first address is the one the device gets automatically; the others stay held for that device only, so no other device is ever given them, and any traffic from them is counted on that device. Each address has its own delete button.

Changed:
- More of the old name is gone from the inside: the program now introduces itself as Netrex when it downloads blocklists, updates and VPN lists. Nothing you set up changes: the service names, folders, data, settings and update path are the same, so existing installs update with nothing to do.

Fixed:
- After reserving an IP for a device that was already connected, the Persons & Devices page could keep switching the device between its old and its new address. It now shows one address and stays on it.
- The small text under the usage ring on Overview no longer spills outside the ring.
- Since 0.6.1 the VPN could refuse to connect with "TUN interface quota-vpn is not up", even with a working config. The tunnel was up; the check only expected Linux to call it "up", while Linux reports a VPN tunnel as "unknown". The check now accepts that, so the VPN connects again. Reported by @Y3bs in #94.

## [0.6.1] — 2026-12-06

Added:
- **Speed limits now tell you when they cannot work.** Limits set for a person or a device only apply when speed shaping is switched on and the line speed (total download / upload) is filled in under Network. If either is missing, the limit fields and the Network page now say so, instead of the limits silently doing nothing.
- **You are told who signed you out.** The dashboard allows one signed-in device at a time. If someone else signs in with the admin password and your session ends, your sign-in screen now says who took over: their IP address, MAC address and device name (when the gateway knows them) and the time, so you can tell whether it was you or someone who has the password. Only the device that was signed out sees this, and the Activity log records the sign-in too. If it was not you, change the admin password.
- **The gateway no longer goes to sleep.** Closing the laptop lid or leaving it idle used to suspend the gateway, which cut the internet for every device and stopped counting usage until the laptop woke up. The gateway now turns sleep off by itself when it starts (and the setup script does the same), with nothing to do after an update. If you really want the laptop to be able to sleep, set `prevent_sleep: false` under `engine:` in the config file.
- **Login protection settings** (Security → Firewall). You can now choose how many wrong sign-in attempts lock the sign-in, and for how long, instead of the fixed 12 attempts and 30 minutes. The lockout still guards the dashboard against password guessing, and the sign-in page now tells you how long to wait when it locks. Contributed by @compnew2006.

Fixed:
- With speed limits switched off, the gateway no longer re-runs its speed-limit clean-up every few seconds and fills the log with warnings; in a LAN-only setup it also no longer complains about a missing second virtual network card.
- Unbanning an address whose temporary ban had just expired no longer fails with an error or switches the firewall off.
- Signing in on a second device, signing out or changing the password now ends the older dashboard session right away. Before, the older screen kept showing live data until you refreshed it, even though it was no longer signed in; now it returns to the sign-in page by itself.
- A typo in a firewall rule could switch the whole firewall off until it was fixed; bad rules are now rejected before anything is applied. Contributed by @compnew2006.
- If a saved firewall setup turned out to be broken, the gateway used to start with no firewall rules at all until you fixed it; it now starts with the last rules that worked, and keeps the broken setup aside so nothing is lost. Contributed by @compnew2006.
- The DNS & ad blocking tab no longer tries to show thousands of domain rules at once — long rule lists are now split into pages of 50, so the tab stays fast even with very large imported blocklists. Contributed by @compnew2006.
- Moving the cable to a different gateway network card could stop new devices from getting an address, even while DNS and internet still seemed to work. The gateway now detects the active card and reconnects DHCP and speed limits to it automatically, including after a restart, so devices can join and renew without manual network-file edits. Contributed by @compnew2006.
- If the browsing-history recorder stopped working, the Insights page showed an empty history with no hint that anything was wrong. It now keeps recording through one-off errors, and if it does stop, the page says so with a warning and the time of the last record instead of showing an empty history. Contributed by @compnew2006.
- If the browsing-history recorder stopped altogether, it stayed stopped until the gateway was restarted. It now restarts itself on the next check, so the history resumes on its own. Contributed by @compnew2006.
- The VPN page could show "Via VPN" next to people and devices whose traffic was actually going direct, because the VPN was off or VPN sharing was off. The label now shows where traffic really goes, and the page says why when it is direct. Contributed by @compnew2006.
- The Overview page showed two different usage totals — one for the current bundle period, one for the last 30 days — without saying which was which, so they looked contradictory. Each number now states the period it covers, and the daily averages say whether they are for this period or the last 30 days. Contributed by @compnew2006.
- The VPN no longer says 'Connected' until the tunnel is actually verified. Contributed by @compnew2006.
- If the gateway starts while the internet is still down, the VPN now retries on its own a few times with growing pauses instead of staying off until you press Connect. Contributed by @compnew2006.
- VPN share now says clearly it covers IPv4 only — IPv6 traffic was never going through the tunnel. Contributed by @compnew2006.

## [0.6.0] — 2026-11-27

Added:
- **Internet schedule** (new page). Turn the internet off at set times of the week for chosen people (all their devices) or single devices: bedtime on school nights, study time, meal times. One click starts from a ready plan ("School nights", "Every night", "Study time", "Meal times"); a schedule can have several times, a time can run past midnight, and dates can be marked as days off (holidays, Eid). **Bonus time** gives a few extra minutes without changing the schedule. **Always allowed** sites (a school platform, a study site) keep working during every schedule. While a schedule is on, the device's card shows when the internet comes back, the home network (printer, shared drives, the dashboard) keeps working, and the cut is done by the gateway itself, so it works on any phone, tablet, TV or console with no app. Each device gets its end time in the system kernel, so it comes back online on time even if the gateway service restarts or stops. Sites on the "always allowed" list only open on devices that look names up through the gateway; a phone with Private DNS (or a browser with secure DNS) turned on keeps them blocked during a schedule. Contributed by @amr-elgharip2006. Closes #32.

- **UPnP and NAT-PMP** (Security → UPnP, off by default). Games, consoles, torrent clients and cameras can open the ports they need by themselves instead of you writing port-forwards by hand. Each device can only open ports for itself, a port range and your own blocked-ports list limit what can be opened, and the dashboard and remote-admin ports can never be opened. The page shows every open port with the device that asked for it, and you can remove one or clear them all. On the direct (PPPoE) connection it works by itself. Behind your provider's router the gateway also asks the router to open the same port (the router needs UPnP turned on and a public IP, not a shared CGNAT address); the page says clearly when something is missing. One click installs the service on Debian, Ubuntu and Kali. IPv4 only.

Changed:
- The gateway service can now also be reached as `netrex`: `sudo systemctl status netrex`, `sudo journalctl -u netrex`. The old name `quota-gateway` keeps working too, so nothing you already use changes. The link is added the next time the gateway updates.
- **The packages are now named Netrex.** The files are `netrex_<version>_all.deb`, `netrex-<version>-1.noarch.rpm`, `netrex-<version>-1-any.pkg.tar.zst` and `netrex-<version>.tar.gz`, and the apt command is `sudo apt-get install netrex`. If you installed it as `quota-manager`, the dashboard updater, `apt-get install netrex` and `dnf install` move you over by themselves: the old package is replaced, and your settings, data and users stay where they were. Nothing else was renamed (service, folders and database are unchanged).
- A new version is now published only after all the tests and the install checks on Debian, Ubuntu, Fedora and Arch pass on exactly that version. Contributed by @compnew2006.

Fixed:
- **Country blocking and the dashboard port in the firewall rules.** Blocking countries had no effect even when switched on, and when the dashboard was opened on the internet (WAN mode) the firewall rule always used port 8080 instead of the port you set. Both now follow your settings.
- A short hiccup while the gateway updated its list of cut-off devices could switch off counting and blocking for everyone until a restart, or let a cut-off device through for a moment. The list is now changed in one step: if that step fails, the old list stays in force and the gateway simply tries again 15 seconds later. Contributed by @compnew2006.
- If saving usage failed for a moment (for example the database was busy), those 15 seconds of usage were lost and the check that cuts off people over their limit was skipped for that round. The usage is now kept and saved on the next round, and the check always runs. Reported by @compnew2006 in #52.
- A guest who typed a valid code could get an error even though the code was accepted, and then be told the code was already used. The approval now always comes back, and a guest who retries gets the same approval again. Contributed by @compnew2006.
- The security filter on the dashboard (for access from outside the home) now checks a request's size as it arrives and keeps its memory bounded, so a flood of large or never-ending requests can no longer slow the gateway down. Access from inside the home is unchanged. Contributed by @compnew2006.
- README: a one-line, safe way to back up the gateway's data while it runs, plus a restore guide. Contributed by @compnew2006.
- **Share** (files sent between devices at home) can no longer fill the gateway's disk: one file can be up to 4 GB, all shared files together up to 16 GB, and the gateway always keeps 1 GB free for itself. A file that does not fit is refused with a clear message instead of being half-saved. Contributed by @compnew2006.
- The guest waiting page: entering a guest code now also works when the same browser is logged in to the dashboard, the "start browsing" button gets the focus after approval, hidden parts stay hidden, and the pulsing animation stops for people who turned off motion on their device. Contributed by @compnew2006.
- Website block/allow rules were rebuilt every time the gateway started, so their numbers changed on each restart. They are now kept as they are. If an older version was interrupted in the middle of that rebuild (for example by a power cut), the rules it left behind are put back on the next start instead of being lost. Reported by @rmustafar3-gif in #71. Contributed by @compnew2006.

## [0.5.11] — 2026-11-24

Changed:
- **Quota Manager is now called Netrex.** Same project, same features and the same settings: only the name and logo changed. Your people, devices, usage and dashboard login stay as they are, and the update installs the usual way from the dashboard or apt. The GitHub page moved to `github.com/UserJoo9/Netrex` (old links forward there), and gateways on 0.5.8 or newer switch their apt source to the new address on their own. If your gateway is older than 0.5.8 and you update with apt, update once from the dashboard first, or point the apt source at `https://UserJoo9.github.io/Netrex` (see the README).

## [0.5.10] — 2026-11-22

Added:
- **Network drives** (Share page). Share a hard disk or flash drive plugged into the gateway, or a folder another PC or the router already shares, with the devices at home at one address (`\\192.168.2.1\<name>` or `smb://192.168.2.1/<name>`), no password. For each share you choose who gets in: every device with internet, or only the devices you pick, and each device can be given read-write, read-only or no access. Devices that are cut off (quota used up, paused, a guest still waiting for approval) never get in. Shares are only reachable from the home network, never from the internet side, and come back on their own after a reboot or when a disk is plugged back in. The page installs Samba the first time. The system disk is never offered. Contributed by @amr-elgharip2006.
- **Restart and factory reset** (System → Power). Restart the gateway or reboot the whole machine from the dashboard. Factory reset puts every setting back to how a fresh install starts, without uninstalling: optionally keep people, devices, fixed IPs, the bundle, this month's usage and the dashboard password. The line mode (LAN/WAN) and the PPPoE login always stay so the internet keeps working, and the database is backed up to `/var/lib/quota-gateway/backups/` first. Contributed by @amr-elgharip2006.

Fixed:
- Deleting a device (or a person) gave the data it had used back to the bundle and to that person's allowance, so removing a device that had used 30 GB made 30 GB "free" again. The internet provider already counted those GB, so they now keep counting: for the person who used them, and for the bundle even after the person is deleted. Data used by devices deleted before this update counts toward the bundle again after updating, without being assigned to anyone. Correcting a person's usage by hand (usage calibration) also works on their total, deleted devices included.

## [0.5.9] — 2026-11-22

Added:
- **Turn the gateway off from the dashboard** (System → Power). It stops everything the gateway runs and keeps it off after a reboot, removes its firewall and speed-limit rules, and can also power the computer off. Turn DHCP back on in the router first (and, if it is bridged, let it dial the ISP itself again), or the home stays offline. To turn it back on: `sudo systemctl enable --now dnsmasq quota-gateway`. Contributed by @amr-elgharip2006.
- In WAN mode the gateway now notices a PPPoE session that is connected but carries no internet (on We/ETIS lines this shows up as a `100.127.x.x` address) and re-dials by itself after two minutes, waiting longer between attempts (3, 5, 10, then 15 minutes) so the line is never hammered. Contributed by @amr-elgharip2006.

Fixed:
- Devices stopped getting an IP address a day or so after a per-person or per-device website block, or a per-device DNS server, was added. Those rules were written in a form DNS does not accept, so the next DNS restart (a reboot, a network change) failed and took DHCP and DNS down for the whole home. Such rules are no longer written that way, a per-device DNS server is now handed to that device directly, and if DNS ever rejects a new rules file the gateway puts the last working one back. Updating repairs an affected gateway on its own. Note: website block/allow rules apply to every device; per-person and per-device website rules are skipped (with a warning in the log) because DNS cannot apply them to one device. Reported by @osamaadel89010-cpu. Contributed by @amr-elgharip2006.
- WAN mode could end up with a dead `100.127.x.x` address. We/ETIS allow one session per account, and three things could open a second one: renewing the public IP re-dialed instantly while the ISP still held the old session; the PPPoE connection re-dialed instantly after a drop; and "Test PPPoE connection" dialed a second session next to the live one. Renewing now waits 10 seconds between hanging up and dialing, the connection waits 20 seconds before re-dialing and notices a dead session within about a minute, and the test checks the live connection instead of dialing again. Existing gateways pick up the new connection settings on the next start. Contributed by @amr-elgharip2006.

## [0.5.8] — 2026-11-20

Added:
- **Guest vouchers.** Administrators can create one-use guest vouchers with an optional expiry, review their status and revoke unused codes. A guest on the waiting page can enter a voucher to receive the allowance assigned to that code. Pending guests now show as "Pending approval" in the dashboard instead of looking like a quota cut. Contributed by @compnew2006.
- The dashboard now says **why** a person or device has no internet: not assigned a quota yet, paused by the admin, monthly quota used up, or daily limit reached. Cut devices and people are highlighted in the list, and a person with only some devices cut shows "2/3 cut".
- New devices that are waiting for a quota show as "Unassigned" instead of "Blocked", and the quota dropdown shows "Disabled (0 GB - unassigned)" instead of misleadingly showing "Auto".

Changed:
- Preparing for the project's new name (Netrex): the update check now looks for new releases under the new project address first and under the current one as a fallback, so updates keep arriving before, during and after the move. Nothing changes for you now.
- On Debian/Ubuntu, if your gateway still gets updates from the old apt address, it now switches to the new address by itself as soon as the new one is online, so `apt update` keeps working after the move. Nothing to do by hand.

Fixed:
- A new device that joined the network (0 GB, waiting for a quota) stayed cut even after "Unlimited usage" was switched on. Unlimited now opens it immediately. Reported by @Y3bs.
- Switching Internet access on for a device or person that is still waiting for a quota now takes effect at once: they join the shared pool. Before, the switch flipped back and looked broken.
- Installing on systems whose package manager has no internet during installation (Arch / CachyOS) no longer prints a wall of connection errors: the installer notices in two seconds and finishes the setup in the background. If that quick check is wrong (a slow connection, or a custom pip mirror instead of pypi.org), the installer still tries the normal download before reporting a problem.

## [0.5.7] — 2026-11-16

Fixed:
- Updating a gateway in WAN mode (the box dials PPPoE itself) could leave every device without an IP address: the installer picked the internal speed-limit interface `ifb0` instead of the real network card and moved DHCP, the firewall and speed limits onto it. This only happened when the network card's name sorts after `ifb0` (for example `lan0`, `net0`, `usb0`); the usual names (`eth0`, `enp…`, `eno…`, `ens…`) were not affected. The installer now only auto-picks real network cards and, on an update, keeps the card you already had. Reported and fixed by @amr-elgharip2006.
- If your gateway was hit by this, updating to 0.5.7 repairs it. To repair it by hand: `sudo LAN_IF=<your card> bash /opt/quota-manager/scripts/post_install.sh`.
- After a restart of the gateway, devices could get an IP but no internet because DNS on the gateway address (`192.168.2.1`) did not answer until DNS was restarted by hand. The gateway now restarts DNS by itself when it has to re-add that address at startup.
- Installing the Arch package (seen on CachyOS) stopped with "Network is unreachable" and left the program not set up, even with working internet. The installer now finishes the setup by itself about a minute after the package is installed. If you already hit this on 0.5.6, run `sudo bash /opt/quota-manager/scripts/post_install.sh arch` once, or just install 0.5.7.

## [0.5.6] — 2026-11-15

Added:
- The "waiting for approval" card now shows each new device's name, MAC address, IP and maker, so you can tell exactly who is asking to join before you approve. (If the MAC is partly hidden as "••", turn off the privacy hiding in the dashboard settings.)
- Passkeys: sign in to the dashboard with your device's fingerprint, face or PIN instead of typing the password. Add one from System > Account. Works only when the dashboard is opened over HTTPS by name (for example its Tailscale address), not on a plain IP address. Contributed by Omar Suleiman (@iomarsuleiman).

Fixed:
- A new device that opened the dashboard over HTTPS saw "Safari can't open the page / the server unexpectedly dropped the connection" instead of the waiting-for-approval page. It now lands on the approval page correctly.
- With HTTPS turned on, a new guest who opened any website (or whose phone showed "sign in to network") got a dropped connection and never saw the waiting-for-approval page. The page now opens normally for guests while the dashboard itself stays HTTPS-only. (Uses port 8081 on the gateway; change or turn it off with `captive_http_port` in config.yaml.)
- Installing without a working internet connection used to finish as if everything was fine, but the program could not start. The installer now retries the download and, if it still fails, clearly says the setup is not finished and shows the one command to run once the machine is online.

## [0.5.5] — 2026-11-09

Added:
- A device that sets its own (static) IP is now cut off automatically. Before, it only showed under "Unmanaged devices" and kept its internet. It stays cut until you act on it, from the People page > Unmanaged devices:
  - **Manage** adds it as a normal device that keeps its IP (it starts at 0 GB, so give it an allowance to connect it). It is then counted and controlled per person like everyone else.
  - **Allow** lets it keep its internet without managing it.
  - A switch there turns the automatic cut-off off.
- The cut takes up to about 1.5 minutes after the device appears (the network is scanned every minute).
- Heads-up: any device you set up with its own fixed IP (printer, camera, NAS...) is cut after this update until you press **Allow** (or **Manage**) on it in People > Unmanaged devices.

## [0.5.4] — 2026-11-08

Added:
- Fedora (.rpm), Arch / Manjaro (.pkg.tar.zst) and a generic tarball with `install.sh` for any systemd distro, built on every release next to the .deb. The updater installs the right file for how the box was set up (issue #15). Debian behaviour is unchanged. Fedora/Arch/tarball are new in this release and have only been tested in containers so far - please report anything odd on a real box.
- When everyone runs out of quota and nobody has an add-on pack, the internet now opens for all instead of staying cut (the speed is poor anyway, but better than nothing). It is on by default; you can switch it off under Quota > Open when everyone is out.
- The moment an add-on pack, a top-up or a bigger bundle adds GB, the box closes again for the people who are out. What was used while it was open is not deducted from the new GB.
- /share and /milestone have an Arabic / English switch (remembered per browser).
- /share: a Cancel button for uploads in progress (files and folders). A cancelled upload leaves nothing half-written on the box.

Fixed:
- OpenWrt 25.12+: the install steps used `opkg`, which that release no longer has (it uses `apk`). There is now `scripts/install_openwrt.sh` that detects `apk` or `opkg` and sets everything up (experimental; x86_64/aarch64 recommended).
- In "Daily plan", the disabled "split the rest over the days" option now says why (it needs a reset day) right next to it.
- In a person's card, the allowance section no longer repeats the word "Allowance" twice.
- The update check no longer hides the "What's new" button just after a release, while GitHub still serves the old changelog.

## [0.5.3] — 2026-11-06

Added:
- Optional daily quota (off by default). Turn it on from Quota > Daily quota, then give each person a plan in their card.
- Two modes: a fixed amount every day (for example 5 GB), or split what is left of the month equally over the days that are left. The day runs from 12:00 AM to 12:00 AM, and the monthly quota stays the hard limit.
- What a person did not use today can move to the next day (and keep rolling) or be spread over the remaining days.
- Pick heavier days (a date and an amount): the other days share the rest equally. Changes apply immediately.
- A person's devices can share the daily pool, get an equal slice each, or a fixed share set on each device's card.
- Enabling or changing a plan in the middle of the day never cuts anyone: what was already used today is deducted and today's share is still available.
- Top-ups and packs for the person or the whole house simply raise the month and the plan re-splits. A pack for one device keeps that device working.
- At the daily limit the person's devices stop until midnight (the status says "Daily limit") and come back by themselves.
- Optionally the person can adjust their own plan (never the total) from their usage page (/milestone).

Fixed:
- Updating from the panel no longer switches a WAN-mode box back to LAN (the PPPoE login and NIC are kept).
- A failure in the update's network setup step no longer leaves the package half-installed with the service disabled.
- The collapsed (narrow) sidebar came out broken, with no button to bring it back. It now shows only the icons, with the collapse/expand button right under the logo.
- The "What's new" window showed the release notes as raw text (stray ### and ** marks). It now shows proper headings, bullets and bold text, and English notes read left-to-right inside the Arabic interface.
- The "What's new" window had both an X and two buttons (Close and Cancel). It now has the X and a single Close button.

## [0.5.1] — 2026-11-03

Fixed:
- Picking from a list in the side panel (for example "Belongs to") snapped back before you could press Save. The panel now waits while you have an unsaved pick or toggle.
- The dashboard felt slow on weak machines and inside virtual machines. It now starts with the light look there (no animated background); you can turn the effects back on in System > Appearance. The animated background is also about 30% lighter everywhere, and a background tab no longer redraws.
- Counters stopped after a device got an IPv6 address (LAN mode with the ARP lock on). IPv6 addresses are now skipped for that list.
- Docs: the virtual-machine guide now explains why the VM must be bridged to a wired adapter (a Wi-Fi bridge makes the internet look fine but nothing is counted or limited), plus quick checks.

## [0.5.0] — 2026-10-25

### Added — the new dashboard
- **One new dashboard for everything.** It opens at the usual address (`/`) and replaces the old one completely — the old dashboard was removed. Old bookmarks to the preview address (`/ui/`) forward automatically.
- **Look & feel**: dark by default with a light mode, full **Arabic (right-to-left) and English**, accent colours, six ready-made **system themes** (Cobalt, Emerald, Violet, Crimson, Amber, Nord), animated background effects (Mesh, Dust, Rain, Orbs — or off), adjustable density, and a **privacy eye** that hides names and device addresses before you share your screen. A short welcome guide appears on first run.
- **Overview**: live bundle ring, remaining GB, days left, daily average and projected usage; live traffic chart (live speed / usage by day / top devices right now); status tiles for internet, devices, VPN and security; top consumers; and a "needs attention" list.
- **People & devices**: add and edit people and devices, top up, move a device to another person, kick, block or blacklist, approve new guests, set speed limits, unlimited usage, VPN bypass and custom DNS. Opening a person or a device opens just that one. Your gateway stays pinned at the top: you can cut its internet if you need to, but it is protected from being deleted or blacklisted.
- **Quota**: bundle size, renewal day, top-up and recharge packs.
- **Network**: line speed limits, VPN sharing, random-MAC gate, MAC whitelist/blacklist, fixed IP reservations, and guest / new-device rules including *stop new connections*.
- **Internet**: line status, public IP renewal and schedule, IPv6 status and check, **remote access with Tailscale**, and the **WAN / PPPoE card** — test your connection, apply or revert with a two-step confirmation.
- **Security**: firewall with apply / revert and a rollback timer, rules, port forwards, bans, HTTPS, and the DNS ad-blocking shield with categories, custom rules and list import.
- **VPN**: connect / disconnect, add, edit, test and delete servers, choose who goes through the VPN, live speed and logs.
- **Insights**: usage reports and top consumers per device and period.
- **Share**: file, folder and text sharing, plus **live device-to-device transfer** (files, multiple files or whole folders, with accept / decline and progress).
- **Public pages** (`/share`, `/milestone`, `/report`, the guest approval portal and the calibration page) redesigned to match the new dashboard: same colours and fonts, light / dark following your dashboard choice, better on phones. Behaviour is unchanged.
- **Share page (`/share`)** redesigned to match the new dashboard: same colours and fonts, light / dark following your dashboard choice (plus a quick toggle), cleaner file and device cards, better on phones. Upload, download and live-transfer behaviour is unchanged.
- **System**: appearance, password, two-factor sign-in, updates and logs.
- Every feature of the old dashboard has a home in the new one, except the old speedometer gauge styles, which are replaced by the new bundle ring and system themes.

### Added — LAN monitoring
- **Local network (LAN) traffic is now tracked next to the internet**: per person, per device and per day. A **WAN | LAN** switch above the Overview chart gives you the same three views (live speed, usage by day, top devices) for each, and every person and device shows its internet and local usage side by side. LAN is for monitoring only — it never counts against the bundle.
- What the gateway can see: traffic between a device and the router, a NAS or other hosts on the router's network, and between a device and the gateway itself (dashboard, sharing, direct transfer). Devices talking to each other on the same Wi-Fi go through the router directly and cannot be seen by the gateway.
- **Smart bundle tips** on the Overview: when the bundle runs out you get quick top-up buttons, when it will not last until renewal you get a daily-usage target, and otherwise a projection of what will be left. (Only record top-ups you have actually bought and activated with your provider.)

### Added — network
- **Live traffic names every destination**: when a server has no website name, the page shows who owns it instead of a bare number, and remembers it. Only the destination address is looked up; turn it off with `history.ip_owner_lookup: false`.
- **IPv6 for every device (dual-stack)**: each device gets an IPv6 address next to its IPv4 one. IPv6 traffic counts against the allowance, is cut together with IPv4 when a device is blocked or over quota, and obeys speed limits.
- **Smart IPv6 fallback**: if your provider has no IPv6, apps switch to IPv4 instantly instead of hanging. The system re-checks every 10 minutes and turns IPv6 on by itself when it becomes available.
- **Static IPv6 reservation** (optional) next to the static IPv4 one.
- **Bypass warning**: a device that takes IPv6 straight from your router shows an "IPv6 bypass" tag — turn off IPv6 / Router Advertisement on the router to fix it.
- **Reach your dashboard from anywhere with Tailscale**: Internet page → *Remote access*. Install, sign in once and get a private, encrypted address for the dashboard that works from any network, with nothing to open on your public IP. Many internet lines block or drop connections coming from outside, and this works around that.
- **Installing Tailscale no longer cuts the internet**: the gateway now re-checks forwarding, the NAT table and its packet engine right after the install and every few seconds, and restores whatever a package install removed - no service restart needed. Install progress shows four simple steps instead of the installer's raw output, and the card lists your other Tailscale devices (online, direct or relayed).
- **Alerts stay until you dismiss them**: the "suspicious activity" card on Overview (failed logins + firewall blocks) no longer disappears after an hour - it stays until you press *Mark as seen*, and comes back only for new activity. The live speed chart also survives a page refresh now: the gateway remembers the last few minutes.
- **First sign-in no longer looks stuck**: when the quick-setup dialog opened right after signing in, the dashboard behind it was not drawn until the dialog was closed. It is drawn immediately now.

### Changed
- **Telegram alerts for IP changes were removed**: they are no longer needed because the Tailscale address does not change when your public IP does.
- **Live traffic shows real destinations**: next to a device uploading a video you now see the sites receiving it (for example `facebook.com ⬆ 2.1 Mbps`), taken from the real connections. The guessed app labels ("TikTok", "Idle / Background") are gone because they could be wrong.
- **Settings survive re-running setup**: Firewall, DNS and VPN settings are kept (the previous `config.yaml` is backed up as `config.yaml.prev`) instead of silently going back to defaults.
- The setup script no longer disables IPv6. **Updating needs no manual step** — the new version turns IPv6 on by itself.
- **Firewall snapshots** moved out of the project folder, so replacing the folder cannot remove them.

### Fixed
- **Guest approval portal**: its status polling, automatic redirect and "Check now" button were blocked by an over-strict browser security policy; they now work.
- **Dashboard reachable from the internet with remote access off**: when the box sits behind the ISP router, anyone who reached your public IP on the dashboard port (through a router port-forward, DMZ or UPnP) could open the login page even though the firewall switch was off. The switch is now **"Allow dashboard access from the internet"** and, while off (the default), new connections to the dashboard from outside your home networks are refused by the gateway itself. Turn it on only if you want remote access.
- **Firewall no longer switches itself off after an update**: if its rules disappear they are restored within seconds (failed attempts retry every minute), and your firewall settings are backed up next to the database.
- **Old look after an update**: browsers kept an old copy of the page scripts; they are now re-checked on every load, so no more Ctrl+F5.
- **Phantom "Guest" devices** after enabling IPv6 (named "0" or a long number) are ignored now.
- **VPN share "Connected" but no internet**: the VPN client now resolves its server through the system DNS, and the server address is resolved before the tunnel starts.
- **VPN sharing stopped the internet when IPv6 was on**: fixed automatically on update. `dhcp.ipv6_enable: false` now fully switches IPv6 off again.
- **Phantom "online" lights**: a device that left or was switched off no longer stays green for hours.
- **Misleading "98%" in Live traffic**: a quiet network now says "idle" instead of showing a fake share.
- **More accurate live speeds**: calculated over the real measuring period, and stale readings are no longer shown.
- **Firewall "Revert" did nothing** after a single Apply since boot, and later Applies kept reverting to the very first one. Revert now goes back exactly one step and the result survives a restart.
- **IPv6 "Check" button** showed "not initialized" (HTTP 503); it works now.
- **Live transfer to another device**: a multi-file / folder send (ZIP) was reported as a cancelled download by the browser, and on some runs the first bytes of a file were lost when the receiver's download started a moment late. Both fixed.
- **Share page**: after sharing a text it stayed out of the list (and in the text box) until you left the page; dropping files in the drop zone now falls back to a plain file drop when the browser gives no folder entries.
- **System → Logs**: the ERROR filter no longer shows warnings that merely contain the word "error".
- **Small polish**: enabling HTTPS and removing a MAC from the allow/deny list now ask for a second tap; DNS category names and common error messages (wrong password, wrong 2FA code, update check refused) show in Arabic; a note on the firewall rules card explains that LAN-mode rules from the local network have no effect.

## [0.4.3] — 2026-10-19

### Added
- **Live Traffic Bandwidth Monitor & Top Consumer Radar**:
  - Added a dedicated **Live traffic** view in the Browsing History section placed right before "Top Apps & Platforms".
  - **Real-Time Bandwidth Speedometer & Live Graph**: Displays an interactive, real-time download and upload throughput graph updating every 2 seconds, tracking total active network traffic, peak bandwidth, and live download and upload line speeds.
  - **Top Consumer Spotlight**: Instantly identifies the device consuming the highest amount of bandwidth right now, showing the device name, user, IP address, exact speed (e.g., in Mbps/Kbps), and percentage share of current household traffic.
  - **Active App & Platform Detection**: Automatically detects and shows what each device is actively doing or streaming (e.g. YouTube, TikTok, Netflix, Google, Steam, Zoom, Shahid VIP, etc.) with brand colors, service icons, and recent domains.
  - **Live Device Ranking**: Ranks all active household devices by their current bandwidth consumption, allowing you to click any device to immediately inspect its detailed browsing history and app usage.
- **Local Share (Zero-Install High-Speed LAN File & Text Sharing)**:
  - A dedicated **Local Share** tab in the sidebar allowing instant file and text sharing across all devices in your home (smartphones, PCs, laptops, tablets, and smart TVs) directly over your local Wi-Fi.
  - **Live Direct Transfer**: Transfer files and folders directly from device to device in real time over Wi-Fi without using router storage space. Ideal for routers with limited storage.
  - **Instant Device Discovery (Radar Beacon)**: Devices currently open on Local Share automatically detect each other on the local Wi-Fi network, allowing 1-click direct file beam.
  - **Zero App Installation**: No apps required on your phone or computer. Anyone connected to the home network can access the portal directly in their web browser.
  - **Folder Upload**: Upload entire directories and folders directly; automatically packaged into clean archive bundles preserving folder structures without uploading individual files one by one.
  - **Multi-Selection & Batch ZIP**: Select multiple files or "Select All" with a single click to download them together as a single ZIP package or delete them in batches.
  - **Mobile-Optimized Interface**: Clean responsive layout specifically designed for smartphones preventing overlapping buttons or cut off filenames.
  - **Ultra-Fast Local Network Transfers**: Transfers happen entirely within your local home network (Wi-Fi/Ethernet) at maximum physical line speed without consuming internet quota.
  - **Quick Mobile QR Code**: Scan a QR code on your PC screen with your smartphone camera to instantly open the Local Share portal.
  - **Interactive Drag & Drop**: Easily drop any file or folder to share it immediately with real-time progress, transferred bytes, and live speed meter.
  - **Instant Clipboard & Link Sharing**: Copy and paste links, notes, or Wi-Fi passwords to beam them across all connected household devices in real time with a 1-click copy button.
  - **Multi-Folder & Multi-File Bundling**: Select one or multiple files or folders simultaneously across both standard uploads and Live Direct device-to-device transfers, bundled seamlessly into archives with preserved directory structures.
  - **Automatic Expiration & Cleanup**: Shared files automatically expire and are cleared after 2 hours to keep the router's storage light and tidy.
- **Convert Guest to Regular User**:
  - Easily convert temporary guest users to permanent regular users with a single click ("👤 Make Regular") directly from user cards, device rows, or the user settings dialog.
  - Converting a guest account immediately removes guest speed restrictions and exempts the account from monthly reset auto-deletion, granting full administrative control over customized bandwidth speeds and data quotas.
- **Fair Bandwidth Sharing & VPN Anti-Starvation**:
  - When your monthly bundle expires and you connect to a VPN, connection speed is automatically and fairly distributed among all active household devices.
  - If only one device is downloading, it automatically receives 100% of the available connection speed.
  - When multiple devices request internet simultaneously, the bandwidth is shared equally and fairly so that heavy downloads on one phone or computer cannot freeze or disconnect other devices.
  - Seamlessly utilizes the maximum internet line speed already configured in the Network tab (WAN speed limits) without requiring duplicate or separate settings.
- **Guest Approval Notification & Search Interception (Captive Portal)**:
  - When a new guest connects to the home network and opens a web browser to search or browse before the network administrator has approved their device, they are automatically greeted with a friendly, clear status page explaining that their device is awaiting admin approval.
  - Displays device information (device name, IP, and MAC address) along with a live indicator showing that approval is pending.
  - Automatically checks for administrator approval in the background every few seconds.
  - The moment the administrator clicks "Accept" in the dashboard, the page automatically turns green, shows the granted quota, and redirects the guest to their requested search or website within 3 seconds without needing to reload or reconnect.

### Changed
- **Live Traffic Radar & Graph Modernization**:
  - Arranged the real-time throughput graph and top consumer card side-by-side on desktop displays to optimize screen space and provide an instant overview.
  - Upgraded the throughput graph to ultra-smooth Bezier curves and glowing gradient fills for fluid, real-time visualization.
  - Corrected the graph's speed axis typography with crisp, proportional numbers eliminating squished or distorted text.
  - Refined the sidebar active tab indicator's left edge to align seamlessly with the pill's corner radius.
- **Simplified Interface Terminology**: Removed confusing technical terms (such as "0-Disk Stream" and "Direct RAM relay") across all badges, modals, and tooltips, replacing them with clear, user-friendly labels like "Direct Wi-Fi" and "Live Direct Transfer".
- **Streamlined Action Controls**: Cleaned up the upload area and device cards to just two simple, balanced buttons (`Files` and `Folders`), eliminating cluttered and redundant buttons while maintaining full support for multi-item selection.
- **Streamlined VPN Speed Controls**: Simplified the "VPN mode — speed" section in the Network tab from 3 confusing inputs to just 2 direct, clean fields (`VPN down Mbps` and `VPN up Mbps`), removing the redundant percentage input so users can directly specify download and upload line limits.
- **Direct Stream Speed & High-Throughput Buffering**: Upgraded Live Direct transmission chunk size to 512 KB, implemented ultra-fast hardware-efficient data verification, optimized network flow pacing to eliminate artificial delays, and removed in-memory duplication on receiving devices to unlock full local Wi-Fi transfer line speeds.
- **Direct Multi-File & Folder Transfer**: Added instant folder selection and multi-file selection to Live Direct, automatically bundled into an archive with preserved directory structures.
- **Live Direct Transfer 50 MB Safety Limit**: Added a safe 50 MB size limit on Live Direct device-to-device transfers to guarantee smooth, fast transmissions without stalling or exhausting mobile device resources. Files and folders larger than 50 MB prompt a helpful notification guiding the user to standard Local Share upload instead.

### Fixed
- **Instant Web Dashboard Startup & Zero-Delay Restart**:
  - Fixed an issue where restarting the service after transferring updates or configuration files caused the web dashboard to become temporarily unreachable (`ERR_CONNECTION_REFUSED`) for 15 to 40 seconds.
  - The web interface now starts listening and responding within milliseconds of service startup, allowing immediate page access while background system rules finish loading smoothly in parallel.
  - Optimized service restart timers to eliminate artificial delays when restarting the gateway.
- **Duplicate PC Device Cards in Local Share**: Fixed an issue where a computer (or any device with multiple browser tabs open or reconnected sessions) appeared twice on the nearby devices radar for other connected phones and tablets. Each physical device on the home network now appears exactly once.
- **VPN Connection Stability & Speed Customization**:
  - You can now specify custom VPN line limits (`VPN down Mbps` and `VPN up Mbps`) directly from the Network tab without editing configuration files.
  - Eliminated connection stalls and queue congestion when running high-bandwidth downloads over VPN by dynamically regulating transmission pacing and prioritizing control signals.
  - Upstream traffic from client devices is fairly balanced so that no single device can saturate the VPN tunnel and freeze the network for others.
- **VPN Activation with Uninterrupted DNS & Ad Blocking**:
  - Fixed an issue where activating the VPN tunnel bypassed local DNS servers and sent raw queries to external DNS providers.
  - Ad-blocking rules, parental protection filters, custom domain blocklists, and DNS search history analytics now continue to apply flawlessly across all devices when connected to a VPN, while local LAN network traffic is safely excluded from encryption before rules are applied.
- **Phone Screen Sleep & Lock Disconnections**: Added automatic Screen Wake Lock protection during active Live Direct transfers, preventing mobile phone screens from dimming or going to sleep and interrupting file streams mid-transfer. Added visual reminders to keep the screen active.
- **Reliable Direct Download & Completion Save Button**: Added a dedicated "Save / Download" button and completion notification directly inside the transfer dialog on receiving devices. If a mobile browser blocks automatic background downloads, users can now tap the button to immediately save their received files.
- **Instant Direct Beam Handshake**: Eliminated the initial delay when tapping "Send Direct" by registering device names immediately upon connection, using warm network keep-alive signals, and ensuring sender-receiver pairing even if devices reconnect.
- **Large Multi-Folder Direct Stream Freezing**: Fixed an issue where sending large folders or multi-folder bundles (such as several albums totaling hundreds of megabytes) caused transfers to stall on "Waiting for receiver to accept…". Streaming now initializes instantly without high browser memory usage, includes connection keep-alive heartbeats, and features automatic peer resolution to prevent dropped requests.
- **Large Payload Memory Crash & Disappearing Files**: Fixed an issue where receiving large payloads (such as 780 MB multi-folder transfers) caused mobile browsers to exhaust their memory limit and crash or reload the tab, causing the received data to be lost. Receiving devices now stream directly into their device storage through a native stream pipeline, keeping browser memory usage at virtually zero and completely preventing tab crashes.
- **Direct Stream 0 KB / Opus File Issue**: Fixed an issue where binary transfer headers could cause received files to save as 0 KB or with a `.opus` audio extension on mobile devices.
- **Receiver Progress Display**: Fixed an issue where the receiving device's progress bar remained at 0% during direct transmission; progress and live transfer speed now display accurately.
- **Gateway Local Traffic VPN Tunneling**: Fixed an issue where connecting to a VPN routed all household client devices through the tunnel while the gateway machine itself still used the direct unencrypted ISP connection. The gateway machine's own traffic now seamlessly routes through the active VPN tunnel alongside connected devices.
- **Local Share Self-Device Filtering in Live Transfer**: Fixed an issue where a computer or smartphone could appear in its own list of online devices in Local Share when opening multiple tabs or refreshing the page. The device list now accurately displays only other nearby devices connected to your home network.
- **Heavy Download VPN Starvation & Program/Device Freezing**:
  - Resolved an issue where a heavy download on one computer or phone in VPN mode (especially when the monthly bundle is finished) would cause the internet to disconnect on all other household devices, and would even freeze browsing and messaging apps on the downloading computer itself.
  - Fixed an issue where upstream DNS queries to resolve website addresses were being sent directly out the expired ISP connection instead of through the active VPN tunnel, causing new websites and apps to hang and time out while established downloads continued.
  - Added concurrent multi-resolver querying and upstream upload filtering to ensure that internet browsing, gaming, social apps, and video streaming stay fast and uninterrupted on all devices, even when someone is downloading at maximum speed.

## [0.4.2] — 2026-10-09

### Fixed
- **Dashboard Action Buttons on Mobile & Modern Browsers**: Fixed an issue where several interactive controls across the dashboard — including VPN node connection, add-on package deletion, static IP reservation removal, MAC filtering rules, and firewall management controls — were unresponsive when clicked or tapped.
- **VPN Connection Feedback**: Added clear visual status indicators ("Connecting…" and "Disconnecting…") when switching VPN nodes, providing immediate feedback that your request is being handled.
- **Mobile Touch Responsiveness**: Enlarged the touch target areas of smaller action buttons on phone screens for easier and more reliable tapping.

## [0.4.1] — 2026-10-05

### Added
- **Automotive Speedometer Gauge**: A brand-new, high-precision monthly bundle dial featuring a vibrant safe zone (0–80%) and an intense glowing scarlet redline warning zone (80–100%) so you can see your remaining quota at a glance.
- **3 Distinct Speedometer Gauge Styles**: Choose your preferred monthly bundle gauge design directly from the Settings menu:
  - **Sports Needle**: A real rotating precision tachometer needle that sweeps across the dial as data is used.
  - **Digital Segmented LED**: High-tech illuminated dashboard blocks inspired by racing telemetry.
  - **Electric Horizon Arc**: A minimalist, futuristic glowing neon curve with a scarlet warning cap.
- **Themes & Appearance Engine**: Customize your dashboard's visual style with 4 selectable color schemes: Obsidian Glass (Default), Cyberpunk Neon, Emerald Mint, and Sunset Crimson.
- **Dynamic Background FX**: Pick from 4 ambient animated canvas backgrounds (Network Mesh, Cosmic Starfield, Digital Rain Matrix, or Clean Static).
- **Temporary Device Kick (5-Second Disconnect)**: Easily disconnect or kick any device for 5 seconds to force it to drop connections or refresh its IP lease without permanently blacklisting or banning it from the network.
- **Smooth Panel Transitions**: Lightning-fast, instant tab switching across the sidebar with zero repeated loading flickers on previously visited pages.

### Changed
- **Organized Sidebar Bundle Widget**: Redesigned the sidebar metrics below the gauge into a clean 3-row layout: Remaining quota and days left on top, a dedicated full-width period badge in the middle that never crowds the edges, and clear device/user counters at the bottom.
- **Card Ordering**: The Protected Gateway is now permanently pinned at the top of your network list, registered users sit neatly in the middle, and guest/unassigned devices are grouped at the bottom.
- **System Logs Scroll Window**: The system logs viewer in the Admin panel is now cleanly contained in a scrollable console window so long logs never push the rest of the page down.
- **Streamlined Pure Linux Stack**: Cleaned up the packaging and runtime to focus exclusively on native bare-metal Linux (Debian & Kali) performance with no container overhead.

### Fixed
- **DNS Category Filters & Parental Controls**: Fixed an issue where opening the DNS tab could show a blank list of category presets, ensuring all parental controls (Adult content, Gambling, Social media, Streaming) and the master protection switch are always visible and responsive.
- **Gauge Dial Visual Polish**: Fixed an issue where the gauge arc could show duplicate ghost arcs or overlap the title bar, ensuring needle length, center pivot, and text labels are perfectly framed.
- **Gauge Selector Button Labels**: Fixed an issue where long style names could spill outside their selector buttons on smaller screens.
- **VPN Proxy Routing While Quota Blocked**: Fixed an issue where cutting the gateway's own quota would block outgoing connections to your configured VPN servers, ensuring proxy traffic and management remain reachable.

## [0.4.0] — 2026-10-01

### Added
- **Built-in VPN Service**: You can now connect your whole network — or select devices — to a VPN directly from the dashboard, without needing any VPN apps installed on your phones, TVs, or computers.
  - **One-Click Link Import**: Easily paste standard VPN links or scan QR codes (supports VLESS, VMess, Shadowsocks, Trojan, and WireGuard).
  - **Live Speed Meters**: Watch live download and upload speeds and track total data transferred through the VPN.
  - **Choose Who Uses the VPN**: Selectively route specific family members or devices through the VPN while keeping gaming consoles or work laptops on your regular internet line.
  - **Proxy Settings Editor**: Edit server addresses, ports, and connection settings right inside the dashboard.
  - **Always Connected**: The VPN automatically reconnects if the gateway restarts, the internet blips, or you refresh your browser.
- **Telegram Alerts on Public IP Changes**:
  - Receive an instant message on your phone via Telegram whenever your home router gets a new public IP address from your provider.
  - Each alert includes the new IP address, timestamp, and a clickable link to open your dashboard from outside your home.
  - Includes a "Send Test Message" button in the WAN tab to verify your bot instantly.
- **Network-Wide Ad Blocker & Family Safety Shield**:
  - Block ads, trackers, and popup banners across all connected devices in your home — including smart TVs and mobile apps — with zero client software needed.
  - Two simple protection levels: **Standard** (everyday fast ad blocking) and **Ultra PRO** (maximum shield against aggressive ads, telemetry, and tracking).
  - Built-in parental control switches to block adult websites, gambling, social media, or streaming video across the house or on specific devices.
- **Browsing History & Activity Insights**:
  - Visual charts showing the most visited apps and websites (like YouTube, TikTok, Netflix, Facebook) and daily activity timelines per device.
- **Fixed Device IP Reservations**:
  - Permanently reserve specific IP addresses for your printers, servers, or gaming consoles directly from the Network tab with a single click.

### Fixed
- **Seamless VPN Internet Connection**: Fixed an issue where connecting to a VPN could freeze network traffic or temporarily cut internet access across the house.
- **VPN Latency & Ping Tests**: Fixed ping tests so response times update accurately and display an active testing spinner.
- **Browsing History Loading Spinner**: Added a smooth loading indicator when opening the History tab so you know data is loading right away instead of seeing an empty screen.
- **Cleaner Notifications**: Fixed an issue where alert notifications could repeat or stack on top of each other.
- **Mode Switching Reliability**: Switching between Direct Internet (WAN) mode and Standard Router (LAN) mode is now completely seamless and error-free.
- **Reduced Log Clutter**: Removed repeated background log warnings, keeping the system logs clean and readable.

## [0.3.3] - 2026-09-04

### Fixed
- **DNS Adult Content / Porn Blocker Fix**: Fixed an issue where enabling the Adult Content (Porn) blocker would fail or revert back to disabled after refresh due to failing GitHub blocklist downloads, massive table DOM blow-up, and dnsmasq reload timeouts.
- **Two-Layer Adult Content Protection**: Switched the Porn blocker preset to leverage Cloudflare Family DNS (`1.1.1.3` / `1.0.0.3`) for real-time dynamic adult filtering and mandatory SafeSearch enforcement across all search engines, backed by a fast, offline-curated local blocklist (`PORN_DOMAINS`) for instant zero-latency local blackholing.
- **Rule List Performance**: Fixed `/api/dns/rules` to exclude internal preset-generated rules by default, preventing the browser table from attempting to render tens of thousands of rows and crashing the frontend.
- **UI State & Error Handling**: Presets now disable the switch input while applying to prevent race conditions and report errors directly under the presets card.
- **Browsing History & Table Layout Fix**: Fixed broken layout and scrambled text in the History tab (`Top domains`) and DNS rules table caused by an overly aggressive global `innerHTML` sanitizer stripping `<tr>` and `<td>` elements and button `onclick` handlers.

## [0.3.2] - 2026-08-31

### Added
- **UI Layout Picker**: Added a dropdown to the Users & devices panel allowing you to choose between Masonry, Grid, and List layouts. This fixes the annoying jumping behavior when expanding device cards.
- **Adult Content Blocklist**: Added a new DNS filtering preset (Porn-only) using the StevenBlack list to completely block adult content at the router level.
- **QR Code for 2FA**: The TOTP/2FA setup now renders an actual QR code instead of a raw URI text, making enrollment much easier.
- **Mac Vendor Pre-computation**: MAC address vendor lookups are now pre-computed during the airmon-ng scan phase, greatly reducing CPU overhead.

### Changed
- **UI Streamlining**: Stripped out all massive paragraph-length descriptions in the dashboard, replacing them with clean, single-sentence summaries.
- **Branding**: Replaced the generic sidebar globe icon with the official QuotaManager logo with soft rounded corners.
- **Removed Animations**: Removed the bouncy translateY hover animations on dashboard cards for a more stable and professional feel.
- **DB Optimization**: Batched daily usage DB updates to minimize SQLite transaction overhead.

### Fixed
- **2FA Stuck State**: Fixed a bug where closing the 2FA setup popup before verifying the first PIN would permanently hide the QR code and lock the setup in a pending state.
- **Pytest 3.12 Compatibility**: Fixed \RuntimeError: Event loop is closed\ errors happening in the CI test suite when running with Python 3.12.

## [0.3.1] — 2026-08-23

### Added

- **Keep specific devices out of the shared VPN.** While "VPN share" is on,
  you can now mark any device — or every device belonging to one person — to
  keep using the normal connection instead of the VPN. Perfect for a gaming
  console or work laptop. The change takes effect immediately.
- **The box now repairs itself after startup.** On every boot the gateway
  checks its own important network settings and puts back anything that went
  missing (for example after a system update). A failed repair is noted in
  the log but never prevents the gateway from starting.
- **Your own devices can't be locked out by the built-in attack filter.**
  Computers and phones inside your home network are never blocked by the
  automatic attack protection, even in Strong (WAN) mode — so the dashboard
  stays reachable even if something misfires.

### Changed

- **Speed settings made simpler.** The advanced low-delay tuning options are
  gone — the best configuration (smooth video calls, low lag for everyone)
  is now always on automatically, with nothing to adjust by hand. The Network
  tab keeps only the everyday controls: the master switch, your line's real
  speeds, per-person/per-device limits, and the home-network transfer rate.

### Removed

- **The "Wi-Fi or cable" labels on device cards are gone** — along with the
  router-querying feature behind them. There was simply no reliable way to
  know from the gateway box how a device connects, so the labels were often
  wrong. The online/offline light still works as before.

### Fixed

- **Devices no longer stay stuck on the OLD VPN server.** Previously, if you
  changed your VPN server or app, the household's devices kept using the old
  server (and showed the old location) while the box itself used the new one
  — sometimes forever. Now devices automatically follow the newest connection
  within about 15 seconds. If anything ever looks stuck, switching VPN share
  off and back on forces a clean re-detection.
- **Online lights went gray while devices were actually online.** Two bugs
  made devices appear offline (gray light) even though they were browsing
  normally. Both fixed — the lights now match reality.
- **Newly connected devices show as online much faster** — roughly 20 seconds
  after joining instead of up to 50.
- **HTTPS survives moving or copying the program folder.** If the settings
  file loses its HTTPS entries but the certificate is still on disk, secure
  HTTPS is switched back on automatically at startup.
- **VPN sharing now works reliably with more VPN apps**, including ones that
  don't give their tunnel a normal network address, and apps (like nekoray)
  that used to connect and disconnect over and over.

## [0.3.0] — 2026-08-19

### Added

- **Notification bell.** A bell icon in the top-right corner shows a red badge
  when something security-related happens (failed logins, blocked attacks, a
  default password still in use, dashboard exposed to the internet). Click it
  for a list with timestamps and plain explanations.
- **Proper forms for firewall rules and port forwards.** Adding or editing a
  firewall rule or port forward now opens a clear form with labeled fields,
  instead of a chain of pop-ups. Existing port forwards also gained an
  **Edit** button.
- **One-click HTTPS.** The Firewall tab gained an **Enforce HTTPS** card:
  click **Enable HTTPS** and the dashboard generates a certificate, saves it,
  and restarts securely — all in one step. A **Remove HTTPS** button lets you
  undo it just as easily.

### Fixed

- **The firewall's "block incoming connections from the internet" rule works
  now.** Another rule was sitting ahead of it and swallowing the traffic, so
  the block never actually applied to external devices.
- **HTTPS enable crashed on first use** — a timing mistake meant it tried to
  lock a file before creating it. Fixed.
- **On installed boxes, Enable/Remove HTTPS edited the wrong settings file**
  and the change appeared to do nothing until restart. Fixed.
- **"Remove HTTPS" silently did nothing** due to a settings-saving slip. It
  now rolls back to plain HTTP properly.

## [0.2.1] — 2026-08-17

### Added

- **Software updates from the dashboard.** The Admin tab checks for newer
  versions, shows what changed, and can install the update for you.
- **New devices join disabled.** A device seen for the first time gets no
  internet allowance and stays offline until you assign it one.
- **Choose your bundle reset style.** Reset on a fixed day of the month or on
  your ISP's month-end bill date. Changing the reset day mid-month no longer
  wipes the month's usage.
- **MAC allow/block lists.** From the Network tab: let specific devices skip
  the quota entirely, or permanently ban others.
- **Deleting a device is permanent** — it stays offline instead of quietly
  reappearing seconds later.

### Changed

- **"Stop new connections" and "decline anonymous devices" now turn devices
  away at the door** — a refused device never even appears in the list.
- **Stronger passwords and smarter login throttling**, plus snappier dashboard
  updates under the hood.

### Fixed

- **"Show details" on an update notification was empty** — it now lists
  what's new.
- **Users marked "Exempt" were still getting cut off** at their allowance —
  exempt really means unlimited now.
- **Changing the reset day mid-month could wipe usage** — kept safe now.
- **The "cut existing anonymous devices" sweep could hit real products** —
  it now only targets genuinely anonymized devices.
- **A device on the allow list couldn't be put on the block list** — the two
  lists now work independently.

## [0.2.0] — 2026-08-16

### Added

- **Separate speed controls for internet vs home network.** The Network tab
  splits your real line speed (internet) from the internal transfer rate, so
  limiting the internet doesn't slow down copying files between your own
  devices.
- **Mark a person as "unlimited."** An exempt user is never cut off, however
  much they use. Manual blocks still apply.
- **Turn away anonymous devices.** Phones and laptops can hide their identity
  with a "private address"; a new Network-tab option automatically blocks
  brand-new devices that do this (optionally including ones already joined).
- **Privacy eye.** One click hides sensitive on-screen details — device IDs
  and the saved broadband username/password — useful when someone's looking
  over your shoulder or you're taking a screenshot.
- **Guest speed limit.** Cap the total bandwidth all guest accounts share.
- **Renew your public IP from the dashboard** (Strong/WAN mode): a Restart
  button re-dials the line for a fresh IP, with an optional automatic schedule
  (minimum every 5 minutes). Internet blips for a few seconds while it dials.
- **Guest account limit + STOP NEW CONNECTIONS.** Set a maximum number of
  guest accounts, or refuse every brand-new device outright.

### Changed

- **Cleaner sidebar:** bundle settings merged into the Network tab, system
  logs moved onto the Admin page, and the tab was renamed to just "Network".
- **Fresh dashboard look** — a dark glass design with a fixed left sidebar,
  two-column device cards, subtle background animation, and cobalt-blue
  accents throughout.
- **VPN sharing prefers your real VPN app.** If you run a proper VPN app on
  the box, it's used directly with no setup. The automatic helper bridge is
  now only a fallback for apps that need it — no more duplicate tunnels
  fighting over your devices.

### Fixed

- **Copying files to the box itself was being speed-limited** by the internet
  upload cap. Transfers involving the box now run at full home-network speed.
- **Home-network transfers were wrongly limited by internet caps** in several
  situations (certain settings, or settings left unset). Multiple causes
  found and fixed; local transfers stay fast everywhere.
- **Setting one direction to "unlimited" silently disabled the other
  direction's limit too** — each direction is now independent.
- **A speed cap of "2 Mbps" actually measured about 3** — caps are now
  accurate.
- **Brief VPN drop killed sharing for good.** If the VPN reconnected, the
  household could lose the shared VPN permanently. Sharing now survives
  reconnects.
- **Sharing could send everyone's traffic into a dead fake tunnel** (a
  leftover junk device), silently cutting off the whole house. Dead tunnels
  are detected and avoided.
- **The VPN share switch forgot it was flipped** until you pressed Save, and
  its status text froze on "waiting…" — it now saves instantly and updates
  live.
- **The automatic VPN bridge became far more reliable**: it installs
  correctly, starts correctly, and — importantly — if your VPN app isn't set
  up for sharing yet, you now get a clear message instead of every device
  silently losing the internet.

### Added (late additions)

- **Works with v2rayN-style apps automatically.** These apps don't create a
  system-level VPN tunnel, so the box now downloads a small verified helper
  (checksum-checked before use) and bridges the household through it —
  nothing to install by hand.
- **Cut the box's OWN internet without killing the household VPN.** With
  "Gateway OFF", the box keeps only its connection to the VPN server alive,
  so everyone else stays online through the shared tunnel.

## [0.1.3] — 2026-08-12

### Added

- **VPN share.** Run a VPN app on the gateway laptop and flip the switch:
  every device's internet exits through the VPN, while quotas, blocking, and
  speed limits keep working exactly as before.
- **Website blocking & parental controls (DNS tab).** Block, allow, or
  redirect any website for one person, one device, or the whole house —
  wildcards supported (like `*.youtube.com`). One-click ready-made lists
  (ads/tracking, social media, streaming, gambling), and you can point any
  person or device at a different DNS service (for example a family-friendly
  resolver). Blocked sites are badged right in the History tab with quick
  Block/Allow buttons.
- **Install and update with apt.** Every release is published to a signed apt
  repository, so Linux boxes can `apt install quota-manager` and receive
  upgrades the native way.

### Fixed

- **Package installation crashed halfway through** on some boxes (an
  installer-script typo). Reinstalling the fixed version repairs an affected
  box.

## [0.1.2] — 2026-08-11

### Added

- **Browsing history per device (History tab).** Pick a device and a time
  window (24 hours to 14 days) to see its most-visited sites, hourly activity,
  and recent lookups. Each person can have their own retention period, and an
  **All devices** view combines the whole household with names attached
  (`[Yahya]`, `[Mom]`, …). Recording is capped so it never grows unbounded
  and never slows down browsing.

### Changed

- **New dashboard theme** — deep purple frosted-glass styling, and device
  cards stacked full-width so everything has room to breathe.

### Fixed

- **Browsing history stayed empty even though recording was on** — two setup
  problems (a log-format mismatch and a disabled include-folder) meant queries
  were silently thrown away. Both fixed; history now fills in.

## [0.1.1] — 2026-08-08

### Added

- **Household usage page.** Any device on the quota network can open the
  milestone page (no login) and see *its owner's* usage: used vs allowance, a
  progress bar, per-device breakdown, and one-time flags at 50% / 75% / 100%
  that you acknowledge with a single click.
- **Internal report page.** A read-only overview (exact bytes per person and
  device, recent events, log tail) available only to devices on your own
  network.
- **The box's own internet use is counted too**, charged to a protected
  "Gateway" user, so updates and VPN traffic on the box itself don't eat the
  family's bundle invisibly.
- **Phone-friendly web UI** across the dashboard and public pages — swipeable
  tabs, single-column layout, touch-sized buttons.

### Changed

- Guest devices keep their names and history when they reconnect.
- Changing a speed cap applies immediately — no refresh needed.
- The internet-status indicator stays honest even while the box restricts
  itself.

### Notes

- **Upgrade note:** from this version the Gateway user's fixed 1 GB allowance
  is deducted from every "shared equally" bundle automatically. Fixed
  allowances are unaffected.

## [0.1.0] — 2026-08-06

Initial Linux release: the gateway box splits your ISP bundle fairly between
people (each person's allowance covers all their devices), counts and cuts
internet at the network level, supports per-device overrides, per-person speed
limits, detection of uninvited devices that bypass DHCP, Strong (WAN) mode
where the box dials the line itself, and one-command install via `.deb`.
