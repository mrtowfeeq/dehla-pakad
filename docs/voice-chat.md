# Real-time voice chat

## Architecture and privacy

Voice uses browser-native WebRTC audio with a bounded, full-mesh peer connection for each participant pair. The existing authenticated `/api/ws` connection carries only membership, presence, SDP offer/answer, and ICE signaling. Microphone audio travels directly between browsers; this application does not record it, store it, or send it through FastAPI or MongoDB.

The current repository has no SFU or media relay service. The default channel limit is ten participants: eight regular places plus two places reserved for administrators (v1.2.0; see Capacity below). `VOICE_MAX_PARTICIPANTS` may lower it, but the backend clamps it to 2–10. At ten participants, a browser maintains up to nine peer connections and uploads its audio to nine peers. This is intended for small game rooms only; it is not an unlimited group-call design.

Players must be seated in the room or active game. A spectator must first pass the existing spectator join checks on the same authenticated WebSocket. Private spectator invitations and administrator spectator permissions continue to be checked by the existing backend rules. Voice presence is ephemeral, environment-scoped, and contains only display name, avatar presentation, player/spectator role, mute state, and speaking state. Closing/finishing a game, deleting/closing a room, leaving, suspension, WebSocket disconnect, or spectator-access revocation removes voice membership.

## Signaling protocol

The frontend sends these events on its already-authenticated WebSocket:

- `voice_join` with exactly one of `room_code` (lobby) or `game_id` (active match).
- `voice_leave` with the current `session_id` when one has been assigned.
- `voice_offer` / `voice_answer` with `session_id`, `to_peer_id`, `connection_id`, and a bounded audio-only SDP `description`.
- `voice_ice_candidate` with `session_id`, `to_peer_id`, `connection_id`, and one bounded ICE `candidate`.
- `voice_mute_changed` and `voice_speaking_changed` with `session_id` and a boolean state.

Voice messages are handled in their own ordered lane of the connection (`backend/ws_connection.py`), so a
signalling burst never delays the same client's game actions or its `ping`. Everything the server sends goes
through the connection's outbox (`backend/ws_outbox.py`): a stalled participant never holds the voice room
lock. Each forwarded signal re-authorizes sender and recipient; the user and room reads that this needs may be
reused for at most one second (`AUTH_CACHE_SECONDS`, owner decision 2026-12-03). They are invalidated at once
when the server changes an account's role or restriction, a room's seats or spectator access, or closes the
room; a read that was still in flight when such a change happened is discarded and read again (never
used, not even for its own signal), and a signal whose authorization overlapped a change is checked again
against fresh reads just before it is forwarded. Presence changes, joins and every other check still read the database each time, and a failed read is
never cached (the signal is not forwarded). Stale members are removed by a periodic sweep (every 15 s), not
inside each client's ping.

The server assigns peer and session IDs and derives the sender from the authenticated socket. Offers are allowed only from the lexicographically lower peer ID; answers travel back to that peer. The server verifies that both peers remain authorized members of the same current session and that the pair connection ID matches before forwarding. It returns `voice_joined`, `voice_peer_joined`, `voice_peer_left`, `voice_presence`, `voice_left`, or a generic `voice_error` response. Session IDs reject stale messages after a reconnect. SDP and ICE are forwarded transiently and are not written to application logs or storage. Join and signaling messages use per-user rate limits; voice membership is additionally capped per room.

## Configuration

Configure these values in the backend's local/deployment environment. No production settings are changed by this implementation.

| Variable | Purpose |
| --- | --- |
| `VOICE_MAX_PARTICIPANTS` | The whole channel, administrators included; defaults to `10`, clamped to 2–10. |
| `VOICE_ADMIN_PLACES` | Places reserved for administrators **within** `VOICE_MAX_PARTICIPANTS`, `0`-`2`; defaults to `2`. Reserved even while no administrator uses them. |
| `VOICE_STUN_URLS` | Optional comma-separated STUN URLs. Defaults to `stun:stun.l.google.com:19302`. |
| `VOICE_TURN_URLS` | Optional comma-separated TURN/TURNS URLs. |
| `VOICE_TURN_SHARED_SECRET` | Server-only coturn REST shared secret. Never put this in frontend configuration or source control. |
| `VOICE_TURN_CREDENTIAL_TTL_SECONDS` | Temporary TURN credential lifetime; defaults to `600`, clamped to 60–3600 seconds. |

When TURN URLs and the backend shared secret are both configured, the backend creates a short-lived coturn REST username and HMAC-SHA1 credential and returns it only to that authenticated voice participant. Static credentials embedded in ICE URLs are rejected. If either value is missing, TURN is omitted. The secret itself is never sent to the browser. Do not expose the coturn shared secret in `REACT_APP_*` variables.

STUN-only connectivity is not universal. Symmetric NATs, carrier networks, enterprise firewalls, and restrictive mobile networks may require TURN. Deployments that need reliable cross-network/mobile connectivity must provision and test an authorized TURN service, configure its URLs and server-only secret, and open the TURN service's configured UDP/TCP/TLS ports. No TURN service or credentials are bundled here.

## Capacity: eight regular places plus two administrator places (v1.2.0, owner decision 2026-12-03)

One match's voice channel has `VOICE_MAX_PARTICIPANTS` places (default and maximum 10), divided in this order
(`channel_capacity` in `backend/voice.py`):

1. **Player places**: one for every seat held by a person. A bot seat keeps no place (bots never join voice).
2. **Administrator places** (`VOICE_ADMIN_PLACES`, default 2): inside the total, never added on top of it,
   so they are never counted twice. Players and spectators never use them, even while no administrator is
   in voice: an unused administrator place stays reserved.
3. **Spectator places**: whatever is left.

| Match | Players | Spectators | Administrators | Total |
| --- | --- | --- | --- | --- |
| Dehla Pakad | 4 | 4 | 2 | 10 |
| Bidding | 6 | 2 | 2 | 10 |
| Bidding with two bots | 4 | 4 | 2 | 10 |

- Spectators can never keep a seated player out, even when the player joins voice last.
- At most two administrators. An administrator beyond the reserved places may use only a free spectator place.
- Nobody is ever removed to make room: a full channel answers "This voice channel is full".
- The server sends the division (`total`, `player_places`, `spectator_places`, `admin_places`) to the admin
  spectator view and the inspection page, which show those numbers as they are, so both always agree.

This (`VOICE_MAX_PARTICIPANTS=10`, `VOICE_ADMIN_PLACES=2`) is the v1.2.0 production configuration. The
ten-participant mobile test was partially performed and accepted for a controlled release by the owner on
2026-12-03. The measurements and the unverified parts are in `docs/release-checklist-v1.2.0.md`,
section 6A.

### Known defect: signalling rate limit with many ICE candidates (fix planned after v1.2.0)

The per-user signalling limit (100 messages per 10 seconds, `RATE_LIMIT` in `backend/voice.py`) can be
exceeded when a participant joins a full channel from a desktop with many network adapters (VPN, WSL,
Hyper-V, Docker). That desktop sends an offer or answer plus about 12–15 ICE candidates to each of nine
peers. Dropped candidates, or a dropped answer, leave that pair unconnected: those two cannot hear each
other. The browser does not renegotiate, so the pair does not recover until one of them leaves and
rejoins voice.

Phones and single-network clients stay under the limit. Refusals are logged as `voice_signal` with
`"rejection_reason":"rate_limit_exceeded"`. The fix belongs in a separate change: size or split the limit
for ICE candidates, and/or add an ICE restart. See `docs/release-readiness-v1.2.0.md`, section 3A.

## Administrator microphone: what is enforced where

Administrators join muted and the browser does not capture the microphone until they turn it on. While they
show private cards, the browser removes the microphone track from every peer connection
(`RTCRtpSender.replaceTrack(null)`), stops the capture and disables the control; hiding the cards leaves it
off. This is enforced **in the administrator's browser only**. Audio travels peer to peer (there is no media
server), so the server never sees the audio and cannot stop a modified browser from sending it. The server
does enforce who may be in voice at all (permission, recent sign-in, a grant for that admin view, capacity),
and it records the mute state it is told, but it cannot verify it. Making the microphone lock a server
guarantee would need an SFU (media server) that drops the administrator's audio while cards are shown; see
"Scaling and future SFU migration".

## Browser requirements

Joining is always an explicit action. The browser requests audio-only microphone access after the user presses Join Voice; it never requests camera access. If permission is denied or a microphone is unavailable, the user still joins as a listener. Muting disables the microphone media track; speaker mute applies only to local remote-audio playback. A WebSocket reconnect stops local tracks and closes peer connections; the user must press Rejoin Voice again, and the microphone is requested again only from that action.

Microphone capture generally requires a secure context (HTTPS); `localhost` is permitted for local development. Supported browser versions must provide `RTCPeerConnection`; microphone controls additionally require `getUserMedia`. Speaking indication uses Web Audio energy analysis when available, sends only state transitions, and is omitted when Web Audio is unavailable.

## Desktop Chrome diagnostics

In a development build, open DevTools in each player tab and filter the Console for `[Dehla Pakad voice]`. The logs distinguish local microphone capture and presence from peer transport. They record SDP event/type and signaling state, per-peer connection/ICE/gathering states, local and remote candidate counts by host/srflx/relay/prflx type, candidate errors, buffered/applied candidate counts, remote audio track events, and audio playback outcomes. No SDP body, raw ICE candidate, IP address, Clerk token, TURN username, or TURN credential is logged.

To collect a current snapshot from each tab, run:

```js
await window.__dehlaPakadVoiceDiagnostics?.()
```

The snapshot includes sanitized ICE server endpoints, whether temporary credentials are present, their expiry time (when encoded in the coturn username), selected candidate-pair types/protocol/state, sent/received bytes, and inbound/outbound audio RTP counters and energy where the browser exposes them. It is only installed in development mode. The local `Speaking` indicator is computed from the local microphone analyser and is not proof of transmission; compare outbound audio counters from the speaker's tab with inbound audio counters and `audioLevel`/`totalAudioEnergy` in the listener's tab.

For two-way desktop verification, open the same local game as two authenticated Chrome sessions, join voice in both, and wait for `iceConnectionState` to reach `connected` or `completed`. Capture the diagnostic snapshot in both tabs, speak from one side, and compare outbound audio counters in that tab with inbound counters in the other; then reverse direction. Repeat after mute/unmute, leave/rejoin, and refresh. `candidate_pairs` identifies the selected host, srflx, or relay pair without exposing candidate addresses. A connection that remains `checking`/`connecting`, has no selected pair, or has zero inbound RTP while the other tab's outbound RTP rises is not a successful audio path.

The backend defaults to `stun:stun.l.google.com:19302`; `VOICE_TURN_URLS` defaults to empty. This source configuration does not establish what ICE variables are present in a running local process. Confirm the snapshot in both tabs before deciding whether STUN is enough or a TURN service is required. Static credentials embedded in ICE URLs are intentionally rejected; configure TURN URLs and the server-only shared secret to receive temporary credentials. No TURN connectivity is claimed without an actual selected relay pair.

## Local development

Run the existing frontend and backend with their normal development commands. On `localhost`, users can join an eligible lobby or active game, explicitly join voice, and test with another authenticated seated player or authorized spectator. For device-to-device connectivity across separate networks, configure a development TURN service as described above. Do not use production credentials or databases for local validation.

## Scaling and future SFU migration

Mesh signaling and presence are isolated in `backend/voice.py`; browser peer lifecycle is isolated in `frontend/src/services/voiceService.js` and `frontend/src/hooks/useVoiceChat.js`. A future SFU can replace the peer manager and signaling payloads while leaving the game table and `VoicePanel` control surface largely intact. Before increasing the participant cap or moving to multiple backend workers, introduce an SFU and shared presence/signaling coordination deliberately; current voice rooms and rate limits are in-process and support the application's existing single-process deployment model only.

## Manual verification checklist

Automated tests mock media and WebRTC. Before release, manually verify on desktop Chrome, Android Chrome, and iOS Safari where available:

1. Join from two players, then from a player and authorized spectator; confirm all share one channel.
2. Deny microphone access and confirm the user can hear other participants.
3. Mute/unmute the microphone and independently mute/unmute speakers.
4. Confirm speaking and muted indicators update, and that closing the voice panel does not stop audio.
5. Leave voice, refresh/reconnect, and confirm no microphone starts until Join/Rejoin is pressed again.
6. Revoke private spectator access, close/cancel/finish the game, and confirm the corresponding voice participants are removed.
7. Test peers on different Wi-Fi/mobile networks with the actual configured STUN/TURN infrastructure. STUN-only local testing does not verify TURN or restrictive-network behavior.
